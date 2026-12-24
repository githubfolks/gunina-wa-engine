"""Hinglish replies: detection, the customer's and staff's choice, and every reply path
(summaries, buttons, menu, failures, staff order updates) in the customer's language."""

import itertools
import string
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.whatsapp_client import MetaWhatsAppClient
from app.models.catalog import Customer
from app.models.order import Order, WebhookEvent
from app.models.tenant import Tenant
from app.schemas.ai import AIExtractionResult
from app.services import bot_text
from app.services.ai_orchestrator import (
    LANGUAGE_BUTTONS,
    MENU_LANGUAGE,
    fail_event,
    menu_rows,
    process_ready_webhook_event,
)
from app.services.bot_text import t
from app.services.media_storage import LocalMediaStorage
from app.services.whatsapp_service import MEDIA_FAILURE_REPLY
from tests.conftest import FakeMetaAPI
from tests.test_critical_regressions import CONFIRM, PLACE_GHEE, StubExtractor, StubSTT, _login
from tests.test_interactive_replies import _tap
from tests.test_workflow_regressions import _say, _seed

_ids = itertools.count(1)


def _hi(result: AIExtractionResult) -> AIExtractionResult:
    return result.model_copy(update={"language": "hi"})


async def _customer(db: AsyncSession, customer_id: object) -> Customer:
    return (await db.execute(
        select(Customer).where(Customer.id == customer_id)
        .execution_options(populate_existing=True)
    )).scalar_one()


# ------------------------------------------------------------ the text table


@pytest.mark.parametrize("lang", bot_text.LANGUAGES)
def test_texts_fit_whatsapp_limits(lang: str) -> None:
    for key in ("btn_confirm", "btn_edit", "btn_cancel", "menu_button"):
        assert len(t(key, lang)) <= 20, key
    for _, title in LANGUAGE_BUTTONS:
        assert len(title) <= 20
    for _, title, desc in menu_rows(lang):
        assert len(title) <= 24 and len(desc) <= 72, title


def test_every_text_has_both_languages_with_the_same_placeholders() -> None:
    def fields(s: str) -> set[str]:
        return {f for _, f, _, _ in string.Formatter().parse(s) if f}

    for key, texts in bot_text.TEXT.items():
        assert set(texts) == set(bot_text.LANGUAGES), key
        assert fields(texts["en"]) == fields(texts["hi"]), key


def test_hindi_text_is_hinglish_not_devanagari() -> None:
    assert not any(bot_text.has_devanagari(v["hi"]) for v in bot_text.TEXT.values())


# ------------------------------------------------------------ detection


async def test_hinglish_customer_gets_hinglish_summary_buttons_and_confirmation(
    db_session: AsyncSession, meta_api: FakeMetaAPI, wa_client: MetaWhatsAppClient,
    tmp_path: Path,
) -> None:
    s = await _seed(db_session, "hi-detect")
    tenant, phone = s["tenant"], s["customer"].whatsapp_phone

    summary = await _say(db_session, tenant, phone, _hi(PLACE_GHEE), tmp_path, wa=wa_client,
                         text="2 ghee bhej do")
    assert summary.reply_text.startswith(t("summary_header", "hi"))
    assert t("summary_cta", "hi") in summary.reply_text
    buttons = meta_api.interactive[-1]["action"]["buttons"]
    assert [b["reply"]["title"] for b in buttons] == ["Confirm", "Badlein", "Cancel"]
    cust = await _customer(db_session, s["customer"].id)
    assert (cust.reply_language, cust.reply_language_source) == ("hi", "auto")

    # "ok" says nothing about language: the reply stays Hinglish.
    placed = await _say(db_session, tenant, phone, CONFIRM.model_copy(
        update={"language": "unknown"}), tmp_path, wa=wa_client, text="ok")
    assert "confirm ho gaya hai" in placed.reply_text

    # A clearly English message switches back while the language is only detected.
    english = AIExtractionResult(intent="order_status", confidence=0.9, language="en")
    out = await _say(db_session, tenant, phone, english, tmp_path)
    assert out.reply_text.startswith(t("recent_orders_header", "en"))


async def test_devanagari_message_switches_to_hinglish_without_the_ai(
    db_session: AsyncSession, meta_api: FakeMetaAPI, wa_client: MetaWhatsAppClient,
    tmp_path: Path,
) -> None:
    s = await _seed(db_session, "hi-devanagari")
    tenant = s["tenant"]
    event = WebhookEvent(
        tenant_id=tenant.id, meta_message_id="wamid.DEV", message_type="text",
        sender_phone=s["customer"].whatsapp_phone, text_body="\u0928\u092e\u0938\u094d\u0924\u0947",
        payload_hash="h", signature_valid=True, processing_status="ready_for_ai",
    )
    db_session.add(event)
    await db_session.commit()
    out = await process_ready_webhook_event(
        db_session, webhook_event_id=event.id, stt_provider=StubSTT(),
        extraction_provider=StubExtractor(AIExtractionResult(intent="unclear", confidence=0.9)),
        storage=LocalMediaStorage(tmp_path), wa_client=wa_client,
    )
    assert out.reply_text == t("send_list_prompt", "hi")
    menu = meta_api.interactive[-1]
    assert menu["type"] == "list"
    assert [r["title"] for r in menu["action"]["sections"][0]["rows"]] == [
        title for _, title, _ in menu_rows("hi")
    ]


