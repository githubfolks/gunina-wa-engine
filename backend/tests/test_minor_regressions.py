"""Regression tests for the minor-issue fixes: refresh-token rotation, shared rate limiting,
push notifications, webhook number check, pagination, media limits and the shared job pool."""

import itertools
import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import fakeredis
import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.rate_limit import RedisRateLimiter, SlidingWindowRateLimiter, client_ip
from app.integrations.whatsapp_client import MetaWhatsAppClient, WhatsAppAPIError
from app.models.audit import AuditLog
from app.models.order import Order, Task, TaskType, WebhookEvent
from app.models.tenant import RefreshToken, SyncAgent, Tenant, User, UserRole
from app.services import queue as queue_module
from app.services.ai_orchestrator import process_ready_webhook_event
from app.services.auth_service import purge_expired_refresh_tokens
from app.services.media_storage import LocalMediaStorage
from app.services.notification_service import alert_stale_sync_agents, notify_users
from tests.conftest import RecordingPushProvider
from tests.test_critical_regressions import (
    CONFIRM,
    PLACE_GHEE,
    StubExtractor,
    StubSTT,
    _login,
    _seed_ghee_customer,
    _text_event,
    _user,
)
from tests.test_sync_api import _seed_agent
from tests.test_whatsapp_gateway import _seed_wa_tenant, _sign

PASSWORD = "StrongPass123!"
_phones = itertools.count(1)


