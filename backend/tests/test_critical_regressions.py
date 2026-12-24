"""Regression tests for the critical order-flow, sync and authorization bugs.

Each test is named after the failure it guards against.
"""

import asyncio
import json
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.phone import normalize_phone
from app.core.security import hash_password
from app.models.catalog import CatalogItem, Customer
from app.models.order import (
    Conversation,
    ConversationState,
    ErpSyncStatus,
    Order,
    OrderItem,
    OrderStatus,
    Task,
    TaskStatus,
    TaskType,
    WebhookEvent,
)
from app.models.tenant import Tenant, User, UserRole
from app.schemas.ai import AIExtractionResult, CustomerIntent, ExtractedLineItem
from app.services.ai_orchestrator import process_ready_webhook_event
from app.services.media_storage import LocalMediaStorage
from app.services.order_engine import calculate_effective_exposure
from app.services.queue import get_job_enqueuer
from app.services.whatsapp_service import (
    PROCESS_EVENT_JOB,
    event_job_id,
    fetch_and_store_event_media,
    requeue_stuck_webhook_events,
)
from tests.conftest import RecordingJobEnqueuer
from tests.test_sync_api import _seed_agent
from tests.test_whatsapp_gateway import _seed_wa_tenant, _sign

PASSWORD = "StrongPass123!"


# --------------------------------------------------------------------------- helpers


class StubSTT:
    async def transcribe_audio(self, audio_bytes: bytes, mime_type: str = "audio/ogg") -> str:
        return ""


class StubExtractor:
    """Returns a fixed extraction; the optional delay widens race windows in concurrency tests."""

    def __init__(self, result: AIExtractionResult, delay: float = 0.0) -> None:
        self.result = result
        self.delay = delay

    async def extract_from_text(
        self, text: str, *, catalog_context: list[str], conversation_state: str,
        draft_items: list[str] | None = None,
    ) -> AIExtractionResult:
        if self.delay:
            await asyncio.sleep(self.delay)
        return self.result

    async def extract_from_image(
        self, image_bytes: bytes, mime_type: str, *, caption: str | None,
        catalog_context: list[str],
    ) -> AIExtractionResult:
        return await self.extract_from_text("", catalog_context=[], conversation_state="")


PLACE_GHEE = AIExtractionResult(
    intent=CustomerIntent.PLACE_ORDER,
    items=[ExtractedLineItem(raw_item_name="Desi Ghee 1L", quantity=Decimal("2"))],
    confidence=0.97,
)
CONFIRM = AIExtractionResult(intent=CustomerIntent.CONFIRM_ORDER, items=[], confidence=0.99)


def _user(tenant: Tenant, role: UserRole, email: str, phone: str) -> User:
    return User(
        tenant_id=tenant.id,
        email=email,
        phone=phone,
        full_name=email.split("@")[0].title(),
        password_hash=hash_password(PASSWORD),
        role=role.value,
    )


async def _login(client: AsyncClient, slug: str, email: str) -> dict[str, str]:
    resp = await client.post(
        "/api/v1/auth/login", json={"tenant_slug": slug, "email": email, "password": PASSWORD}
    )
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def _text_event(tenant: Tenant, msg_id: str, sender: str, body: str = "msg") -> WebhookEvent:
    return WebhookEvent(
        tenant_id=tenant.id,
        meta_message_id=msg_id,
        sender_phone=sender,
        message_type="text",
        text_body=body,
        payload_hash=msg_id,
        signature_valid=True,
        processing_status="ready_for_ai",
    )


async def _seed_ghee_customer(
    db: AsyncSession, slug: str, *, phone: str = "919800003333"
) -> tuple[Tenant, Customer, CatalogItem]:
    tenant = Tenant(name=f"Tenant {slug}", slug=slug)
    db.add(tenant)
    await db.flush()
    customer = Customer(
        tenant_id=tenant.id,
        whatsapp_phone=phone,
        name="Sharma Kirana",
        credit_limit=Decimal("100000.00"),
        ledger_balance=Decimal("0.00"),
        last_synced_at=datetime.now(UTC),
    )
    item = CatalogItem(
        tenant_id=tenant.id,
        sku="GHEE-1L",
        tally_item_name="Desi Ghee 1L",
        unit="TIN",
        base_price=Decimal("600.00"),
        stock_qty=Decimal("100"),
    )
    db.add_all([customer, item])
    await db.commit()
    return tenant, customer, item