# ------------------------------------------------------------ choosing


async def test_customer_choice_beats_detection(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    s = await _seed(db_session, "hi-choice")
    tenant, phone = s["tenant"], s["customer"].whatsapp_phone

    out = await _say(db_session, tenant, phone, _hi(PLACE_GHEE), tmp_path, text="English")
    assert out.reply_text == t("language_set", "en")
    cust = await _customer(db_session, s["customer"].id)
    assert (cust.reply_language, cust.reply_language_source) == ("en", "customer")

    summary = await _say(db_session, tenant, phone, _hi(PLACE_GHEE), tmp_path,
                         text="2 ghee bhej do")
    assert summary.reply_text.startswith(t("summary_header", "en"))


async def test_language_menu_row_and_buttons(db_session: AsyncSession, tmp_path: Path) -> None:
    s = await _seed(db_session, "hi-menu")
    tenant, phone = s["tenant"], s["customer"].whatsapp_phone

    ask = await _tap(db_session, tenant, phone, MENU_LANGUAGE, tmp_path)
    assert ask.reply_text == t("language_prompt", "en")
    assert ask.buttons == LANGUAGE_BUTTONS

    chosen = await _tap(db_session, tenant, phone, "lang:hi", tmp_path, title="Hinglish")
    assert chosen.reply_text == t("language_set", "hi")
    cust = await _customer(db_session, s["customer"].id)
    assert (cust.reply_language, cust.reply_language_source) == ("hi", "customer")

    greet = await _say(db_session, tenant, phone, PLACE_GHEE, tmp_path, text="hello")
    assert greet.reply_text == t("welcome", "hi")


async def test_staff_set_the_language_and_can_hand_it_back_to_detection(
    client: AsyncClient, db_session: AsyncSession, tmp_path: Path
) -> None:
    s = await _seed(db_session, "hi-staff")
    url = f"/api/v1/customers/{s['customer'].id}/reply-language"
    rep = await _login(client, "hi-staff", s["rep"].email)
    assert (await client.put(url, headers=rep, json={"reply_language": "hi"})).status_code == 403

    mgr = await _login(client, "hi-staff", s["manager"].email)
    resp = await client.put(url, headers=mgr, json={"reply_language": "hi"})
    assert resp.status_code == 200
    assert resp.json()["reply_language"] == "hi"
    assert resp.json()["reply_language_source"] == "staff"
    bad = await client.put(url, headers=mgr, json={"reply_language": "ta"})
    assert bad.status_code == 422

    # Detection can't override staff...
    out = await _say(db_session, s["tenant"], s["customer"].whatsapp_phone,
                     PLACE_GHEE.model_copy(update={"language": "en"}), tmp_path)
    assert out.reply_text.startswith(t("summary_header", "hi"))

    # ...until staff hand it back.
    resp = await client.put(url, headers=mgr, json={"reply_language": None})
    assert resp.json()["reply_language_source"] == "auto"
    out = await _say(db_session, s["tenant"], s["customer"].whatsapp_phone,
                     PLACE_GHEE.model_copy(update={"language": "en"}), tmp_path)
    assert out.reply_text.startswith(t("summary_header", "en"))


# ------------------------------------------------------------ other reply paths


async def test_staff_cancellation_and_failures_reach_the_customer_in_hinglish(
    client: AsyncClient, db_session: AsyncSession, meta_api: FakeMetaAPI,
    wa_client: MetaWhatsAppClient, tmp_path: Path,
) -> None:
    s = await _seed(db_session, "hi-updates")
    tenant, phone = s["tenant"], s["customer"].whatsapp_phone
    await _say(db_session, tenant, phone, _hi(PLACE_GHEE), tmp_path)
    placed = await _say(db_session, tenant, phone, CONFIRM, tmp_path)
    order = (await db_session.execute(
        select(Order).where(Order.order_reference == placed.order_reference)
    )).scalar_one()

    headers = await _login(client, "hi-updates", s["manager"].email)
    resp = await client.post(f"/api/v1/orders/{order.id}/cancel", headers=headers,
                             json={"reason": "Duplicate"})
    assert resp.status_code == 200
    assert meta_api.texts[-1] == t("update_cancelled", "hi", ref=order.order_reference)

    event = WebhookEvent(
        tenant_id=tenant.id, meta_message_id=f"wamid.F{next(_ids)}", sender_phone=phone,
        message_type="image", media_id="m1", payload_hash="h", signature_valid=True,
        processing_status="queued",
    )
    db_session.add(event)
    await db_session.commit()
    await fail_event(db_session, webhook_event_id=event.id, status="media_failed",
                     error="too big", reply_text=MEDIA_FAILURE_REPLY, wa_client=wa_client)
    assert meta_api.texts[-1] == t("media_failure", "hi")


async def test_unregistered_number_is_answered_in_both_languages(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    s = await _seed(db_session, "hi-unknown")
    tenant: Tenant = s["tenant"]
    out = await _say(db_session, tenant, "919899999999", PLACE_GHEE, tmp_path)
    assert t("unregistered", "en") in out.reply_text
    assert t("unregistered", "hi") in out.reply_text
