"""Customer interface: Confirm / Edit / Cancel buttons on order summaries, the welcome menu
(list message), repeat-last-order, and the fallbacks when an interactive message can't go out."""

import itertools
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.whatsapp_client import MetaWhatsAppClient
from app.models.catalog import CatalogItem
from app.models.order import Conversation, ConversationState, Order, TaskType, WebhookEvent
from app.models.tenant import Tenant
from app.schemas.ai import AIExtractionResult, CustomerIntent, ExtractedLineItem
from app.services.ai_orchestrator import (
    DRAFT_CANCELLED_REPLY,
    INTERACTIVE_BODY_LIMIT,
    MENU_REORDER,
    MENU_ROWS,
    MENU_STAFF,
    MENU_STATUS,
    NO_PREVIOUS_ORDER_REPLY,
    NO_RECENT_ORDERS_REPLY,
    OLD_SUMMARY_REPLY,
    SHORT_BUTTON_PROMPT,
    STAFF_REPLY,
    STALE_BUTTON_REPLY,
    WELCOME_REPLY,
    OrchestrationOutcome,
    process_ready_webhook_event,
)
from app.services.media_storage import LocalMediaStorage
from app.services.whatsapp_service import extract_inbound_messages
from tests.conftest import FakeMetaAPI
from tests.test_critical_regressions import CONFIRM, PLACE_GHEE, StubSTT
from tests.test_workflow_regressions import _say, _seed, _tasks

_ids = itertools.count(1)


class ExplodingExtractor:
    """Fails the test if the AI is asked: taps and greetings must be handled without it."""

    async def extract_from_text(self, *a: Any, **kw: Any) -> AIExtractionResult:
        raise AssertionError("AI must not be called")

    async def extract_from_image(self, *a: Any, **kw: Any) -> AIExtractionResult:
        raise AssertionError("AI must not be called")


async def _tap(
    db: AsyncSession, tenant: Tenant, phone: str, reply_id: str, tmp: Path,
    *, wa: MetaWhatsAppClient | None = None, title: str = "tap",
) -> OrchestrationOutcome:
    event = WebhookEvent(
        tenant_id=tenant.id, meta_message_id=f"wamid.I{next(_ids)}", sender_phone=phone,
        message_type="interactive", text_body=title, interactive_reply_id=reply_id,
        payload_hash="h", signature_valid=True, processing_status="ready_for_ai",
    )
    db.add(event)
    await db.commit()
    return await process_ready_webhook_event(
        db, webhook_event_id=event.id, stt_provider=StubSTT(),
        extraction_provider=ExplodingExtractor(), storage=LocalMediaStorage(tmp), wa_client=wa,
    )


async def _orders(db: AsyncSession) -> list[Order]:
    return list((await db.execute(select(Order).order_by(Order.created_at))).scalars())


def _button_ids(outcome: OrchestrationOutcome) -> list[str]:
    return [bid for bid, _ in outcome.buttons]


# ------------------------------------------------------------ inbound parsing


def test_taps_on_buttons_list_rows_and_template_buttons_are_parsed() -> None:
    def msg(mid: str, body: dict[str, Any]) -> dict[str, Any]:
        return {"id": mid, "from": "919811100001", **body}

    payload = {"entry": [{"changes": [{"field": "messages", "value": {
        "metadata": {"phone_number_id": "10987"},
        "messages": [
            msg("w1", {"type": "interactive", "interactive": {
                "type": "button_reply", "button_reply": {"id": "order:confirm:abc",
                                                         "title": "Confirm"}}}),
            msg("w2", {"type": "interactive", "interactive": {
                "type": "list_reply", "list_reply": {"id": "menu:status", "title": "My orders"}}}),
            msg("w3", {"type": "button", "button": {"payload": "menu:reorder",
                                                    "text": "Repeat last order"}}),
            # A WhatsApp Flow reply and a tap without an id are not ours to handle.
            msg("w4", {"type": "interactive", "interactive": {"type": "nfm_reply"}}),
            msg("w5", {"type": "interactive", "interactive": {
                "type": "button_reply", "button_reply": {"title": "Confirm"}}}),
        ],
    }}]}]}
    messages, ignored = extract_inbound_messages(payload, "10987")
    assert ignored == 2
    assert [(m.message_type, m.interactive_reply_id, m.text_body) for m in messages] == [
        ("interactive", "order:confirm:abc", "Confirm"),
        ("interactive", "menu:status", "My orders"),
        ("interactive", "menu:reorder", "Repeat last order"),
    ]


# ------------------------------------------------------------ summary buttons


