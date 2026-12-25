"""A tenant's own wording for bot replies: set from the console, checked (placeholders and
WhatsApp limits), used for that tenant only, and reset back to the default."""

import itertools
from collections.abc import Iterator
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.order import WebhookEvent
from app.services.ai_orchestrator import WELCOME_REPLY, process_ready_webhook_event
from app.services.bot_text import TEXT, check_custom_text, t, use_tenant_texts
from app.services.media_storage import LocalMediaStorage
from tests.conftest import FakeMetaAPI
from tests.test_critical_regressions import StubSTT, _login
from tests.test_interactive_replies import ExplodingExtractor
from tests.test_workflow_regressions import _seed

_ids = itertools.count(1)


@pytest.fixture(autouse=True)
def _defaults() -> Iterator[None]:
    use_tenant_texts(None)  # sync tests share one context: start and end on the defaults
    yield
    use_tenant_texts(None)


@pytest.mark.parametrize(("key", "text", "problem"), [
    ("welcome", "Ram Ram! Order karne ke liye menu kholiye.", None),
    ("welcome", "   ", "Text is empty"),
    ("welcome", "Hello {name}", "Curly braces aren't allowed in this text"),
    ("bill_line", "{number} dated {date}: Rs {amount}", None),
    ("bill_line", "{number}: Rs {amount}", "Placeholders must be exactly: {amount}, {date}, "
                                           "{number}"),
    ("bill_line", "{number {date} {amount}", "Unmatched { or }: write {{ and }} for literal "
                                             "braces"),
    ("btn_confirm", "Haan, order pakka karo", "At most 20 characters for this text"),
    ("menu_order_desc", "x" * 73, "At most 72 characters for this text"),
])
def test_custom_text_checks(key: str, text: str, problem: str | None) -> None:
    assert check_custom_text(key, text) == problem


def test_custom_text_is_used_and_a_broken_one_falls_back() -> None:
    use_tenant_texts({"welcome": {"hi": "Ram Ram ji!"}, "bill_line": {"en": "{nope}"}})
    assert t("welcome", "hi") == "Ram Ram ji!"
    assert t("welcome", "en") == TEXT["welcome"]["en"]  # only Hinglish was changed
    # Saved before a placeholder changed: the default is sent rather than a broken text.
    assert t("bill_line", "en", number="S/1", date="1 Dec", amount="10") == \
        TEXT["bill_line"]["en"].format(number="S/1", date="1 Dec", amount="10")


async def _greet(db: AsyncSession, tenant_id: object, phone: str, tmp: Path, wa: object) -> str:
    event = WebhookEvent(
        tenant_id=tenant_id, meta_message_id=f"wamid.G{next(_ids)}",
        message_type="text", sender_phone=phone, text_body="hi", payload_hash="h",
        signature_valid=True, processing_status="ready_for_ai",
    )
    db.add(event)
    await db.commit()
    out = await process_ready_webhook_event(
        db, webhook_event_id=event.id, stt_provider=StubSTT(),
        extraction_provider=ExplodingExtractor(), storage=LocalMediaStorage(tmp),
        wa_client=wa,  # type: ignore[arg-type]
    )
    return out.reply_text


async def test_console_edits_a_reply_for_its_own_tenant_only(
    client: AsyncClient, db_session: AsyncSession, meta_api: FakeMetaAPI, wa_client: object,
    tmp_path: Path,
) -> None:
    mine = await _seed(db_session, "replies-a")
    other = await _seed(db_session, "replies-b")
    admin = await _login(client, "replies-a", mine["admin"].email)

    listed = (await client.get("/api/v1/admin/bot-replies", headers=admin)).json()
    welcome = next(r for r in listed if r["key"] == "welcome")
    assert welcome["custom"] == {} and welcome["default"]["en"] == WELCOME_REPLY
    bill_line = next(r for r in listed if r["key"] == "bill_line")
    assert bill_line["placeholders"] == ["amount", "date", "number"]

    bad = await client.put("/api/v1/admin/bot-replies/btn_confirm", headers=admin,
                           json={"en": "Yes please confirm it now"})
    assert bad.status_code == 422 and bad.json()["detail"].startswith("English: At most 20")
    assert (await client.put("/api/v1/admin/bot-replies/nope", headers=admin,
                             json={"en": "x"})).status_code == 404

    saved = await client.put("/api/v1/admin/bot-replies/welcome", headers=admin, json={
        "en": "Welcome to Sharma Traders! Pick an option below.",
        "hi": TEXT["welcome"]["hi"],  # same as the default: not stored
    })
    assert saved.status_code == 200
    assert saved.json()["custom"] == {"en": "Welcome to Sharma Traders! Pick an option below."}

    reply = await _greet(db_session, mine["tenant"].id, mine["customer"].whatsapp_phone,
                         tmp_path, wa_client)
    assert reply == "Welcome to Sharma Traders! Pick an option below."
    reply = await _greet(db_session, other["tenant"].id, other["customer"].whatsapp_phone,
                         tmp_path / "b", wa_client)
    assert reply == WELCOME_REPLY  # another tenant keeps the default

    reset = await client.put("/api/v1/admin/bot-replies/welcome", headers=admin, json={})
    assert reset.json()["custom"] == {}
    reply = await _greet(db_session, mine["tenant"].id, mine["customer"].whatsapp_phone,
                         tmp_path / "c", wa_client)
    assert reply == WELCOME_REPLY
