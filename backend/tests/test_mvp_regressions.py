"""MVP pilot-readiness: tenant onboarding, WhatsApp opt-out, order-status replies, order
cancellation (including the Tally race), and admin visibility of delivery problems."""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from httpx import AsyncClient
from pydantic import ValidationError
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.cli import OnboardingError, TenantOnboardRequest, onboard_tenant
from app.integrations.whatsapp_client import MetaWhatsAppClient
from app.models.audit import AuditLog
from app.models.catalog import Customer
from app.models.order import (
    Conversation,
    ErpSyncStatus,
    Order,
    OrderStatus,
    Task,
    TaskStatus,
)
from app.models.tenant import SyncAgent
from app.schemas.ai import AIExtractionResult, CustomerIntent
from app.services.ai_orchestrator import (
    NO_RECENT_ORDERS_REPLY,
    OPT_IN_REPLY,
    OPT_OUT_REPLY,
)
from tests.conftest import FakeMetaAPI
from tests.test_critical_regressions import CONFIRM, PLACE_GHEE, _login
from tests.test_workflow_regressions import _say, _seed

PASSWORD = "StrongPass123!"
STATUS_Q = AIExtractionResult(intent=CustomerIntent.ORDER_STATUS, items=[], confidence=0.9)


def _onboard(**kw: str) -> TenantOnboardRequest:
    base = dict(
        slug="sharma-traders", name="Sharma Traders", admin_email="Owner@Sharma.in",
        admin_phone="+919800000001", admin_name="R. Sharma", admin_password=PASSWORD,
    )
    return TenantOnboardRequest(**{**base, **kw})


# ------------------------------------------------------------ tenant onboarding


