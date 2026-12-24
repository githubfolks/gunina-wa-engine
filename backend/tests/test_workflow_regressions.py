"""Regression tests for the WhatsApp customer flow and fulfilment/admin fixes: escalation
tasks, confirm safety, draft expiry, price changes, customer approval messages, step-by-step
fulfilment, media retries, the per-message attempt cap, user offboarding, rep assignment
and GUID-keyed customer sync."""

import itertools
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from arq import Retry
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.security import encrypt_secret
from app.integrations.whatsapp_client import MetaWhatsAppClient
from app.models.audit import AuditLog
from app.models.catalog import CatalogItem, Customer
from app.models.order import (
    Conversation,
    ConversationState,
    Order,
    Task,
    TaskType,
    WebhookEvent,
)
from app.models.tenant import Tenant, UserRole
from app.schemas.ai import AIExtractionResult, CustomerIntent, ExtractedLineItem
from app.services import ai_orchestrator
from app.services.ai_orchestrator import (
    AI_FAILURE_REPLY,
    CONFIRM_PROMPT,
    DRAFT_EXPIRED_REPLY,
    PRICE_CHANGED_PREFIX,
    process_ready_webhook_event,
)
from app.services.media_storage import LocalMediaStorage
from app.services.whatsapp_service import (
    MEDIA_FAILURE_REPLY,
    MediaDownloadRetry,
    fetch_and_store_event_media,
)
from app.workers import arq_worker
from tests.conftest import FakeMetaAPI, RecordingPushProvider
from tests.test_critical_regressions import (  # noqa: F401  (session_factory is a fixture)
    CONFIRM,
    PLACE_GHEE,
    StubExtractor,
    StubSTT,
    _login,
    _user,
    session_factory,
)
from tests.test_sync_api import _seed_agent

PASSWORD = "StrongPass123!"
_ids = itertools.count(1)

UNKNOWN_ITEM = AIExtractionResult(
    intent=CustomerIntent.PLACE_ORDER,
    items=[ExtractedLineItem(raw_item_name="Unicorn Oil", quantity=Decimal("1"))],
    confidence=0.95,
)


async def _seed(db: AsyncSession, slug: str, *, with_rep: bool = True) -> dict[str, Any]:
    tenant = Tenant(
        name=f"Shop {slug}", slug=slug, wa_phone_number_id="10987",
        wa_access_token_enc=encrypt_secret("EAAG_token_value"),
    )
    db.add(tenant)
    await db.flush()
    rep = _user(tenant, UserRole.SALES_REP, f"rep@{slug}.in", "+919700000001")
    rep.fcm_tokens = ["ExpoTok[rep]"]
    other_rep = _user(tenant, UserRole.SALES_REP, f"rep2@{slug}.in", "+919700000002")
    other_rep.fcm_tokens = ["ExpoTok[rep2]"]
    manager = _user(tenant, UserRole.MANAGER, f"mgr@{slug}.in", "+919700000003")
    admin = _user(tenant, UserRole.ADMIN, f"admin@{slug}.in", "+919700000004")
    db.add_all([rep, other_rep, manager, admin])
    await db.flush()
    customer = Customer(
        tenant_id=tenant.id, whatsapp_phone="919811100001", name="Sharma Kirana",
        tally_ledger_name="Sharma Kirana", credit_limit=Decimal("100000"),
        ledger_balance=Decimal("0"), last_synced_at=datetime.now(UTC),
        assigned_sales_rep_id=rep.id if with_rep else None,
    )
    item = CatalogItem(
        tenant_id=tenant.id, sku="GHEE-1L", tally_item_name="Desi Ghee 1L", unit="TIN",
        base_price=Decimal("600.00"), stock_qty=Decimal("100"),
    )
    db.add_all([customer, item])
    await db.commit()
    return {"tenant": tenant, "rep": rep, "other_rep": other_rep, "manager": manager,
            "admin": admin, "customer": customer, "item": item}


