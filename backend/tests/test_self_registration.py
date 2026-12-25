"""Customer self-registration: a WhatsApp number not in Tally sends its shop's details, staff
create the ledger in Tally (or decline), and the next customer sync links it and tells the
shop it can order."""

import itertools
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import generate_device_token
from app.integrations.whatsapp_client import MetaWhatsAppClient
from app.models.catalog import RegistrationRequest
from app.models.order import Task, WebhookEvent
from app.models.tenant import SyncAgent, Tenant
from app.services.ai_orchestrator import WELCOME_REPLY, process_ready_webhook_event
from app.services.bot_text import t
from app.services.media_storage import LocalMediaStorage
from app.services.registration_service import parse_details
from tests.conftest import FakeMetaAPI, RecordingPushProvider
from tests.test_critical_regressions import StubSTT, _login
from tests.test_interactive_replies import ExplodingExtractor
from tests.test_workflow_regressions import _seed

SHOP = "919899900001"
_ids = itertools.count(1)


@pytest.mark.parametrize(("text", "parsed"), [
    ("Sharma Kirana, Jaipur, 08abcde1234f1z5", ("Sharma Kirana", "Jaipur", "08ABCDE1234F1Z5")),
    ("Gupta Stores\nKota\nGSTIN: 08ABCDE1234F1Z5", ("Gupta Stores", "Kota", "08ABCDE1234F1Z5")),
    ("Balaji Provisions", ("Balaji Provisions", None, None)),
    ("hi", None), ("ok", None), ("", None), ("  ,  ", None),
])
def test_parse_details(text: str, parsed: tuple[str, str | None, str | None] | None) -> None:
    assert parse_details(text) == parsed


async def _msg(
    db: AsyncSession, tenant: Tenant, text: str, tmp: Path, *, wa: MetaWhatsAppClient,
    push: RecordingPushProvider | None = None, phone: str = SHOP,
) -> str:
    event = WebhookEvent(
        tenant_id=tenant.id, meta_message_id=f"wamid.R{next(_ids)}", sender_phone=phone,
        message_type="text", text_body=text, payload_hash="h", signature_valid=True,
        processing_status="ready_for_ai",
    )
    db.add(event)
    await db.commit()
    out = await process_ready_webhook_event(
        db, webhook_event_id=event.id, stt_provider=StubSTT(),
        extraction_provider=ExplodingExtractor(), storage=LocalMediaStorage(tmp),
        wa_client=wa, push_provider=push,
    )
    return out.reply_text


def _both(key: str, **params: str) -> str:
    return f"{t(key, 'en', **params)}\n\n{t(key, 'hi', **params)}"


async def _request(db: AsyncSession) -> RegistrationRequest:
    return (await db.execute(
        select(RegistrationRequest).execution_options(populate_existing=True)
    )).scalar_one()


async def _task(db: AsyncSession) -> Task:
    return (await db.execute(
        select(Task).where(Task.task_type == "registration")
        .execution_options(populate_existing=True)
    )).scalar_one()