async def test_onboarding_creates_tenant_and_an_admin_who_can_sign_in(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    result = await onboard_tenant(db_session, _onboard())
    assert result.admin.email == "owner@sharma.in" and result.admin.role == "admin"

    me = await client.get(
        "/api/v1/auth/me", headers=await _login(client, "sharma-traders", "owner@sharma.in")
    )
    assert me.status_code == 200 and me.json()["role"] == "admin"
    audit = (
        await db_session.execute(select(AuditLog).where(AuditLog.action == "tenant.created"))
    ).scalar_one()
    assert audit.tenant_id == result.tenant.id

    with pytest.raises(OnboardingError, match="already taken"):
        await onboard_tenant(db_session, _onboard(admin_email="x@y.in"))


def test_onboarding_validates_slug_email_and_password() -> None:
    for bad in (
        {"slug": "Sharma Traders"}, {"slug": "-x"}, {"slug": "a"},
        {"admin_email": "not-an-email"}, {"admin_password": "short"},
    ):
        with pytest.raises(ValidationError):
            _onboard(**bad)


# ------------------------------------------------------------ WhatsApp opt-out


async def test_stop_opts_out_of_updates_and_start_opts_back_in(
    client: AsyncClient, db_session: AsyncSession, meta_api: FakeMetaAPI,
    wa_client: MetaWhatsAppClient, tmp_path: Path,
) -> None:
    s = await _seed(db_session, "optout")
    tenant, phone = s["tenant"], s["customer"].whatsapp_phone

    # The AI is never asked: STOP is handled even if the model would call it an order.
    out = await _say(db_session, tenant, phone, PLACE_GHEE, tmp_path, wa=wa_client, text=" Stop ")
    assert out.reply_text == OPT_OUT_REPLY
    assert meta_api.texts[-1] == OPT_OUT_REPLY
    cust = (await db_session.execute(
        select(Customer).where(Customer.id == s["customer"].id)
        .execution_options(populate_existing=True)
    )).scalar_one()
    assert cust.wa_opted_out_at is not None
    assert (await db_session.execute(select(Order))).first() is None

    # Order updates are no longer sent, and the skip says why.
    await _say(db_session, tenant, phone, PLACE_GHEE, tmp_path)
    await _say(db_session, tenant, phone, CONFIRM, tmp_path)
    order = (await db_session.execute(select(Order))).scalar_one()
    sent_before = len(meta_api.sent)
    headers = await _login(client, "optout", s["manager"].email)
    resp = await client.post(
        f"/api/v1/orders/{order.id}/cancel", headers=headers, json={"reason": "Duplicate"}
    )
    assert resp.status_code == 200
    assert len(meta_api.sent) == sent_before
    skipped = (await db_session.execute(
        select(AuditLog).where(AuditLog.action == "customer.order_update_skipped")
    )).scalar_one()
    assert "opted out" in skipped.after_state["reason"]

    back = await _say(db_session, tenant, phone, PLACE_GHEE, tmp_path, wa=wa_client, text="START")
    assert back.reply_text == OPT_IN_REPLY
    await db_session.refresh(cust)
    assert cust.wa_opted_out_at is None
    actions = (await db_session.execute(
        select(AuditLog.action).where(AuditLog.action.like("customer.whatsapp_opted_%"))
    )).scalars().all()
    assert sorted(actions) == ["customer.whatsapp_opted_in", "customer.whatsapp_opted_out"]


async def test_stop_inside_a_sentence_is_not_an_opt_out(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    s = await _seed(db_session, "optout-sentence")
    out = await _say(db_session, s["tenant"], s["customer"].whatsapp_phone, STATUS_Q, tmp_path,
                     text="please stop the ghee order")
    assert out.reply_text != OPT_OUT_REPLY
    await db_session.refresh(s["customer"])
    assert s["customer"].wa_opted_out_at is None


# ------------------------------------------------------------ order status


async def test_order_status_lists_the_customers_recent_orders(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    s = await _seed(db_session, "status")
    tenant, cust = s["tenant"], s["customer"]
    phone = cust.whatsapp_phone

    none = await _say(db_session, tenant, phone, STATUS_Q, tmp_path)
    assert none.reply_text == NO_RECENT_ORDERS_REPLY and not none.escalated

    def _o(ref: str, st: OrderStatus, age_days: int, customer: Customer = cust) -> Order:
        return Order(
            tenant_id=tenant.id, order_reference=ref, customer_id=customer.id, status=st.value,
            subtotal=Decimal("10"), tax_amount=Decimal("0"), total_amount=Decimal("10"),
            erp_sync_status=ErpSyncStatus.SYNCED.value,
            created_at=datetime.now(UTC) - timedelta(days=age_days),
        )

    other = Customer(tenant_id=tenant.id, whatsapp_phone="919811100099", name="Other",
                     credit_limit=Decimal("0"), ledger_balance=Decimal("0"))
    db_session.add(other)
    await db_session.flush()
    db_session.add_all([
        _o("ORD-NEWEST", OrderStatus.DISPATCHED, 0),
        _o("ORD-MIDDLE", OrderStatus.PENDING_APPROVAL, 1),
        _o("ORD-OLDER", OrderStatus.DELIVERED, 2),
        _o("ORD-FOURTH", OrderStatus.DELIVERED, 3),   # beyond the 3 shown
        _o("ORD-ANCIENT", OrderStatus.DELIVERED, 45),  # beyond 30 days
        _o("ORD-NOTMINE", OrderStatus.PACKED, 0, other),
    ])
    await db_session.commit()

    reply = (await _say(db_session, tenant, phone, STATUS_Q, tmp_path)).reply_text
    lines = reply.splitlines()
    assert [ln.split()[1] for ln in lines[1:]] == ["ORD-NEWEST", "ORD-MIDDLE", "ORD-OLDER"]
    assert "dispatched, on the way" in lines[1]
    assert "awaiting credit approval" in lines[2]
    assert "ORD-NOTMINE" not in reply and "ORD-ANCIENT" not in reply

    # A customer whose only order is older than 30 days hears there are no recent orders.
    lapsed = Customer(tenant_id=tenant.id, whatsapp_phone="919811100098", name="Lapsed",
                      credit_limit=Decimal("0"), ledger_balance=Decimal("0"))
    db_session.add(lapsed)
    await db_session.flush()
    db_session.add(_o("ORD-LAPSED", OrderStatus.DELIVERED, 40, lapsed))
    await db_session.commit()
    lapsed_reply = await _say(db_session, tenant, lapsed.whatsapp_phone, STATUS_Q, tmp_path)
    assert lapsed_reply.reply_text == NO_RECENT_ORDERS_REPLY


# ------------------------------------------------------------ cancellation


async def _confirmed_order(db: AsyncSession, s: dict, tmp: Path) -> Order:
    await _say(db, s["tenant"], s["customer"].whatsapp_phone, PLACE_GHEE, tmp)
    out = await _say(db, s["tenant"], s["customer"].whatsapp_phone, CONFIRM, tmp)
    return (await db.execute(
        select(Order).where(Order.order_reference == out.order_reference)
    )).scalar_one()


async def _reload(db: AsyncSession, order_id: uuid.UUID) -> Order:
    return (await db.execute(
        select(Order).where(Order.id == order_id).execution_options(populate_existing=True)
    )).scalar_one()


async def test_cancel_before_tally_removes_it_from_the_queue_closes_tasks_and_tells_customer(
    client: AsyncClient, db_session: AsyncSession, meta_api: FakeMetaAPI, tmp_path: Path
) -> None:
    s = await _seed(db_session, "cancel-q")
    order = await _confirmed_order(db_session, s, tmp_path)
    assert order.erp_sync_status == ErpSyncStatus.QUEUED.value
    mgr = await _login(client, "cancel-q", s["manager"].email)
    rep = await _login(client, "cancel-q", s["rep"].email)

    assert (await client.post(f"/api/v1/orders/{order.id}/cancel", headers=rep,
                              json={"reason": "Customer called"})).status_code == 403
    assert (await client.post(f"/api/v1/orders/{order.id}/cancel", headers=mgr,
                              json={"reason": ""})).status_code == 422

    resp = await client.post(f"/api/v1/orders/{order.id}/cancel", headers=mgr,
                             json={"reason": "Customer called"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "cancelled" and body["cancel_reason"] == "Customer called"
    assert body["tally_cancel_required"] is False

    order = await _reload(db_session, order.id)
    assert order.erp_sync_status == ErpSyncStatus.NOT_READY.value  # agent won't fetch it
    tasks = (await db_session.execute(select(Task).where(Task.order_id == order.id))).scalars()
    assert {t.status for t in tasks} == {TaskStatus.COMPLETED.value}
    assert "has been cancelled" in meta_api.texts[-1]

    again = await client.post(f"/api/v1/orders/{order.id}/cancel", headers=mgr,
                              json={"reason": "again"})
    assert again.status_code == 409


async def test_cancel_after_tally_write_flags_it_until_staff_confirm(
    client: AsyncClient, db_session: AsyncSession, tmp_path: Path
) -> None:
    s = await _seed(db_session, "cancel-synced")
    order = await _confirmed_order(db_session, s, tmp_path)
    await db_session.execute(
        update(Order).where(Order.id == order.id).values(
            erp_sync_status=ErpSyncStatus.SYNCED.value, status=OrderStatus.PACKED.value,
            tally_voucher_id="SO-77",
        )
    )
    await db_session.commit()
    mgr = await _login(client, "cancel-synced", s["manager"].email)

    resp = await client.post(f"/api/v1/orders/{order.id}/cancel", headers=mgr,
                             json={"reason": "Out of stock"})
    assert resp.json()["tally_cancel_required"] is True
    pending = await client.get("/api/v1/orders", headers=mgr,
                               params={"tally_cancel_required": "true"})
    assert [o["order_reference"] for o in pending.json()] == [order.order_reference]
    assert pending.json()[0]["customer_name"] == "Sharma Kirana"

    done = await client.post(f"/api/v1/orders/{order.id}/tally-cancel-done", headers=mgr)
    assert done.status_code == 200 and done.json()["tally_cancel_required"] is False
    assert (await client.post(f"/api/v1/orders/{order.id}/tally-cancel-done",
                              headers=mgr)).status_code == 409


async def test_delivered_order_cannot_be_cancelled(
    client: AsyncClient, db_session: AsyncSession, tmp_path: Path
) -> None:
    s = await _seed(db_session, "cancel-delivered")
    order = await _confirmed_order(db_session, s, tmp_path)
    await db_session.execute(
        update(Order).where(Order.id == order.id).values(status=OrderStatus.DELIVERED.value)
    )
    await db_session.commit()
    mgr = await _login(client, "cancel-delivered", s["manager"].email)
    resp = await client.post(f"/api/v1/orders/{order.id}/cancel", headers=mgr,
                             json={"reason": "late"})
    assert resp.status_code == 409


async def test_tally_write_that_lands_after_cancel_is_recorded_and_flagged(
    client: AsyncClient, db_session: AsyncSession, tmp_path: Path
) -> None:
    from app.core.security import generate_device_token

    s = await _seed(db_session, "cancel-race")
    raw, token_hash = generate_device_token()
    db_session.add(SyncAgent(tenant_id=s["tenant"].id, device_name="pc", token_hash=token_hash))
    await db_session.commit()
    agent = {"X-Sync-Agent-Token": raw}
    order = await _confirmed_order(db_session, s, tmp_path)

    # The agent fetches the order...
    fetched = await client.get("/api/v1/sync/outbound/orders", headers=agent)
    assert [o["order_reference"] for o in fetched.json()] == [order.order_reference]
    # ...staff cancel it while Tally is saving...
    mgr = await _login(client, "cancel-race", s["manager"].email)
    await client.post(f"/api/v1/orders/{order.id}/cancel", headers=mgr, json={"reason": "dup"})
    # ...and the agent reports the Sales Order was created.
    ack = await client.post(
        f"/api/v1/sync/outbound/orders/{order.order_reference}/ack", headers=agent,
        json={"status": "synced", "tally_voucher_id": "SO-9"},
    )
    assert ack.status_code == 200  # never rejected, or the agent would keep retrying
    order = await _reload(db_session, order.id)
    assert order.status == OrderStatus.CANCELLED.value
    assert (order.tally_voucher_id, order.tally_cancel_required) == ("SO-9", True)

    replay = await client.post(
        f"/api/v1/sync/outbound/orders/{order.order_reference}/ack", headers=agent,
        json={"status": "synced", "tally_voucher_id": "SO-9"},
    )
    assert replay.status_code == 200
    # A cancelled order is never offered to the agent again.
    assert (await client.get("/api/v1/sync/outbound/orders", headers=agent)).json() == []


# ------------------------------------------------------------ admin visibility


async def test_health_summary_shows_undelivered_updates_and_tally_cancellations(
    client: AsyncClient, db_session: AsyncSession, meta_api: FakeMetaAPI, tmp_path: Path
) -> None:
    s = await _seed(db_session, "health-mvp")
    order = await _confirmed_order(db_session, s, tmp_path)
    await db_session.execute(update(Conversation).values(
        last_customer_msg_at=datetime.now(UTC) - timedelta(days=2)
    ))
    await db_session.execute(update(Order).where(Order.id == order.id).values(
        erp_sync_status=ErpSyncStatus.SYNCED.value, tally_voucher_id="SO-1"
    ))
    await db_session.commit()
    mgr = await _login(client, "health-mvp", s["manager"].email)
    admin = await _login(client, "health-mvp", s["admin"].email)
    # Outside 24h with no template: the cancellation message is skipped.
    await client.post(f"/api/v1/orders/{order.id}/cancel", headers=mgr, json={"reason": "x y"})

    health = (await client.get("/api/v1/admin/health-summary", headers=admin)).json()
    assert health["customer_updates_skipped_24h"] == 1
    assert health["customer_updates_failed_24h"] == 0
    assert "no order-update template" in health["last_customer_update_problem"]
    assert health["tally_cancellations_pending"] == 1


async def test_admin_lists_sync_agents_active_first(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    s = await _seed(db_session, "agents-list")
    admin = await _login(client, "agents-list", s["admin"].email)
    first = await client.post("/api/v1/admin/sync-agents", headers=admin,
                              json={"device_name": "old-pc"})
    await client.post("/api/v1/admin/sync-agents", headers=admin, json={"device_name": "new-pc"})
    await client.post(f"/api/v1/admin/sync-agents/{first.json()['agent']['id']}/revoke",
                      headers=admin)

    listed = await client.get("/api/v1/admin/sync-agents", headers=admin)
    assert [(a["device_name"], a["is_revoked"]) for a in listed.json()] == [
        ("new-pc", False), ("old-pc", True)
    ]
    assert "device_token" not in listed.json()[0]
    for role in ("rep", "manager"):  # agent tokens and devices are admin-only
        other = await _login(client, "agents-list", s[role].email)
        assert (await client.get("/api/v1/admin/sync-agents", headers=other)).status_code == 403


# ------------------------------------------------------------ monitoring


def test_error_tracking_is_off_without_dsn_and_never_sends_tokens_or_bodies() -> None:
    from app.core.config import get_settings
    from app.core.monitoring import init_monitoring, sentry_options

    assert get_settings().sentry_dsn is None
    assert init_monitoring("api") is False

    settings = get_settings().model_copy(update={"sentry_dsn": "https://k@o0.ingest.sentry.io/1"})
    opts = sentry_options(settings, "worker")
    collect = opts["data_collection"]
    assert collect["url_query_params"] == {"mode": "off"}  # signed invoice links: ?token=
    assert collect["http_headers"] == {"request": {"mode": "off"}}  # bearer / agent tokens
    assert collect["http_bodies"] == [] and opts["max_request_body_size"] == "never"
    assert collect["user_info"] is False and collect["stack_frame_variables"] is False

    import sentry_sdk

    sentry_sdk.init(**{**opts, "dsn": None})  # validates every option name against the SDK