async def test_summary_has_buttons_and_confirm_tap_places_the_order_only_once(
    db_session: AsyncSession, meta_api: FakeMetaAPI, wa_client: MetaWhatsAppClient,
    tmp_path: Path,
) -> None:
    s = await _seed(db_session, "btn-confirm")
    tenant, phone = s["tenant"], s["customer"].whatsapp_phone

    summary = await _say(db_session, tenant, phone, PLACE_GHEE, tmp_path, wa=wa_client)
    sent = meta_api.interactive[-1]
    assert sent["type"] == "button"
    assert sent["body"]["text"] == summary.reply_text
    assert [b["reply"]["title"] for b in sent["action"]["buttons"]] == [
        "Confirm", "Edit", "Cancel",
    ]
    confirm_id = _button_ids(summary)[0]
    assert confirm_id.startswith("order:confirm:")

    placed = await _tap(db_session, tenant, phone, confirm_id, tmp_path, wa=wa_client)
    assert placed.order_reference is not None
    assert meta_api.sent[-1]["type"] == "text"  # the confirmation itself has no buttons
    assert len(await _orders(db_session)) == 1

    # A second tap (double tap, or tapping again later) must not place another order.
    again = await _tap(db_session, tenant, phone, confirm_id, tmp_path, wa=wa_client)
    assert again.reply_text == STALE_BUTTON_REPLY and again.show_menu
    assert len(await _orders(db_session)) == 1