async def test_unknown_shop_registers_and_can_order_after_the_ledger_syncs(
    client: AsyncClient, db_session: AsyncSession, meta_api: FakeMetaAPI,
    wa_client: MetaWhatsAppClient, tmp_path: Path,
) -> None:
    s = await _seed(db_session, "selfreg")
    tenant = s["tenant"]
    s["manager"].fcm_tokens = ["ExpoTok[mgr]"]
    raw_token, token_hash = generate_device_token()
    db_session.add(SyncAgent(tenant_id=tenant.id, device_name="pc", token_hash=token_hash))
    await db_session.commit()
    push = RecordingPushProvider()

    assert await _msg(db_session, tenant, "hi", tmp_path, wa=wa_client) == _both("reg_ask")
    assert await _msg(db_session, tenant, "ok", tmp_path, wa=wa_client) == \
        _both("reg_need_details")
    reply = await _msg(db_session, tenant, "Lakshmi Stores, Ajmer, 08abcde1234f1z5", tmp_path,
                       wa=wa_client, push=push)
    assert reply == _both("reg_received", shop="Lakshmi Stores")
    request = await _request(db_session)
    assert (request.status, request.shop_name, request.city, request.gstin) == (
        "pending", "Lakshmi Stores", "Ajmer", "08ABCDE1234F1Z5")
    assert push.sent[-1]["tokens"] == ["ExpoTok[mgr]"]
    assert push.sent[-1]["data"]["type"] == "registration"  # type: ignore[index]
    assert await _msg(db_session, tenant, "kab hoga?", tmp_path, wa=wa_client) == \
        _both("reg_pending")
    assert len((await db_session.execute(select(Task))).scalars().all()) == 1  # no repeats

    # Staff see it in their task list and the registrations list.
    headers = await _login(client, "selfreg", s["manager"].email)
    [task] = (await client.get("/api/v1/tasks", headers=headers,
                               params={"status": "open"})).json()
    assert task["task_type"] == "registration"
    assert (task["customer_name"], task["customer_phone"]) == ("Lakshmi Stores, Ajmer", SHOP)
    assert "Create their ledger in Tally" in task["notes"]
    [listed] = (await client.get("/api/v1/registrations", headers=headers,
                                 params={"status": "pending"})).json()
    assert listed["shop_name"] == "Lakshmi Stores"

    # Staff create the ledger in Tally; the next customer sync links it and tells the shop.
    sent_before = len(meta_api.sent)
    resp = await client.post(
        "/api/v1/sync/inbound/customers", headers={"X-Sync-Agent-Token": raw_token},
        json={"customers": [{"whatsapp_phone": "+91 98999 00001", "name": "Lakshmi Stores",
                             "tally_ledger_guid": "g-lakshmi"}]},
    )
    assert resp.status_code == 200
    request = await _request(db_session)
    assert request.status == "registered" and request.customer_id is not None
    assert (await _task(db_session)).status == "completed"
    [done] = meta_api.sent[sent_before:]
    assert done["to"] == SHOP
    assert done["text"]["body"] == _both("reg_done", name="Lakshmi Stores")

    # Now a customer: the bot's normal menu, and a later sync doesn't message again.
    assert await _msg(db_session, tenant, "hi", tmp_path, wa=wa_client) == WELCOME_REPLY
    sent_before = len(meta_api.sent)
    await client.post(
        "/api/v1/sync/inbound/customers", headers={"X-Sync-Agent-Token": raw_token},
        json={"customers": [{"whatsapp_phone": SHOP, "name": "Lakshmi Stores",
                             "tally_ledger_guid": "g-lakshmi"}]},
    )
    assert meta_api.sent[sent_before:] == []


async def test_staff_decline_and_the_shop_is_told(
    client: AsyncClient, db_session: AsyncSession, meta_api: FakeMetaAPI,
    wa_client: MetaWhatsAppClient, tmp_path: Path,
) -> None:
    s = await _seed(db_session, "selfreg-no")
    tenant = s["tenant"]
    # Written in Devanagari: replies in Hinglish only.
    assert await _msg(db_session, tenant, "\u0928\u092e\u0938\u094d\u0924\u0947", tmp_path,
                      wa=wa_client) == t("reg_ask", "hi")
    await _msg(db_session, tenant, "Test Shop, Somewhere", tmp_path, wa=wa_client)
    request = await _request(db_session)

    rep = await _login(client, "selfreg-no", s["rep"].email)
    forbidden = await client.post(f"/api/v1/registrations/{request.id}/decline", headers=rep,
                                  json={})
    assert forbidden.status_code == 403

    headers = await _login(client, "selfreg-no", s["manager"].email)
    sent_before = len(meta_api.sent)
    resp = await client.post(f"/api/v1/registrations/{request.id}/decline", headers=headers,
                             json={"reason": "Outside our delivery area"})
    assert resp.status_code == 200 and resp.json()["status"] == "declined"
    [told] = meta_api.sent[sent_before:]
    assert told["text"]["body"] == t("reg_declined", "hi")
    task = await _task(db_session)
    assert task.status == "rejected" and "Outside our delivery area" in (task.notes or "")

    again = await client.post(f"/api/v1/registrations/{request.id}/decline", headers=headers,
                              json={})
    assert again.status_code == 409
    assert await _msg(db_session, tenant, "please?", tmp_path, wa=wa_client) == \
        t("reg_declined", "hi")
