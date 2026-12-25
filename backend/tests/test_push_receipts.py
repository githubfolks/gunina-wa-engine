"""Expo push receipts: device tokens reported DeviceNotRegistered after sending are removed."""

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.tenant import PushTicket, UserRole
from app.services.notification_service import check_push_receipts, notify_users
from app.services.push_service import ExpoPushAdapter
from tests.test_minor_regressions import _seed_ghee_customer, _staff


class FakeExpo:
    """Expo's send and getReceipts endpoints: every message gets a ticket; receipts are
    returned for the ticket ids in ``receipts``."""

    def __init__(self) -> None:
        self.receipts: dict[str, dict[str, Any]] = {}
        self.receipt_requests: list[list[str]] = []
        self.down = False

    def handler(self, req: httpx.Request) -> httpx.Response:
        if self.down:
            return httpx.Response(503)
        body = json.loads(req.content)
        if req.url.path.endswith("/getReceipts"):
            self.receipt_requests.append(body["ids"])
            return httpx.Response(200, json={
                "data": {i: self.receipts[i] for i in body["ids"] if i in self.receipts}
            })
        return httpx.Response(200, json={"data": [
            {"status": "ok", "id": f"ticket-{m['to']}"} for m in body
        ]})


def _adapter(expo: FakeExpo) -> ExpoPushAdapter:
    return ExpoPushAdapter(
        push_url="https://expo.test/send", receipts_url="https://expo.test/getReceipts",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(expo.handler)),
    )


async def _tickets(db: AsyncSession) -> dict[str, str]:
    rows = (await db.execute(select(PushTicket))).scalars().all()
    return {r.ticket_id: r.token for r in rows}


async def test_receipts_remove_dead_tokens_and_clear_tickets(db_session: AsyncSession) -> None:
    tenant, _, _ = await _seed_ghee_customer(db_session, "receipts")
    mgr = await _staff(db_session, tenant, UserRole.MANAGER, "mgr", "Tok[old]", "Tok[live]")
    admin = await _staff(db_session, tenant, UserRole.ADMIN, "adm", "Tok[admin]")
    expo = FakeExpo()
    push = _adapter(expo)

    sent = await notify_users(
        db_session, push, tenant_id=tenant.id, roles=["manager", "admin"], title="t", body="b"
    )
    assert sent == 3
    assert await _tickets(db_session) == {
        "ticket-Tok[admin]": "Tok[admin]", "ticket-Tok[live]": "Tok[live]",
        "ticket-Tok[old]": "Tok[old]",
    }

    # Too early: receipts aren't asked for before 15 minutes.
    assert await check_push_receipts(db_session, push) == 0
    assert expo.receipt_requests == []

    expo.receipts = {
        "ticket-Tok[old]": {"status": "error", "details": {"error": "DeviceNotRegistered"}},
        "ticket-Tok[live]": {"status": "ok"},
        "ticket-Tok[admin]": {"status": "error", "details": {"error": "MessageRateExceeded"}},
    }
    later = datetime.now(UTC) + timedelta(minutes=16)
    expo.down = True  # Expo unreachable: nothing decided, tickets kept
    assert await check_push_receipts(db_session, push, now=later) == 0
    assert len(await _tickets(db_session)) == 3

    expo.down = False
    assert await check_push_receipts(db_session, push, now=later) == 1
    await db_session.refresh(mgr)
    await db_session.refresh(admin)
    assert mgr.fcm_tokens == ["Tok[live]"]
    assert admin.fcm_tokens == ["Tok[admin]"]  # other errors never remove a token
    assert await _tickets(db_session) == {}


async def test_tickets_without_a_receipt_wait_then_expire(db_session: AsyncSession) -> None:
    tenant, _, _ = await _seed_ghee_customer(db_session, "receipts-wait")
    await _staff(db_session, tenant, UserRole.MANAGER, "mgr", "Tok[a]")
    expo = FakeExpo()
    push = _adapter(expo)
    await notify_users(db_session, push, tenant_id=tenant.id, roles=["manager"],
                       title="t", body="b")

    now = datetime.now(UTC)
    assert await check_push_receipts(db_session, push, now=now + timedelta(minutes=20)) == 0
    assert list(await _tickets(db_session)) == ["ticket-Tok[a]"]  # receipt not ready yet

    # Expo keeps receipts for a day: older tickets are dropped without asking.
    assert await check_push_receipts(db_session, push, now=now + timedelta(hours=25)) == 0
    assert await _tickets(db_session) == {}
    assert len(expo.receipt_requests) == 1


async def test_no_receipt_provider_does_nothing(db_session: AsyncSession) -> None:
    assert await check_push_receipts(db_session, None) == 0