@pytest_asyncio.fixture
async def session_factory(
    test_database_url: str, db_session: AsyncSession
) -> AsyncGenerator[async_sessionmaker[AsyncSession], None]:
    """Independent sessions (separate connections) for real concurrency. Depends on
    db_session so tables are truncated first."""
    engine = create_async_engine(test_database_url, poolclass=NullPool)
    yield async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


async def _count(db: AsyncSession, model: type, *where: object) -> int:
    stmt = select(func.count()).select_from(model).where(*where)
    return int((await db.execute(stmt)).scalar_one())


# ------------------------------------------------- 1. packing before Tally sync


async def test_packing_before_tally_sync_keeps_order_in_writeback_queue_and_exposure(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    tenant, _, agent_token = await _seed_agent(db_session, "pack-early")
    agent_headers = {"X-Sync-Agent-Token": agent_token}
    rep = _user(tenant, UserRole.SALES_REP, "rep@pack.in", "+919800000001")
    rider = _user(tenant, UserRole.DELIVERY_RIDER, "rider@pack.in", "+919800000002")
    customer = Customer(
        tenant_id=tenant.id,
        whatsapp_phone="919800004444",
        name="Early Packer Stores",
        credit_limit=Decimal("10000.00"),
        ledger_balance=Decimal("0.00"),
        last_synced_at=datetime.now(UTC),
    )
    item = CatalogItem(
        tenant_id=tenant.id, sku="RICE-25", tally_item_name="Rice 25kg", unit="BAG",
        base_price=Decimal("1000.00"), stock_qty=Decimal("50"),
    )
    db_session.add_all([rep, rider, customer, item])
    await db_session.flush()

    order = Order(
        tenant_id=tenant.id, order_reference="ORD-PACKEARLY01", customer_id=customer.id,
        status=OrderStatus.CONFIRMED.value, subtotal=Decimal("2000.00"),
        tax_amount=Decimal("0.00"), total_amount=Decimal("2000.00"),
        erp_sync_status=ErpSyncStatus.QUEUED.value,
    )
    db_session.add(order)
    await db_session.flush()
    db_session.add(
        OrderItem(
            tenant_id=tenant.id, order_id=order.id, catalog_item_id=item.id,
            item_name_snapshot="Rice 25kg", quantity=Decimal("2"), unit="BAG",
            unit_price=Decimal("1000.00"), line_total=Decimal("2000.00"),
        )
    )
    dispatch = Task(
        tenant_id=tenant.id, order_id=order.id, task_type=TaskType.DISPATCH.value,
        assigned_role=UserRole.SALES_REP.value, status=TaskStatus.OPEN.value,
    )
    db_session.add(dispatch)
    await db_session.commit()

    rep_headers = await _login(client, "pack-early", "rep@pack.in")
    rider_headers = await _login(client, "pack-early", "rider@pack.in")

    # A rider cannot complete a sales-rep dispatch task.
    resp = await client.patch(
        f"/api/v1/tasks/{dispatch.id}/status", headers=rider_headers,
        json={"status": "completed", "order_status": "delivered"},
    )
    assert resp.status_code == 403

    # Sales rep packs the order BEFORE the sync agent has written it to Tally.
    resp = await client.patch(
        f"/api/v1/tasks/{dispatch.id}/status", headers=rep_headers,
        json={"order_status": "packed"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == TaskStatus.OPEN.value  # open until delivered

    # Fulfilment never moves backwards (or repeats a step).
    resp = await client.patch(
        f"/api/v1/tasks/{dispatch.id}/status", headers=rep_headers,
        json={"order_status": "packed"},
    )
    assert resp.status_code == 409

    # The packed order is still handed to the Tally sync agent...
    pull = await client.get("/api/v1/sync/outbound/orders", headers=agent_headers)
    assert [o["order_reference"] for o in pull.json()] == ["ORD-PACKEARLY01"]

    # ...and still counts towards the customer's credit exposure.
    await db_session.refresh(customer)
    exposure = await calculate_effective_exposure(
        db_session, tenant_id=tenant.id, customer=customer
    )
    assert exposure == Decimal("2000.00")

    # Write-back ACK records the Tally sync without moving fulfilment backwards.
    ack = await client.post(
        "/api/v1/sync/outbound/orders/ORD-PACKEARLY01/ack", headers=agent_headers,
        json={"status": "synced", "tally_voucher_id": "SO-77"},
    )
    assert ack.status_code == 200
    assert ack.json()["order_status"] == OrderStatus.PACKED.value
    assert ack.json()["erp_sync_status"] == ErpSyncStatus.SYNCED.value


async def test_task_completion_rejects_backward_and_unapproved_order_transitions(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    tenant = Tenant(name="Transitions", slug="transitions")
    db_session.add(tenant)
    await db_session.flush()
    rider = _user(tenant, UserRole.DELIVERY_RIDER, "rider@tr.in", "+919800000011")
    other_rider = _user(tenant, UserRole.DELIVERY_RIDER, "rider2@tr.in", "+919800000012")
    customer = Customer(
        tenant_id=tenant.id, whatsapp_phone="919800005555", name="Transit Mart",
        credit_limit=Decimal("0"), ledger_balance=Decimal("0"),
    )
    db_session.add_all([rider, other_rider, customer])
    await db_session.flush()

    def _order(ref: str, order_status: OrderStatus) -> Order:
        return Order(
            tenant_id=tenant.id, order_reference=ref, customer_id=customer.id,
            status=order_status.value, subtotal=Decimal("1"), tax_amount=Decimal("0"),
            total_amount=Decimal("1"), erp_sync_status=ErpSyncStatus.NOT_READY.value,
        )

    dispatched = _order("ORD-TR-DISPATCHED", OrderStatus.DISPATCHED)
    pending = _order("ORD-TR-PENDING", OrderStatus.PENDING_APPROVAL)
    db_session.add_all([dispatched, pending])
    await db_session.flush()

    def _delivery(order: Order, assignee: User | None = None) -> Task:
        return Task(
            tenant_id=tenant.id, order_id=order.id, task_type=TaskType.DELIVERY.value,
            assigned_role=UserRole.DELIVERY_RIDER.value,
            assigned_user_id=assignee.id if assignee else None, status=TaskStatus.OPEN.value,
        )

    backwards = _delivery(dispatched)
    on_pending = _delivery(pending)
    someone_elses = _delivery(dispatched, other_rider)
    db_session.add_all([backwards, on_pending, someone_elses])
    await db_session.commit()

    headers = await _login(client, "transitions", "rider@tr.in")

    resp = await client.patch(
        f"/api/v1/tasks/{backwards.id}/status", headers=headers,
        json={"status": "completed", "order_status": "packed"},
    )
    assert resp.status_code == 409  # dispatched -> packed is backwards

    resp = await client.patch(
        f"/api/v1/tasks/{on_pending.id}/status", headers=headers,
        json={"status": "completed", "order_status": "delivered"},
    )
    assert resp.status_code == 409  # cannot fulfil an order still awaiting credit approval

    resp = await client.patch(
        f"/api/v1/tasks/{someone_elses.id}/status", headers=headers,
        json={"status": "completed", "order_status": "delivered"},
    )
    assert resp.status_code == 403  # assigned to another rider

    # Rejected calls changed nothing.
    for task in (backwards, on_pending, someone_elses):
        status_now = (
            await db_session.execute(
                select(Task.status).where(Task.id == task.id).execution_options(
                    populate_existing=True
                )
            )
        ).scalar_one()
        assert status_now == TaskStatus.OPEN.value


# -------------------------------------------------------- 2. dealer data isolation


async def test_dealer_sees_only_own_orders_and_cannot_list_tasks(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    tenant = Tenant(name="Dealer Iso", slug="dealer-iso")
    db_session.add(tenant)
    await db_session.flush()
    # Dealer user stored with +91 formatting; customer stored in WhatsApp format.
    dealer = _user(tenant, UserRole.DEALER, "dealer@iso.in", "+91 98000 06666")
    mine = Customer(
        tenant_id=tenant.id, whatsapp_phone="919800006666", name="Mine",
        credit_limit=Decimal("0"), ledger_balance=Decimal("0"),
    )
    theirs = Customer(
        tenant_id=tenant.id, whatsapp_phone="919800007777", name="Theirs",
        credit_limit=Decimal("0"), ledger_balance=Decimal("0"),
    )
    db_session.add_all([dealer, mine, theirs])
    await db_session.flush()
    for ref, cust in (("ORD-ISO-MINE", mine), ("ORD-ISO-THEIRS", theirs)):
        o = Order(
            tenant_id=tenant.id, order_reference=ref, customer_id=cust.id,
            status=OrderStatus.CONFIRMED.value, subtotal=Decimal("5"), tax_amount=Decimal("0"),
            total_amount=Decimal("5"), erp_sync_status=ErpSyncStatus.QUEUED.value,
        )
        db_session.add(o)
        await db_session.flush()
        db_session.add(
            Task(
                tenant_id=tenant.id, order_id=o.id, task_type=TaskType.DISPATCH.value,
                assigned_role=UserRole.SALES_REP.value, status=TaskStatus.OPEN.value,
            )
        )
    await db_session.commit()

    headers = await _login(client, "dealer-iso", "dealer@iso.in")

    orders = await client.get("/api/v1/orders", headers=headers)
    assert orders.status_code == 200
    assert [o["order_reference"] for o in orders.json()] == ["ORD-ISO-MINE"]

    tasks = await client.get("/api/v1/tasks", headers=headers)
    assert tasks.status_code == 403


# ------------------------------------------- 3. re-run of a processed event


async def test_rerun_of_processed_confirm_event_does_not_duplicate_order(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    tenant, customer, _ = await _seed_ghee_customer(db_session, "rerun")
    place = _text_event(tenant, "wamid.RERUN_PLACE", customer.whatsapp_phone)
    confirm = _text_event(tenant, "wamid.RERUN_CONFIRM", customer.whatsapp_phone, "CONFIRM")
    db_session.add_all([place, confirm])
    await db_session.commit()
    storage = LocalMediaStorage(tmp_path)

    async def _run(event: WebhookEvent, result: AIExtractionResult):  # noqa: ANN202
        return await process_ready_webhook_event(
            db_session, webhook_event_id=event.id, stt_provider=StubSTT(),
            extraction_provider=StubExtractor(result), storage=storage,
        )

    await _run(place, PLACE_GHEE)
    first = await _run(confirm, CONFIRM)
    assert first.order_reference is not None

    # ARQ re-runs the same job (e.g. after a worker crash): the media step must not reset the
    # event, and the orchestrator must not create a second order.
    refetched = await fetch_and_store_event_media(db_session, webhook_event_id=confirm.id)
    assert refetched.processing_status == "processed"
    second = await _run(confirm, CONFIRM)
    assert second.already_processed is True
    assert second.order_reference is None

    assert await _count(db_session, Order, Order.customer_id == customer.id) == 1


# --------------------------------------------------- 4. concurrent messages


async def test_concurrent_messages_from_same_customer_are_serialized(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    tenant, customer, _ = await _seed_ghee_customer(db_session, "race")
    events = {
        key: _text_event(tenant, f"wamid.RACE_{key}", customer.whatsapp_phone)
        for key in ("place1", "place2", "confirm1", "confirm2")
    }
    db_session.add_all(events.values())
    await db_session.commit()
    storage = LocalMediaStorage(tmp_path)

    async def _run(event: WebhookEvent, result: AIExtractionResult):  # noqa: ANN202
        async with session_factory() as session:
            return await process_ready_webhook_event(
                session, webhook_event_id=event.id, stt_provider=StubSTT(),
                extraction_provider=StubExtractor(result, delay=0.3), storage=storage,
            )

    # Two first messages at once used to create two conversation rows, after which every
    # message from the customer crashed with MultipleResultsFound.
    await asyncio.gather(_run(events["place1"], PLACE_GHEE), _run(events["place2"], PLACE_GHEE))
    assert await _count(db_session, Conversation, Conversation.customer_id == customer.id) == 1

    # Two CONFIRMs at once (double tap, or Meta delivering both) used to create two orders.
    outcomes = await asyncio.gather(
        _run(events["confirm1"], CONFIRM), _run(events["confirm2"], CONFIRM)
    )
    assert sum(1 for o in outcomes if o.order_reference) == 1
    assert await _count(db_session, Order, Order.customer_id == customer.id) == 1

    conv_state = (
        await db_session.execute(
            select(Conversation.state).where(Conversation.customer_id == customer.id)
        )
    ).scalar_one()
    assert conv_state == ConversationState.IDLE.value


# ------------------------------------------- 5. Tally phone formats vs WhatsApp


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("9876543210", "919876543210"),
        ("09876543210", "919876543210"),
        ("+91 98765-43210", "919876543210"),
        ("919876543210", "919876543210"),
        ("0091 98765 43210", "919876543210"),
        ("+1 415 555 0100", "14155550100"),
        ("", ""),
    ],
)
def test_normalize_phone_matches_whatsapp_wire_format(raw: str, expected: str) -> None:
    assert normalize_phone(raw) == expected


async def test_customers_synced_with_local_tally_numbers_are_recognised_on_whatsapp(
    client: AsyncClient, db_session: AsyncSession, tmp_path: Path
) -> None:
    tenant, _, token = await _seed_agent(db_session, "phone-fmt")
    db_session.add(
        CatalogItem(
            tenant_id=tenant.id, sku="GHEE-1L", tally_item_name="Desi Ghee 1L", unit="TIN",
            base_price=Decimal("600.00"), stock_qty=Decimal("10"),
        )
    )
    await db_session.commit()

    resp = await client.post(
        "/api/v1/sync/inbound/customers",
        headers={"X-Sync-Agent-Token": token},
        json={
            "customers": [
                {"whatsapp_phone": "9876543210", "name": "Ten Digit Traders"},
                {"whatsapp_phone": "098765 43211", "name": "Trunk Zero Traders"},
            ]
        },
    )
    assert resp.status_code == 200
    stored = (
        await db_session.execute(
            select(Customer.whatsapp_phone).where(Customer.tenant_id == tenant.id)
        )
    ).scalars().all()
    assert sorted(stored) == ["919876543210", "919876543211"]

    # Meta sends the sender with country code; the customer must be found, not escalated.
    event = _text_event(tenant, "wamid.PHONE_FMT_1", "919876543210")
    db_session.add(event)
    await db_session.commit()
    outcome = await process_ready_webhook_event(
        db_session, webhook_event_id=event.id, stt_provider=StubSTT(),
        extraction_provider=StubExtractor(PLACE_GHEE), storage=LocalMediaStorage(tmp_path),
    )
    assert "not yet linked" not in outcome.reply_text
    assert outcome.conversation_state == ConversationState.AWAITING_CONFIRMATION.value


# ------------------------------------------- 7. failed write-back can be retried


async def test_failed_tally_writeback_can_be_requeued_and_stale_acks_are_ignored(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    tenant, _, token = await _seed_agent(db_session, "requeue")
    agent_headers = {"X-Sync-Agent-Token": token}
    manager = _user(tenant, UserRole.MANAGER, "mgr@rq.in", "+919800000021")
    rep = _user(tenant, UserRole.SALES_REP, "rep@rq.in", "+919800000022")
    customer = Customer(
        tenant_id=tenant.id, whatsapp_phone="919800008888", name="Retry Mart",
        tally_ledger_name="Retry Mart", credit_limit=Decimal("0"), ledger_balance=Decimal("0"),
    )
    db_session.add_all([manager, rep, customer])
    await db_session.flush()
    failed = Order(
        tenant_id=tenant.id, order_reference="ORD-RQ-FAILED", customer_id=customer.id,
        status=OrderStatus.CONFIRMED.value, subtotal=Decimal("10"), tax_amount=Decimal("0"),
        total_amount=Decimal("10"), erp_sync_status=ErpSyncStatus.FAILED.value,
    )
    rejected = Order(
        tenant_id=tenant.id, order_reference="ORD-RQ-REJECTED", customer_id=customer.id,
        status=OrderStatus.REJECTED.value, subtotal=Decimal("10"), tax_amount=Decimal("0"),
        total_amount=Decimal("10"), erp_sync_status=ErpSyncStatus.NOT_READY.value,
    )
    db_session.add_all([failed, rejected])
    await db_session.commit()

    # Failed orders are not offered to the agent until someone requeues them.
    pull = await client.get("/api/v1/sync/outbound/orders", headers=agent_headers)
    assert pull.json() == []

    rep_headers = await _login(client, "requeue", "rep@rq.in")
    mgr_headers = await _login(client, "requeue", "mgr@rq.in")
    assert (
        await client.post(f"/api/v1/orders/{failed.id}/erp-requeue", headers=rep_headers)
    ).status_code == 403

    resp = await client.post(f"/api/v1/orders/{failed.id}/erp-requeue", headers=mgr_headers)
    assert resp.status_code == 200
    assert resp.json()["erp_sync_status"] == ErpSyncStatus.QUEUED.value
    assert (
        await client.post(f"/api/v1/orders/{failed.id}/erp-requeue", headers=mgr_headers)
    ).status_code == 409  # only failed orders

    pull = await client.get("/api/v1/sync/outbound/orders", headers=agent_headers)
    assert [o["order_reference"] for o in pull.json()] == ["ORD-RQ-FAILED"]

    ok = await client.post(
        "/api/v1/sync/outbound/orders/ORD-RQ-FAILED/ack", headers=agent_headers,
        json={"status": "synced", "tally_voucher_id": "SO-1"},
    )
    assert ok.status_code == 200

    # A late failure report must not overwrite the successful write-back...
    stale = await client.post(
        "/api/v1/sync/outbound/orders/ORD-RQ-FAILED/ack", headers=agent_headers,
        json={"status": "failed", "error_message": "old timeout"},
    )
    assert stale.status_code == 200
    assert stale.json()["erp_sync_status"] == ErpSyncStatus.SYNCED.value
    # ...nor may a different voucher replace it.
    other = await client.post(
        "/api/v1/sync/outbound/orders/ORD-RQ-FAILED/ack", headers=agent_headers,
        json={"status": "synced", "tally_voucher_id": "SO-2"},
    )
    assert other.status_code == 409

    # Rejected orders can never be marked as written to Tally.
    bad = await client.post(
        "/api/v1/sync/outbound/orders/ORD-RQ-REJECTED/ack", headers=agent_headers,
        json={"status": "synced", "tally_voucher_id": "SO-3"},
    )
    assert bad.status_code == 409


# ---------------------------------------- 8. Redis outage during webhook ingest


class FailingJobEnqueuer:
    async def enqueue(self, function_name: str, *args: object, **kwargs: object) -> str:
        raise ConnectionError("redis down")


async def test_webhook_survives_enqueue_failure_and_sweeper_requeues_stuck_events(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    tenant, _ = await _seed_wa_tenant(db_session, configured=True)
    client._transport.app.dependency_overrides[get_job_enqueuer] = FailingJobEnqueuer  # type: ignore[attr-defined]

    body = json.dumps(
        {
            "object": "whatsapp_business_account",
            "entry": [{"id": "WABA", "changes": [{"field": "messages", "value": {
                "metadata": {"phone_number_id": "109876543210"}, "messages": [
                {"from": "919811112222", "id": "wamid.REDIS_DOWN", "type": "text",
                 "text": {"body": "2 tin ghee"}}
            ]}}]}],
        }
    ).encode("utf-8")
    resp = await client.post(
        "/api/v1/webhooks/whatsapp/gupta-hw", content=body,
        headers={"X-Hub-Signature-256": _sign(body), "Content-Type": "application/json"},
    )
    # Meta gets a 200 (no retry storm); the event is persisted, waiting for the sweeper.
    assert resp.status_code == 200
    assert resp.json()["accepted"] == 1

    stuck = (
        await db_session.execute(
            select(WebhookEvent).where(WebhookEvent.meta_message_id == "wamid.REDIS_DOWN")
        )
    ).scalar_one()
    assert stuck.processing_status == "queued"

    fresh = _text_event(tenant, "wamid.FRESH", "919811112222")
    fresh.processing_status = "queued"
    done = _text_event(tenant, "wamid.DONE", "919811112222")
    done.processing_status = "processed"
    db_session.add_all([fresh, done])
    await db_session.commit()
    old = datetime.now(UTC) - timedelta(minutes=30)
    await db_session.execute(
        update(WebhookEvent)
        .where(WebhookEvent.id.in_([stuck.id, done.id]))
        .values(updated_at=old)
    )
    await db_session.commit()

    recorder = RecordingJobEnqueuer()
    requeued = await requeue_stuck_webhook_events(
        db_session, enqueuer=recorder, older_than=timedelta(minutes=5)
    )
    assert requeued == 1
    assert recorder.jobs == [
        (PROCESS_EVENT_JOB, (str(stuck.id),), {"_job_id": event_job_id(stuck.id)})
    ]