async def test_buttons_on_an_older_summary_cannot_confirm_the_newer_draft(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    s = await _seed(db_session, "btn-old")
    tenant, phone = s["tenant"], s["customer"].whatsapp_phone

    first = await _say(db_session, tenant, phone, PLACE_GHEE, tmp_path)
    second = await _say(db_session, tenant, phone, PLACE_GHEE, tmp_path)
    assert _button_ids(first) != _button_ids(second)

    old = await _tap(db_session, tenant, phone, _button_ids(first)[0], tmp_path)
    assert old.reply_text == OLD_SUMMARY_REPLY
    assert await _orders(db_session) == []

    ok = await _tap(db_session, tenant, phone, _button_ids(second)[0], tmp_path)
    assert ok.order_reference is not None


async def test_typed_confirm_still_works_alongside_buttons(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    s = await _seed(db_session, "btn-typed")
    tenant, phone = s["tenant"], s["customer"].whatsapp_phone
    summary = await _say(db_session, tenant, phone, PLACE_GHEE, tmp_path)
    assert "reply CONFIRM or CANCEL" in summary.reply_text
    placed = await _say(db_session, tenant, phone, CONFIRM, tmp_path)
    assert placed.order_reference is not None


async def _type(
    db: AsyncSession, tenant: Tenant, phone: str, text: str, tmp: Path
) -> OrchestrationOutcome:
    """A typed message that must be handled without the AI."""
    event = WebhookEvent(
        tenant_id=tenant.id, meta_message_id=f"wamid.K{next(_ids)}", sender_phone=phone,
        message_type="text", text_body=text, payload_hash="h", signature_valid=True,
        processing_status="ready_for_ai",
    )
    db.add(event)
    await db.commit()
    return await process_ready_webhook_event(
        db, webhook_event_id=event.id, stt_provider=StubSTT(),
        extraction_provider=ExplodingExtractor(), storage=LocalMediaStorage(tmp),
    )


@pytest.mark.parametrize("text", ["CONFIRM", " Confirm! ", "ok  confirm", "कन्फर्म"])
async def test_typed_confirm_keyword_places_the_order_without_the_ai(
    db_session: AsyncSession, tmp_path: Path, text: str
) -> None:
    s = await _seed(db_session, "kw-confirm")
    tenant, phone = s["tenant"], s["customer"].whatsapp_phone
    await _say(db_session, tenant, phone, PLACE_GHEE, tmp_path)

    placed = await _type(db_session, tenant, phone, text, tmp_path)
    assert placed.order_reference is not None
    assert len(await _orders(db_session)) == 1


@pytest.mark.parametrize("text", ["CANCEL", "cancel order.", "Cancel karo"])
async def test_typed_cancel_keyword_discards_the_draft_without_the_ai(
    db_session: AsyncSession, tmp_path: Path, text: str
) -> None:
    s = await _seed(db_session, "kw-cancel")
    tenant, phone = s["tenant"], s["customer"].whatsapp_phone
    await _say(db_session, tenant, phone, PLACE_GHEE, tmp_path)

    out = await _type(db_session, tenant, phone, text, tmp_path)
    assert out.reply_text == DRAFT_CANCELLED_REPLY and out.show_menu
    conv = (await db_session.execute(
        select(Conversation).execution_options(populate_existing=True)
    )).scalar_one()
    assert conv.state == ConversationState.IDLE.value and conv.draft_payload == {}
    assert await _orders(db_session) == []


async def test_keywords_go_to_the_ai_without_an_open_draft_or_inside_a_longer_message(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    s = await _seed(db_session, "kw-ai")
    tenant, phone = s["tenant"], s["customer"].whatsapp_phone
    unclear = AIExtractionResult(intent=CustomerIntent.UNCLEAR, confidence=0.9)

    # No open draft: "confirm" means nothing on its own, so the AI decides.
    out = await _say(db_session, tenant, phone, unclear, tmp_path, text="confirm")
    assert out.show_menu and out.order_reference is None

    # Open draft, but more than the keyword: the AI reads the rest of the message.
    await _say(db_session, tenant, phone, PLACE_GHEE, tmp_path)
    out = await _say(db_session, tenant, phone, unclear, tmp_path,
                     text="confirm but make the ghee 5")
    assert out.order_reference is None
    assert await _orders(db_session) == []


async def test_edit_keeps_the_draft_and_cancel_discards_it_with_the_menu(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    s = await _seed(db_session, "btn-edit")
    tenant, phone = s["tenant"], s["customer"].whatsapp_phone
    summary = await _say(db_session, tenant, phone, PLACE_GHEE, tmp_path)
    _, edit_id, cancel_id = _button_ids(summary)

    edit = await _tap(db_session, tenant, phone, edit_id, tmp_path)
    assert edit.conversation_state == ConversationState.AWAITING_CONFIRMATION.value

    cancel = await _tap(db_session, tenant, phone, cancel_id, tmp_path)
    assert cancel.reply_text == DRAFT_CANCELLED_REPLY and cancel.show_menu
    conv = (await db_session.execute(
        select(Conversation).execution_options(populate_existing=True)
    )).scalar_one()
    assert conv.state == ConversationState.IDLE.value and conv.draft_payload == {}
    assert await _orders(db_session) == []


# ------------------------------------------------------------ welcome menu


async def test_greeting_opens_the_menu_without_asking_the_ai(
    db_session: AsyncSession, meta_api: FakeMetaAPI, wa_client: MetaWhatsAppClient,
    tmp_path: Path,
) -> None:
    s = await _seed(db_session, "menu-hi")
    event = WebhookEvent(
        tenant_id=s["tenant"].id, meta_message_id="wamid.HI", message_type="text",
        sender_phone=s["customer"].whatsapp_phone, text_body="  Namaste! ",
        payload_hash="h", signature_valid=True, processing_status="ready_for_ai",
    )
    db_session.add(event)
    await db_session.commit()
    out = await process_ready_webhook_event(
        db_session, webhook_event_id=event.id, stt_provider=StubSTT(),
        extraction_provider=ExplodingExtractor(), storage=LocalMediaStorage(tmp_path),
        wa_client=wa_client,
    )
    assert out.reply_text == WELCOME_REPLY
    [menu] = meta_api.interactive
    assert menu["type"] == "list" and menu["action"]["button"] == "Menu"
    rows = menu["action"]["sections"][0]["rows"]
    assert [r["id"] for r in rows] == [rid for rid, _, _ in MENU_ROWS]
    assert all(len(r["title"]) <= 24 and len(r["description"]) <= 72 for r in rows)


async def test_greeting_inside_an_order_still_goes_to_the_ai(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    s = await _seed(db_session, "menu-hi-order")
    out = await _say(db_session, s["tenant"], s["customer"].whatsapp_phone, PLACE_GHEE,
                     tmp_path, text="hi, 2 ghee please")
    assert out.conversation_state == ConversationState.AWAITING_CONFIRMATION.value


async def test_unclear_message_gets_the_menu(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    s = await _seed(db_session, "menu-unclear")
    unclear = AIExtractionResult(intent=CustomerIntent.UNCLEAR, confidence=0.9)
    out = await _say(db_session, s["tenant"], s["customer"].whatsapp_phone, unclear, tmp_path)
    assert out.show_menu


async def test_menu_status_and_talk_to_team(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    s = await _seed(db_session, "menu-rows")
    tenant, phone = s["tenant"], s["customer"].whatsapp_phone

    status = await _tap(db_session, tenant, phone, MENU_STATUS, tmp_path)
    assert status.reply_text == NO_RECENT_ORDERS_REPLY

    staff = await _tap(db_session, tenant, phone, MENU_STAFF, tmp_path, title="Talk to our team")
    assert staff.reply_text == STAFF_REPLY and staff.escalated
    [task] = await _tasks(db_session, TaskType.ESCALATION)
    assert task.assigned_user_id == s["rep"].id

    unknown = await _tap(db_session, tenant, phone, "something:old", tmp_path)
    assert unknown.reply_text == WELCOME_REPLY and unknown.show_menu


# ------------------------------------------------------------ repeat last order


async def test_repeat_last_order_drafts_it_at_todays_rates_and_leaves_out_inactive_items(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    s = await _seed(db_session, "reorder")
    tenant, phone = s["tenant"], s["customer"].whatsapp_phone

    nothing = await _tap(db_session, tenant, phone, MENU_REORDER, tmp_path)
    assert nothing.reply_text == NO_PREVIOUS_ORDER_REPLY

    oil = CatalogItem(tenant_id=tenant.id, sku="OIL-5L", tally_item_name="Mustard Oil 5L",
                      unit="CAN", base_price=Decimal("900.00"), stock_qty=Decimal("50"))
    db_session.add(oil)
    await db_session.commit()
    both = AIExtractionResult(intent=CustomerIntent.PLACE_ORDER, confidence=0.97, items=[
        ExtractedLineItem(raw_item_name="GHEE-1L", quantity=Decimal("3")),
        ExtractedLineItem(raw_item_name="OIL-5L", quantity=Decimal("1")),
    ])
    await _say(db_session, tenant, phone, both, tmp_path)
    first = await _say(db_session, tenant, phone, CONFIRM, tmp_path)

    # Since then: ghee got dearer and the oil was deactivated in Tally.
    await db_session.execute(update(CatalogItem).where(CatalogItem.sku == "GHEE-1L")
                             .values(base_price=Decimal("650.00")))
    await db_session.execute(update(CatalogItem).where(CatalogItem.sku == "OIL-5L")
                             .values(is_active=False))
    await db_session.commit()

    again = await _tap(db_session, tenant, phone, MENU_REORDER, tmp_path)
    assert f"Repeat of order {first.order_reference}" in again.reply_text
    assert "Left out (no longer available): Mustard Oil 5L" in again.reply_text
    assert "3 TIN x Rs.650.00 = Rs.1950.00" in again.reply_text
    assert again.conversation_state == ConversationState.AWAITING_CONFIRMATION.value

    placed = await _tap(db_session, tenant, phone, _button_ids(again)[0], tmp_path)
    assert placed.order_total == Decimal("1950.00")
    assert len(await _orders(db_session)) == 2


# ------------------------------------------------------------ sending


async def test_long_summary_goes_as_text_then_buttons_under_a_short_prompt(
    db_session: AsyncSession, meta_api: FakeMetaAPI, wa_client: MetaWhatsAppClient,
    tmp_path: Path,
) -> None:
    s = await _seed(db_session, "btn-long")
    tenant = s["tenant"]
    items = []
    for i in range(30):
        sku = f"ITEM-{i:02d}"
        db_session.add(CatalogItem(
            tenant_id=tenant.id, sku=sku, tally_item_name=f"Long product name number {i:02d}",
            unit="PCS", base_price=Decimal("10.00"), stock_qty=Decimal("100"),
        ))
        items.append(ExtractedLineItem(raw_item_name=sku, quantity=Decimal("1")))
    await db_session.commit()
    big = AIExtractionResult(intent=CustomerIntent.PLACE_ORDER, items=items, confidence=0.97)

    out = await _say(db_session, tenant, s["customer"].whatsapp_phone, big, tmp_path,
                     wa=wa_client)
    assert len(out.reply_text) > INTERACTIVE_BODY_LIMIT
    text, buttons = meta_api.sent[-2:]
    assert text["type"] == "text" and text["text"]["body"] == out.reply_text
    assert buttons["interactive"]["body"]["text"] == SHORT_BUTTON_PROMPT


async def test_rejected_interactive_message_falls_back_to_plain_text(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    s = await _seed(db_session, "btn-fallback")
    sent: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        import json

        body = json.loads(req.content)
        if body.get("type") == "interactive":
            return httpx.Response(400, json={"error": {"message": "bad"}})
        sent.append(body)
        return httpx.Response(200, json={"messages": [{"id": "wamid.OUT"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        wa = MetaWhatsAppClient(base_url="https://graph.test", http_client=http)
        out = await _say(db_session, s["tenant"], s["customer"].whatsapp_phone, PLACE_GHEE,
                         tmp_path, wa=wa)
    assert [m["text"]["body"] for m in sent] == [out.reply_text]