async def _say(
    db: AsyncSession, tenant: Tenant, phone: str, result: AIExtractionResult, tmp: Path,
    *, push: RecordingPushProvider | None = None, wa: MetaWhatsAppClient | None = None,
    text: str = "msg",
) -> ai_orchestrator.OrchestrationOutcome:
    event = WebhookEvent(
        tenant_id=tenant.id, meta_message_id=f"wamid.T{next(_ids)}", sender_phone=phone,
        message_type="text", text_body=text, payload_hash="h", signature_valid=True,
        processing_status="ready_for_ai",
    )
    db.add(event)
    await db.commit()
    return await process_ready_webhook_event(
        db, webhook_event_id=event.id, stt_provider=StubSTT(),
        extraction_provider=StubExtractor(result), storage=LocalMediaStorage(tmp),
        push_provider=push, wa_client=wa,
    )


async def _tasks(db: AsyncSession, task_type: TaskType) -> list[Task]:
    return list(
        (await db.execute(select(Task).where(Task.task_type == task_type.value))).scalars()
    )


# ------------------------------------------------------------------ escalations


async def test_bot_handoff_opens_one_escalation_task_for_the_customers_rep(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    s = await _seed(db_session, "esc")
    push = RecordingPushProvider()
    phone = s["customer"].whatsapp_phone

    out = await _say(db_session, s["tenant"], phone, UNKNOWN_ITEM, tmp_path, push=push,
                     text="1 unicorn oil")
    assert out.escalated
    [task] = await _tasks(db_session, TaskType.ESCALATION)
    assert task.assigned_user_id == s["rep"].id
    assert task.customer_id == s["customer"].id and task.order_id is None
    assert "1 unicorn oil" in (task.notes or "")
    assert push.sent[-1]["tokens"] == ["ExpoTok[rep]"]
    assert push.sent[-1]["data"]["type"] == "escalation"  # type: ignore[index]

    # A second message the bot can't handle adds to the same task; no second push.
    await _say(db_session, s["tenant"], phone, UNKNOWN_ITEM, tmp_path, push=push,
               text="2 dragon ghee")
    [task] = await _tasks(db_session, TaskType.ESCALATION)
    await db_session.refresh(task)
    assert "2 dragon ghee" in (task.notes or "") and "1 unicorn oil" in (task.notes or "")
    assert len(push.sent) == 1


async def test_escalation_without_assigned_rep_goes_to_all_reps_and_is_closed_with_notes(
    client: AsyncClient, db_session: AsyncSession, tmp_path: Path
) -> None:
    s = await _seed(db_session, "esc-team", with_rep=False)
    push = RecordingPushProvider()
    await _say(db_session, s["tenant"], s["customer"].whatsapp_phone, UNKNOWN_ITEM, tmp_path,
               push=push)
    assert push.sent[-1]["tokens"] == ["ExpoTok[rep2]", "ExpoTok[rep]"]

    headers = await _login(client, "esc-team", s["rep"].email)
    listed = (await client.get("/api/v1/tasks?status=open", headers=headers)).json()
    [item] = [t for t in listed if t["task_type"] == "escalation"]
    assert item["customer_name"] == "Sharma Kirana"
    assert item["customer_phone"] == s["customer"].whatsapp_phone
    assert item["order_id"] is None

    wrong = await client.patch(f"/api/v1/tasks/{item['id']}/status", headers=headers,
                               json={"order_status": "delivered"})
    assert wrong.status_code == 400
    done = await client.patch(f"/api/v1/tasks/{item['id']}/status", headers=headers,
                              json={"status": "completed", "notes": "Called; it's mustard oil"})
    assert done.status_code == 200, done.text
    assert done.json()["status"] == "completed"
    assert "mustard oil" in done.json()["notes"]


async def test_unknown_number_gets_reply_but_no_task(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    s = await _seed(db_session, "esc-unknown")
    out = await _say(db_session, s["tenant"], "919999999999", UNKNOWN_ITEM, tmp_path)
    assert out.escalated
    assert await _tasks(db_session, TaskType.ESCALATION) == []


async def test_push_to_deactivated_assigned_rep_falls_back_to_all_reps(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    s = await _seed(db_session, "esc-inactive")
    s["rep"].is_active = False
    await db_session.commit()
    push = RecordingPushProvider()
    await _say(db_session, s["tenant"], s["customer"].whatsapp_phone, UNKNOWN_ITEM, tmp_path,
               push=push)
    assert push.sent[-1]["tokens"] == ["ExpoTok[rep2]"]


# ------------------------------------------------------------- confirm safety


async def test_unsure_confirmation_never_places_an_order(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    s = await _seed(db_session, "conf-low")
    phone = s["customer"].whatsapp_phone
    await _say(db_session, s["tenant"], phone, PLACE_GHEE, tmp_path)
    unsure = AIExtractionResult(intent=CustomerIntent.CONFIRM_ORDER, confidence=0.3)
    out = await _say(db_session, s["tenant"], phone, unsure, tmp_path)
    assert out.reply_text == CONFIRM_PROMPT
    assert out.conversation_state == ConversationState.AWAITING_CONFIRMATION.value
    assert (await db_session.execute(select(Order))).scalars().all() == []

    out = await _say(db_session, s["tenant"], phone, CONFIRM, tmp_path)
    assert out.order_reference is not None  # a clear CONFIRM still works


async def test_stale_draft_expires_instead_of_being_confirmed(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    s = await _seed(db_session, "conf-stale")
    phone = s["customer"].whatsapp_phone
    await _say(db_session, s["tenant"], phone, PLACE_GHEE, tmp_path)
    conv = (await db_session.execute(select(Conversation))).scalar_one()
    old = dict(conv.draft_payload)
    old["created_at"] = (datetime.now(UTC) - timedelta(days=3)).isoformat()
    conv.draft_payload = old
    await db_session.commit()

    out = await _say(db_session, s["tenant"], phone, CONFIRM, tmp_path)
    assert out.reply_text == DRAFT_EXPIRED_REPLY
    assert out.conversation_state == ConversationState.IDLE.value
    assert (await db_session.execute(select(Order))).scalars().all() == []


async def test_price_change_after_summary_asks_again_before_ordering(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    s = await _seed(db_session, "conf-price")
    phone = s["customer"].whatsapp_phone
    await _say(db_session, s["tenant"], phone, PLACE_GHEE, tmp_path)  # 2 x 600
    s["item"].base_price = Decimal("650.00")  # Tally price revision arrives
    await db_session.commit()

    out = await _say(db_session, s["tenant"], phone, CONFIRM, tmp_path)
    assert out.reply_text.startswith(PRICE_CHANGED_PREFIX)
    assert "Rs.1300.00" in out.reply_text
    assert (await db_session.execute(select(Order))).scalars().all() == []

    out = await _say(db_session, s["tenant"], phone, CONFIRM, tmp_path)
    order = (await db_session.execute(select(Order))).scalar_one()
    assert out.order_reference == order.order_reference
    assert order.total_amount == Decimal("1300.00")


# ------------------------------------------------- customer approval messages


async def _pending_order(db: AsyncSession, s: dict[str, Any], tmp: Path) -> Task:
    s["customer"].credit_limit = Decimal("100.00")
    await db.commit()
    phone = s["customer"].whatsapp_phone
    await _say(db, s["tenant"], phone, PLACE_GHEE, tmp)
    await _say(db, s["tenant"], phone, CONFIRM, tmp)
    [task] = [t for t in await _tasks(db, TaskType.CREDIT_APPROVAL) if t.status == "open"]
    return task


async def test_customer_is_told_about_approval_and_rejection(
    client: AsyncClient, db_session: AsyncSession, meta_api: FakeMetaAPI, tmp_path: Path
) -> None:
    s = await _seed(db_session, "notify")
    task = await _pending_order(db_session, s, tmp_path)
    headers = await _login(client, "notify", s["manager"].email)

    resp = await client.post(f"/api/v1/tasks/{task.id}/approve", headers=headers)
    assert resp.status_code == 200
    [msg] = meta_api.sent
    assert msg["to"] == s["customer"].whatsapp_phone
    assert "has been approved" in msg["text"]["body"]

    # Rejection of a second order, more than 24h after the customer last wrote, with a
    # template configured -> template message with the order reference.
    task2 = await _pending_order(db_session, s, tmp_path)
    await db_session.execute(
        update(Conversation).values(last_customer_msg_at=datetime.now(UTC) - timedelta(days=2))
    )
    await db_session.commit()
    admin_headers = await _login(client, "notify", s["admin"].email)
    cfg = await client.put("/api/v1/admin/whatsapp-templates", headers=admin_headers,
                           json={"order_update_template": "order_update"})
    assert cfg.status_code == 200 and cfg.json()["order_update_template"] == "order_update"

    resp = await client.post(f"/api/v1/tasks/{task2.id}/reject", headers=headers)
    assert resp.status_code == 200
    template = meta_api.sent[-1]
    assert template["type"] == "template"
    assert template["template"]["name"] == "order_update"
    params = template["template"]["components"][0]["parameters"]
    order2 = (
        await db_session.execute(select(Order).where(Order.id == task2.order_id))
    ).scalar_one()
    assert params[0]["text"] == order2.order_reference
    assert "could not be approved" in params[1]["text"]


async def test_late_approval_without_template_is_logged_for_staff(
    client: AsyncClient, db_session: AsyncSession, meta_api: FakeMetaAPI, tmp_path: Path
) -> None:
    s = await _seed(db_session, "notify-skip")
    task = await _pending_order(db_session, s, tmp_path)
    await db_session.execute(
        update(Conversation).values(last_customer_msg_at=datetime.now(UTC) - timedelta(days=2))
    )
    await db_session.commit()
    headers = await _login(client, "notify-skip", s["manager"].email)
    resp = await client.post(f"/api/v1/tasks/{task.id}/approve", headers=headers)
    assert resp.status_code == 200
    assert meta_api.sent == []
    skipped = (
        await db_session.execute(
            select(AuditLog).where(AuditLog.action == "customer.order_update_skipped")
        )
    ).scalar_one()
    assert "24h" in skipped.after_state["reason"]  # type: ignore[index]


async def test_template_name_is_validated(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    s = await _seed(db_session, "tpl")
    headers = await _login(client, "tpl", s["admin"].email)
    bad = await client.put("/api/v1/admin/whatsapp-templates", headers=headers,
                           json={"order_update_template": "Order Update!"})
    assert bad.status_code == 422


# ------------------------------------------------------- step-by-step fulfilment


async def test_rep_moves_order_through_each_step_and_task_closes_on_delivery(
    client: AsyncClient, db_session: AsyncSession, tmp_path: Path
) -> None:
    s = await _seed(db_session, "fulfil")
    phone = s["customer"].whatsapp_phone
    await _say(db_session, s["tenant"], phone, PLACE_GHEE, tmp_path)
    out = await _say(db_session, s["tenant"], phone, CONFIRM, tmp_path)
    headers = await _login(client, "fulfil", s["rep"].email)
    task_id = out.task_id

    listed = (await client.get("/api/v1/tasks?status=open", headers=headers)).json()
    [item] = listed
    assert item["order_reference"] == out.order_reference
    assert item["order_status"] == "confirmed"

    missing = await client.patch(f"/api/v1/tasks/{task_id}/status", headers=headers, json={})
    assert missing.status_code == 400
    for step in ("packed", "dispatched"):
        resp = await client.patch(f"/api/v1/tasks/{task_id}/status", headers=headers,
                                  json={"order_status": step})
        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "open"
    back = await client.patch(f"/api/v1/tasks/{task_id}/status", headers=headers,
                              json={"order_status": "packed"})
    assert back.status_code == 409
    done = await client.patch(f"/api/v1/tasks/{task_id}/status", headers=headers,
                              json={"order_status": "delivered", "notes": "Left with owner"})
    assert done.status_code == 200
    assert done.json()["status"] == "completed"
    order = (await db_session.execute(select(Order))).scalar_one()
    await db_session.refresh(order)
    assert order.status == "delivered"


# ------------------------------------------------------------------ media retries


def _meta_media_client(status_code: int) -> httpx.AsyncClient:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET":
            return httpx.Response(status_code, text="upstream")
        return httpx.Response(200, json={"messages": [{"id": "wamid.X"}]})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def _media_event(db: AsyncSession, tenant: Tenant, phone: str) -> WebhookEvent:
    event = WebhookEvent(
        tenant_id=tenant.id, meta_message_id=f"wamid.M{next(_ids)}", sender_phone=phone,
        message_type="image", media_id="media-1", payload_hash="h", signature_valid=True,
        processing_status="queued",
    )
    db.add(event)
    await db.commit()
    return event


async def test_transient_media_failure_is_retried_but_a_permanent_one_is_not(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    s = await _seed(db_session, "media")
    phone = s["customer"].whatsapp_phone
    event = await _media_event(db_session, s["tenant"], phone)
    async with _meta_media_client(502) as http:
        client = MetaWhatsAppClient(base_url="https://graph.test", http_client=http)
        with pytest.raises(MediaDownloadRetry):
            await fetch_and_store_event_media(
                db_session, webhook_event_id=event.id, wa_client=client,
                storage=LocalMediaStorage(tmp_path), final_attempt=False,
            )
        await db_session.refresh(event)
        assert event.processing_status == "queued"

        final = await fetch_and_store_event_media(
            db_session, webhook_event_id=event.id, wa_client=client,
            storage=LocalMediaStorage(tmp_path), final_attempt=True,
        )
        assert final.processing_status == "media_failed"

    permanent = await _media_event(db_session, s["tenant"], phone)
    async with _meta_media_client(400) as http:
        client = MetaWhatsAppClient(base_url="https://graph.test", http_client=http)
        result = await fetch_and_store_event_media(
            db_session, webhook_event_id=permanent.id, wa_client=client,
            storage=LocalMediaStorage(tmp_path), final_attempt=False,
        )
    assert result.processing_status == "media_failed"


# ----------------------------------------------------------- worker attempt cap


@pytest.fixture
def worker_env(
    monkeypatch: pytest.MonkeyPatch,
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
    wa_client: MetaWhatsAppClient,
) -> RecordingPushProvider:
    push = RecordingPushProvider()
    monkeypatch.setattr(arq_worker, "AsyncSessionLocal", session_factory)
    monkeypatch.setattr(arq_worker, "MetaWhatsAppClient", lambda: wa_client)
    monkeypatch.setattr(arq_worker, "get_push_provider", lambda: push)
    return push


async def _event_row(db: AsyncSession, event_id: uuid.UUID) -> WebhookEvent:
    return (
        await db.execute(
            select(WebhookEvent)
            .where(WebhookEvent.id == event_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()


async def test_message_that_keeps_crashing_is_retried_then_failed_with_reply_and_task(
    db_session: AsyncSession, worker_env: RecordingPushProvider, meta_api: FakeMetaAPI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s = await _seed(db_session, "poison")
    event = WebhookEvent(
        tenant_id=s["tenant"].id, meta_message_id="wamid.POISON",
        sender_phone=s["customer"].whatsapp_phone, message_type="text", text_body="hello",
        payload_hash="h", signature_valid=True, processing_status="queued",
    )
    db_session.add(event)
    await db_session.commit()

    async def crash(*_: object, **__: object) -> None:
        raise RuntimeError("bug in pricing")

    monkeypatch.setattr(arq_worker, "process_ready_webhook_event", crash)
    max_attempts = arq_worker.get_settings().max_event_attempts
    for attempt in range(1, max_attempts):
        with pytest.raises(Retry):
            await arq_worker.process_inbound_whatsapp_event({}, str(event.id))
        assert (await _event_row(db_session, event.id)).attempts == attempt
    assert meta_api.sent == []  # nothing sent while retries remain

    assert await arq_worker.process_inbound_whatsapp_event({}, str(event.id)) == "failed"
    row = await _event_row(db_session, event.id)
    assert row.processing_status == "failed" and "bug in pricing" in (row.error_message or "")
    assert meta_api.texts == [AI_FAILURE_REPLY]
    [task] = await _tasks(db_session, TaskType.ESCALATION)
    assert task.assigned_user_id == s["rep"].id
    assert worker_env.sent[-1]["data"]["type"] == "escalation"  # type: ignore[index]

    # Finished: a later re-run (sweeper, duplicate job) does nothing.
    assert await arq_worker.process_inbound_whatsapp_event({}, str(event.id)) == "failed"
    assert (await _event_row(db_session, event.id)).attempts == max_attempts
    assert len(meta_api.sent) == 1


async def test_crash_on_the_last_run_is_given_up_on_the_next_run(
    db_session: AsyncSession, worker_env: RecordingPushProvider, meta_api: FakeMetaAPI,
) -> None:
    s = await _seed(db_session, "poison-crash")
    max_attempts = arq_worker.get_settings().max_event_attempts
    event = WebhookEvent(
        tenant_id=s["tenant"].id, meta_message_id="wamid.CRASHED",
        sender_phone=s["customer"].whatsapp_phone, message_type="text", text_body="hi",
        payload_hash="h", signature_valid=True, processing_status="ready_for_ai",
        attempts=max_attempts,  # the worker died during its last allowed run
    )
    db_session.add(event)
    await db_session.commit()
    assert await arq_worker.process_inbound_whatsapp_event({}, str(event.id)) == "failed"
    assert meta_api.texts == [AI_FAILURE_REPLY]


async def test_worker_retries_media_then_tells_the_customer(
    db_session: AsyncSession, worker_env: RecordingPushProvider, meta_api: FakeMetaAPI,
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    s = await _seed(db_session, "media-worker")
    event = await _media_event(db_session, s["tenant"], s["customer"].whatsapp_phone)

    original = meta_api.handler

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET":
            return httpx.Response(503, text="busy")
        return original(req)

    meta_api.handler = handler  # type: ignore[method-assign]
    monkeypatch.setattr(
        "app.services.whatsapp_service.get_media_storage", lambda: LocalMediaStorage(tmp_path)
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        flaky = MetaWhatsAppClient(base_url="https://graph.test", http_client=http)
        monkeypatch.setattr(arq_worker, "MetaWhatsAppClient", lambda: flaky)
        max_attempts = arq_worker.get_settings().max_event_attempts
        for _ in range(1, max_attempts):
            with pytest.raises(Retry):
                await arq_worker.process_inbound_whatsapp_event({}, str(event.id))
        assert meta_api.sent == []
        assert await arq_worker.process_inbound_whatsapp_event({}, str(event.id)) == (
            "media_failed"
        )
    assert meta_api.texts == [MEDIA_FAILURE_REPLY]
    assert (await _event_row(db_session, event.id)).processing_status == "media_failed"


# ---------------------------------------------------------------- offboarding


async def test_deactivating_a_rep_ends_access_and_hands_back_their_work(
    client: AsyncClient, db_session: AsyncSession, tmp_path: Path
) -> None:
    s = await _seed(db_session, "offboard")
    await _say(db_session, s["tenant"], s["customer"].whatsapp_phone, UNKNOWN_ITEM, tmp_path)
    login = await client.post("/api/v1/auth/login", json={
        "tenant_slug": "offboard", "email": s["rep"].email, "password": PASSWORD})
    rep_tokens = login.json()
    rep_headers = {"Authorization": f"Bearer {rep_tokens['access_token']}"}
    admin_headers = await _login(client, "offboard", s["admin"].email)

    resp = await client.patch(f"/api/v1/admin/users/{s['rep'].id}", headers=admin_headers,
                              json={"is_active": False})
    assert resp.status_code == 200 and resp.json()["is_active"] is False

    assert (await client.get("/api/v1/auth/me", headers=rep_headers)).status_code == 401
    refreshed = await client.post("/api/v1/auth/refresh",
                                  json={"refresh_token": rep_tokens["refresh_token"]})
    assert refreshed.status_code == 401
    await db_session.refresh(s["customer"])
    assert s["customer"].assigned_sales_rep_id is None
    [task] = await _tasks(db_session, TaskType.ESCALATION)
    await db_session.refresh(task)
    assert task.assigned_user_id is None
    await db_session.refresh(s["rep"])
    assert s["rep"].fcm_tokens == []

    # Rehired later: sessions from before the deactivation must not come back to life.
    back = await client.patch(f"/api/v1/admin/users/{s['rep'].id}", headers=admin_headers,
                              json={"is_active": True})
    assert back.status_code == 200
    stale = await client.post("/api/v1/auth/refresh",
                              json={"refresh_token": rep_tokens["refresh_token"]})
    assert stale.status_code == 401


async def test_admin_cannot_lock_themselves_out(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    s = await _seed(db_session, "self-lock")
    headers = await _login(client, "self-lock", s["admin"].email)
    for body in ({"is_active": False}, {"role": "manager"}):
        resp = await client.patch(f"/api/v1/admin/users/{s['admin'].id}", headers=headers,
                                  json=body)
        assert resp.status_code == 409
    ok = await client.patch(f"/api/v1/admin/users/{s['admin'].id}", headers=headers,
                            json={"full_name": "Owner"})
    assert ok.status_code == 200 and ok.json()["full_name"] == "Owner"


async def test_password_reset_signs_the_user_out(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    s = await _seed(db_session, "reset")
    login = await client.post("/api/v1/auth/login", json={
        "tenant_slug": "reset", "email": s["rep"].email, "password": PASSWORD})
    old_refresh = login.json()["refresh_token"]
    headers = await _login(client, "reset", s["admin"].email)
    resp = await client.post(f"/api/v1/admin/users/{s['rep'].id}/reset-password",
                             headers=headers, json={"new_password": "TempPass-2026"})
    assert resp.status_code == 204
    assert (await client.post("/api/v1/auth/refresh",
                              json={"refresh_token": old_refresh})).status_code == 401
    old = await client.post("/api/v1/auth/login", json={
        "tenant_slug": "reset", "email": s["rep"].email, "password": PASSWORD})
    assert old.status_code == 401
    new = await client.post("/api/v1/auth/login", json={
        "tenant_slug": "reset", "email": s["rep"].email, "password": "TempPass-2026"})
    assert new.status_code == 200


# -------------------------------------------------------------- rep assignment


async def test_assigning_a_rep_moves_open_customer_tasks(
    client: AsyncClient, db_session: AsyncSession, tmp_path: Path
) -> None:
    s = await _seed(db_session, "assign", with_rep=False)
    phone = s["customer"].whatsapp_phone
    await _say(db_session, s["tenant"], phone, PLACE_GHEE, tmp_path)
    await _say(db_session, s["tenant"], phone, CONFIRM, tmp_path)
    await _say(db_session, s["tenant"], phone, UNKNOWN_ITEM, tmp_path)
    mgr = await _login(client, "assign", s["manager"].email)
    url = f"/api/v1/customers/{s['customer'].id}/sales-rep"

    resp = await client.put(url, headers=mgr, json={"sales_rep_id": str(s["rep"].id)})
    assert resp.status_code == 200, resp.text
    assert resp.json()["assigned_sales_rep_id"] == str(s["rep"].id)
    tasks = (await db_session.execute(
        select(Task).execution_options(populate_existing=True))).scalars().all()
    assert {t.task_type for t in tasks} == {"dispatch", "escalation"}
    assert all(t.assigned_user_id == s["rep"].id for t in tasks)

    not_a_rep = await client.put(url, headers=mgr, json={"sales_rep_id": str(s["manager"].id)})
    assert not_a_rep.status_code == 422
    rep_headers = await _login(client, "assign", s["rep"].email)
    forbidden = await client.put(url, headers=rep_headers, json={"sales_rep_id": None})
    assert forbidden.status_code == 403


# ------------------------------------------------------- GUID-keyed customer sync


async def test_customer_sync_follows_the_tally_ledger_and_never_merges_ledgers(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    tenant, _, token = await _seed_agent(db_session, "guid-sync")
    headers = {"X-Sync-Agent-Token": token}

    def ledger(guid: str | None, name: str, phone: str, limit: str) -> dict[str, Any]:
        return {"whatsapp_phone": phone, "name": name, "tally_ledger_guid": guid,
                "tally_ledger_name": name, "credit_limit": limit, "ledger_balance": "0"}

    async def push(*rows: dict[str, Any]) -> dict[str, Any]:
        resp = await client.post("/api/v1/sync/inbound/customers", headers=headers,
                                 json={"customers": list(rows)})
        assert resp.status_code == 200, resp.text
        return resp.json()

    # A legacy customer created before GUIDs were tracked is adopted, not duplicated.
    db_session.add(Customer(tenant_id=tenant.id, whatsapp_phone="919800000010", name="Old",
                            credit_limit=Decimal("1"), ledger_balance=Decimal("0")))
    await db_session.commit()
    await push(ledger("G-A", "Alpha Traders", "9800000010", "5000"))
    # The ledger's mobile number changes in Tally: same customer, new number.
    await push(ledger("G-A", "Alpha Traders", "9800000011", "5000"))

    rows = (await db_session.execute(
        select(Customer).where(Customer.tenant_id == tenant.id)
        .execution_options(populate_existing=True))).scalars().all()
    assert len(rows) == 1
    assert rows[0].whatsapp_phone == "919800000011"
    assert rows[0].tally_ledger_guid == "G-A"

    # A second ledger with the same mobile is rejected; the first keeps its own data.
    summary = await push(ledger("G-B", "Beta Branch", "9800000011", "999999"))
    assert summary["failed"] == 1
    assert "Alpha Traders" in summary["errors"][0]
    await db_session.refresh(rows[0])
    assert rows[0].credit_limit == Decimal("5000.00")
    assert rows[0].name == "Alpha Traders"