async def _login_tokens(client: AsyncClient, slug: str, email: str) -> dict[str, str]:
    resp = await client.post(
        "/api/v1/auth/login", json={"tenant_slug": slug, "email": email, "password": PASSWORD}
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _seed_user(db: AsyncSession, slug: str, role: UserRole = UserRole.ADMIN) -> User:
    tenant = Tenant(name=f"Tenant {slug}", slug=slug)
    db.add(tenant)
    await db.flush()
    user = _user(tenant, role, f"{role.value}@{slug}.in", "+919800000001")
    db.add(user)
    await db.commit()
    return user


async def _refresh(client: AsyncClient, token: str) -> httpx.Response:
    return await client.post("/api/v1/auth/refresh", json={"refresh_token": token})


# ------------------------------------------------------------ refresh tokens


async def test_refresh_rotates_and_reuse_of_old_token_revokes_the_whole_family(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    user = await _seed_user(db_session, "rot")
    first = await _login_tokens(client, "rot", user.email)

    rotated = await _refresh(client, first["refresh_token"])
    assert rotated.status_code == 200
    second = rotated.json()
    assert second["refresh_token"] != first["refresh_token"]

    # A retry of the old token right after rotating (lost response, double tap) is just
    # refused; it does not log the user out everywhere.
    assert (await _refresh(client, first["refresh_token"])).status_code == 401
    third = await _refresh(client, second["refresh_token"])
    assert third.status_code == 200

    # Replayed long after rotation: treat as stolen and revoke every session of the user.
    await db_session.execute(
        update(RefreshToken)
        .where(RefreshToken.revoked_at.is_not(None))
        .values(revoked_at=datetime.now(UTC) - timedelta(minutes=5))
    )
    await db_session.commit()
    assert (await _refresh(client, first["refresh_token"])).status_code == 401
    assert (await _refresh(client, third.json()["refresh_token"])).status_code == 401
    alerts = (
        await db_session.execute(
            select(AuditLog).where(AuditLog.action == "auth.refresh_token_reuse_detected")
        )
    ).scalars().all()
    assert len(alerts) == 1


async def test_logout_revokes_refresh_token(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    user = await _seed_user(db_session, "bye")
    tokens = await _login_tokens(client, "bye", user.email)
    resp = await client.post(
        "/api/v1/auth/logout", json={"refresh_token": tokens["refresh_token"]}
    )
    assert resp.status_code == 204
    assert (await _refresh(client, tokens["refresh_token"])).status_code == 401
    # Logging out with garbage is harmless (the client may hold a stale token).
    garbage = await client.post("/api/v1/auth/logout", json={"refresh_token": "x" * 40})
    assert garbage.status_code == 204


async def test_login_with_unknown_email_still_spends_a_password_hash(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed_user(db_session, "timing")
    calls: list[str] = []
    monkeypatch.setattr(
        "app.services.auth_service.burn_password_check", lambda plain: calls.append(plain)
    )
    resp = await client.post(
        "/api/v1/auth/login",
        json={"tenant_slug": "timing", "email": "nobody@timing.in", "password": PASSWORD},
    )
    assert resp.status_code == 401
    assert calls == [PASSWORD]


async def test_purge_removes_only_long_expired_refresh_tokens(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    user = await _seed_user(db_session, "purge")
    await _login_tokens(client, "purge", user.email)
    await _login_tokens(client, "purge", user.email)
    old = (await db_session.execute(select(RefreshToken))).scalars().first()
    assert old is not None
    old.expires_at = datetime.now(UTC) - timedelta(days=3)
    await db_session.commit()

    assert await purge_expired_refresh_tokens(db_session, older_than=timedelta(days=1)) == 1
    remaining = (await db_session.execute(select(RefreshToken))).scalars().all()
    assert len(remaining) == 1


# -------------------------------------------------------------- rate limiting


async def test_redis_rate_limiter_is_shared_across_instances() -> None:
    server = fakeredis.FakeServer()
    a = RedisRateLimiter(fakeredis.FakeAsyncRedis(server=server))
    b = RedisRateLimiter(fakeredis.FakeAsyncRedis(server=server))  # a second API process
    results = [await (a if i % 2 else b).hit("auth:1.2.3.4", max_requests=3, window_seconds=60)
               for i in range(4)]
    assert results == [True, True, True, False]
    assert await a.hit("auth:5.6.7.8", max_requests=3, window_seconds=60) is True


async def test_redis_rate_limiter_fails_open_when_redis_is_down() -> None:
    server = fakeredis.FakeServer()
    server.connected = False
    limiter = RedisRateLimiter(fakeredis.FakeAsyncRedis(server=server))
    assert await limiter.hit("auth:1.2.3.4", max_requests=1, window_seconds=60) is True


def test_memory_rate_limiter_prunes_idle_keys() -> None:
    limiter = SlidingWindowRateLimiter(max_keys=10, prune_every=1_000_000)
    for i in range(50):
        limiter.allow(f"ip-{i}", max_requests=5, window_seconds=60)
    assert limiter.key_count() <= 11


def _request(peer: str, forwarded: str | None = None) -> SimpleNamespace:
    headers = {"x-forwarded-for": forwarded} if forwarded else {}
    return SimpleNamespace(client=SimpleNamespace(host=peer), headers=headers)


def test_client_ip_only_trusts_forwarded_for_from_known_proxies() -> None:
    proxies = ["10.0.0.0/8"]
    # Direct client spoofing the header: ignored.
    assert client_ip(_request("203.0.113.9", "1.1.1.1"), proxies) == "203.0.113.9"  # type: ignore[arg-type]
    # Behind our proxy: right-most untrusted hop (left-most entries are client-controlled).
    assert client_ip(_request("10.0.0.5", "1.1.1.1, 198.51.100.7"), proxies) == "198.51.100.7"  # type: ignore[arg-type]
    assert client_ip(_request("10.0.0.5", "198.51.100.7, 10.0.0.9"), proxies) == "198.51.100.7"  # type: ignore[arg-type]
    # No proxies configured: header never honoured.
    assert client_ip(_request("10.0.0.5", "1.1.1.1"), []) == "10.0.0.5"  # type: ignore[arg-type]


# -------------------------------------------------------- push notifications


async def _staff(
    db: AsyncSession, tenant: Tenant, role: UserRole, name: str, *tokens: str
) -> User:
    user = _user(tenant, role, f"{name}@{tenant.slug}.in", f"+9197{next(_phones):08d}")
    user.fcm_tokens = list(tokens)
    db.add(user)
    await db.commit()
    return user


async def test_new_orders_push_the_right_staff(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    tenant, customer, _ = await _seed_ghee_customer(db_session, "push-orders")
    await _staff(db_session, tenant, UserRole.MANAGER, "mgr", "ExpoTok[mgr]")
    await _staff(db_session, tenant, UserRole.ADMIN, "adm", "ExpoTok[adm]")
    rep = await _staff(db_session, tenant, UserRole.SALES_REP, "rep", "ExpoTok[rep]")
    await _staff(db_session, tenant, UserRole.SALES_REP, "rep2", "ExpoTok[rep2]")
    await _staff(db_session, tenant, UserRole.DELIVERY_RIDER, "rider", "ExpoTok[rider]")
    push = RecordingPushProvider()
    storage = LocalMediaStorage(tmp_path)

    async def _order(msg: str) -> None:
        for suffix, result in (("p", PLACE_GHEE), ("c", CONFIRM)):
            event = _text_event(tenant, f"wamid.{msg}{suffix}", customer.whatsapp_phone)
            db_session.add(event)
            await db_session.commit()
            await process_ready_webhook_event(
                db_session, webhook_event_id=event.id, stt_provider=StubSTT(),
                extraction_provider=StubExtractor(result), storage=storage,
                push_provider=push,
            )

    # Over the credit limit -> approvers only.
    customer.credit_limit = Decimal("100.00")
    await db_session.commit()
    await _order("over")
    assert push.sent[-1]["tokens"] == ["ExpoTok[adm]", "ExpoTok[mgr]"]
    assert push.sent[-1]["data"]["type"] == "credit_approval"  # type: ignore[index]

    # Within limit, no assigned rep -> every sales rep.
    customer.credit_limit = Decimal("100000.00")
    await db_session.commit()
    await _order("free")
    assert push.sent[-1]["tokens"] == ["ExpoTok[rep2]", "ExpoTok[rep]"]
    assert push.sent[-1]["data"]["type"] == "dispatch"  # type: ignore[index]

    # Assigned rep -> just that rep.
    customer.assigned_sales_rep_id = rep.id
    await db_session.commit()
    await _order("mine")
    assert push.sent[-1]["tokens"] == ["ExpoTok[rep]"]
    assert len(push.sent) == 3


async def test_credit_approval_pushes_dispatch_to_assigned_rep(
    client: AsyncClient, db_session: AsyncSession, push_provider: RecordingPushProvider,
    tmp_path: Path,
) -> None:
    tenant, customer, _ = await _seed_ghee_customer(db_session, "push-approve")
    mgr = await _staff(db_session, tenant, UserRole.MANAGER, "mgr")
    rep = await _staff(db_session, tenant, UserRole.SALES_REP, "rep", "ExpoTok[rep]")
    customer.credit_limit = Decimal("100.00")
    customer.assigned_sales_rep_id = rep.id
    await db_session.commit()
    storage = LocalMediaStorage(tmp_path)
    for msg, result in (("p", PLACE_GHEE), ("c", CONFIRM)):
        event = _text_event(tenant, f"wamid.appr{msg}", customer.whatsapp_phone)
        db_session.add(event)
        await db_session.commit()
        await process_ready_webhook_event(
            db_session, webhook_event_id=event.id, stt_provider=StubSTT(),
            extraction_provider=StubExtractor(result), storage=storage,
        )
    task = (
        await db_session.execute(
            select(Task).where(Task.task_type == TaskType.CREDIT_APPROVAL.value)
        )
    ).scalar_one()

    headers = await _login(client, "push-approve", mgr.email)
    resp = await client.post(f"/api/v1/tasks/{task.id}/approve", headers=headers)
    assert resp.status_code == 200
    assert push_provider.sent[-1]["tokens"] == ["ExpoTok[rep]"]
    assert push_provider.sent[-1]["data"]["type"] == "dispatch"  # type: ignore[index]


async def test_unregistered_push_tokens_are_pruned_and_push_errors_never_raise(
    db_session: AsyncSession,
) -> None:
    tenant, _, _ = await _seed_ghee_customer(db_session, "push-prune")
    mgr = await _staff(db_session, tenant, UserRole.MANAGER, "mgr", "ExpoTok[old]", "ExpoTok[new]")
    push = RecordingPushProvider()
    push.dead_tokens = {"ExpoTok[old]"}

    sent = await notify_users(
        db_session, push, tenant_id=tenant.id, roles=["manager"], title="t", body="b"
    )
    assert sent == 1
    await db_session.refresh(mgr)
    assert mgr.fcm_tokens == ["ExpoTok[new]"]

    class Exploding:
        async def send_notification(self, **_: object) -> None:
            raise RuntimeError("expo down")

    assert await notify_users(
        db_session, Exploding(), tenant_id=tenant.id, roles=["manager"], title="t", body="b"  # type: ignore[arg-type]
    ) == 0


async def test_stale_sync_agent_alerts_admins_once_per_outage(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    tenant, agent, token = await _seed_agent(db_session, "stale-push")
    await _staff(db_session, tenant, UserRole.ADMIN, "adm", "ExpoTok[adm]")
    await _staff(db_session, tenant, UserRole.SALES_REP, "rep", "ExpoTok[rep]")
    push = RecordingPushProvider()
    agent.last_heartbeat_at = datetime.now(UTC) - timedelta(hours=1)
    await db_session.commit()

    assert await alert_stale_sync_agents(db_session, push, stale_after=timedelta(minutes=15)) == 1
    assert push.sent[-1]["tokens"] == ["ExpoTok[adm]"]
    # Still down: no repeat alert every 5 minutes.
    assert await alert_stale_sync_agents(db_session, push, stale_after=timedelta(minutes=15)) == 0

    # Back online re-arms the alert for the next outage.
    resp = await client.post(
        "/api/v1/sync/heartbeat", headers={"X-Sync-Agent-Token": token}, json={}
    )
    assert resp.status_code == 200, resp.text
    await db_session.refresh(agent)
    assert agent.stale_alert_sent_at is None
    agent.last_heartbeat_at = datetime.now(UTC) - timedelta(hours=1)
    await db_session.commit()
    assert await alert_stale_sync_agents(db_session, push, stale_after=timedelta(minutes=15)) == 1
    assert len(push.sent) == 2
    assert (await db_session.execute(select(SyncAgent))).scalar_one().stale_alert_sent_at


async def test_device_token_moves_to_latest_user_is_capped_and_can_be_unregistered(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, _, _ = await _seed_ghee_customer(db_session, "devices")
    a = await _staff(db_session, tenant, UserRole.SALES_REP, "a")
    b = await _staff(db_session, tenant, UserRole.SALES_REP, "b")
    ha = await _login(client, "devices", a.email)
    hb = await _login(client, "devices", b.email)

    async def _register(headers: dict[str, str], token: str) -> None:
        resp = await client.post(
            "/api/v1/mobile/device-tokens", headers=headers, json={"fcm_token": token}
        )
        assert resp.status_code == 204, resp.text

    await _register(ha, "ExpoTok[shared-phone]")
    await _register(hb, "ExpoTok[shared-phone]")  # b signs in on a's old phone
    await db_session.refresh(a)
    await db_session.refresh(b)
    assert a.fcm_tokens == []
    assert b.fcm_tokens == ["ExpoTok[shared-phone]"]

    monkeypatch.setattr("app.api.v1.mobile.get_settings", lambda: SimpleNamespace(
        max_device_tokens_per_user=2
    ))
    for i in range(3):
        await _register(hb, f"ExpoTok[{i}]")
    await db_session.refresh(b)
    assert b.fcm_tokens == ["ExpoTok[1]", "ExpoTok[2]"]

    resp = await client.post(
        "/api/v1/mobile/device-tokens/unregister", headers=hb,
        json={"fcm_token": "ExpoTok[2]"},
    )
    assert resp.status_code == 204
    await db_session.refresh(b)
    assert b.fcm_tokens == ["ExpoTok[1]"]


# --------------------------------------------------------- webhook number check


async def test_webhook_ignores_messages_for_another_business_number(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    await _seed_wa_tenant(db_session, configured=True)

    def _payload(phone_number_id: str | None, msg_id: str) -> bytes:
        value: dict[str, object] = {"messages": [
            {"from": "919811112222", "id": msg_id, "type": "text", "text": {"body": "hi"}}
        ]}
        if phone_number_id is not None:
            value["metadata"] = {"phone_number_id": phone_number_id}
        return json.dumps({"object": "whatsapp_business_account", "entry": [
            {"id": "WABA", "changes": [{"field": "messages", "value": value}]}
        ]}).encode()

    for number, msg_id in (("555000111", "wamid.OTHER"), (None, "wamid.NOMETA")):
        body = _payload(number, msg_id)
        resp = await client.post(
            "/api/v1/webhooks/whatsapp/gupta-hw", content=body,
            headers={"X-Hub-Signature-256": _sign(body), "Content-Type": "application/json"},
        )
        assert resp.status_code == 200
        assert resp.json()["accepted"] == 0
    assert (await db_session.execute(select(WebhookEvent))).scalars().all() == []


# ------------------------------------------------------------------ pagination


async def test_list_endpoints_paginate_with_stable_order(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    tenant, customer, _ = await _seed_ghee_customer(db_session, "pages")
    mgr = await _staff(db_session, tenant, UserRole.MANAGER, "mgr")
    same_time = datetime.now(UTC)
    # Same created_at, ids descending vs insertion order: only the id tiebreaker gives a
    # defined order (without it Postgres returns whatever the plan yields).
    for i in range(5):
        db_session.add(Order(
            id=uuid.UUID(int=100 - i), tenant_id=tenant.id, customer_id=customer.id,
            order_reference=f"ORD-{i}", status="confirmed", total_amount=Decimal("1"),
            created_at=same_time,
        ))
    await db_session.commit()
    headers = await _login(client, "pages", mgr.email)

    seen: list[str] = []
    for offset in (0, 2, 4):
        resp = await client.get(
            f"/api/v1/orders?limit=2&offset={offset}", headers=headers
        )
        assert resp.status_code == 200
        seen += [o["order_reference"] for o in resp.json()]
    assert seen == [f"ORD-{i}" for i in reversed(range(5))]  # by id: no repeats or gaps

    too_big = await client.get("/api/v1/orders?limit=501", headers=headers)
    assert too_big.status_code == 422


# ---------------------------------------------------------------- media limits


def _media_client(declared_size: int | None, body: bytes) -> httpx.AsyncClient:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "graph.test":
            meta: dict[str, object] = {"url": "https://cdn.test/blob", "mime_type": "image/jpeg"}
            if declared_size is not None:
                meta["file_size"] = declared_size
            return httpx.Response(200, json=meta)
        return httpx.Response(200, content=body)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_media_download_is_capped() -> None:
    async def _download(declared: int | None, body: bytes) -> bytes:
        async with _media_client(declared, body) as http:
            client = MetaWhatsAppClient(base_url="https://graph.test", http_client=http)
            data, _ = await client.download_media(
                access_token="t", media_id="m1", max_bytes=1_000
            )
            return data

    assert await _download(500, b"x" * 500) == b"x" * 500
    with pytest.raises(WhatsAppAPIError):
        await _download(5_000, b"x" * 10)  # declared too big: never downloaded
    with pytest.raises(WhatsAppAPIError):
        await _download(None, b"x" * 5_000)  # undeclared but the stream runs over


def test_local_storage_blocks_sibling_directory_escape(tmp_path: Path) -> None:
    storage = LocalMediaStorage(tmp_path / "media")
    (tmp_path / "media-evil").mkdir()
    with pytest.raises(ValueError):
        storage._safe_path("../media-evil/x.jpg")
    assert storage._safe_path("tenant/a.jpg").is_relative_to(tmp_path / "media")


# ------------------------------------------------------------- job pool reuse


async def test_job_enqueuer_reuses_one_redis_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[object] = []

    class FakePool:
        closed = False

        async def enqueue_job(self, name: str, *args: object, **kwargs: object) -> object:
            return SimpleNamespace(job_id=f"job-{name}")

        async def aclose(self) -> None:
            self.closed = True

    async def fake_create_pool(_settings: object) -> FakePool:
        pool = FakePool()
        created.append(pool)
        return pool

    monkeypatch.setattr(queue_module, "create_pool", fake_create_pool)
    monkeypatch.setattr(queue_module, "_pool", None)
    enqueuer = queue_module.ArqJobEnqueuer()
    for _ in range(3):
        assert await enqueuer.enqueue("x") == "job-x"
    assert len(created) == 1
    await queue_module.close_job_pool()
    assert created[0].closed is True  # type: ignore[attr-defined]


# ------------------------------------------------------------ zero-price items


async def test_item_without_a_tally_price_is_never_quoted_or_ordered_at_zero(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    tenant, customer, item = await _seed_ghee_customer(db_session, "zero-price")
    item.base_price = Decimal("0.00")
    await db_session.commit()

    event = _text_event(tenant, "wamid.ZERO", customer.whatsapp_phone)
    db_session.add(event)
    await db_session.commit()
    outcome = await process_ready_webhook_event(
        db_session, webhook_event_id=event.id, stt_provider=StubSTT(),
        extraction_provider=StubExtractor(PLACE_GHEE), storage=LocalMediaStorage(tmp_path),
    )
    assert "price not available" in outcome.reply_text
    assert outcome.escalated is True
    assert outcome.conversation_state != "awaiting_confirmation"
    assert (await db_session.execute(select(Order))).scalars().all() == []
