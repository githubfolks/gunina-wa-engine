"""Editing an open draft in place: "ghee 5 kar do", "oil hatao", "2 aur sugar"."""

import itertools
from decimal import Decimal
from pathlib import Path

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.catalog import CatalogItem
from app.models.order import Conversation, ConversationState, Order, WebhookEvent
from app.models.tenant import Tenant
from app.schemas.ai import (
    AIExtractionResult,
    CustomerIntent,
    DraftChange,
    DraftChangeAction,
    ExtractedLineItem,
)
from app.services.ai_orchestrator import (
    ALL_ITEMS_REMOVED_REPLY,
    NO_OPEN_DRAFT_REPLY,
    OLD_SUMMARY_REPLY,
    UNCLEAR_CHANGE_REPLY,
    OrchestrationOutcome,
    process_ready_webhook_event,
)
from app.services.media_storage import LocalMediaStorage
from tests.test_critical_regressions import CONFIRM, StubSTT
from tests.test_interactive_replies import _tap
from tests.test_workflow_regressions import _say, _seed

_ids = itertools.count(1)

SET, ADD, REMOVE = DraftChangeAction.SET, DraftChangeAction.ADD, DraftChangeAction.REMOVE


class RecordingExtractor:
    """Returns a fixed result and remembers the draft the AI was shown."""

    def __init__(self, result: AIExtractionResult) -> None:
        self.result = result
        self.draft_items: list[str] | None = None

    async def extract_from_text(
        self, text: str, *, catalog_context: list[str], conversation_state: str,
        draft_items: list[str] | None = None,
    ) -> AIExtractionResult:
        self.draft_items = draft_items
        return self.result

    async def extract_from_image(self, *a: object, **kw: object) -> AIExtractionResult:
        return self.result


def _edit(*changes: tuple[str, DraftChangeAction, str | None], confidence: float = 0.95
          ) -> AIExtractionResult:
    return AIExtractionResult(
        intent=CustomerIntent.MODIFY_ORDER, confidence=confidence,
        changes=[
            DraftChange(raw_item_name=name, action=action,
                        quantity=Decimal(qty) if qty else None)
            for name, action, qty in changes
        ],
    )


async def _seeded_draft(
    db: AsyncSession, slug: str, tmp: Path
) -> tuple[dict, OrchestrationOutcome]:
    """Ghee x2 and oil x1 in an open draft; sugar is in the catalog but not the draft."""
    s = await _seed(db, slug)
    db.add_all([
        CatalogItem(tenant_id=s["tenant"].id, sku="OIL-5L", tally_item_name="Mustard Oil 5L",
                    unit="CAN", base_price=Decimal("900.00"), stock_qty=Decimal("50")),
        CatalogItem(tenant_id=s["tenant"].id, sku="SUGAR-50", tally_item_name="Sugar 50kg",
                    unit="BAG", base_price=Decimal("2000.00"), stock_qty=Decimal("20")),
    ])
    await db.commit()
    both = AIExtractionResult(intent=CustomerIntent.PLACE_ORDER, confidence=0.97, items=[
        ExtractedLineItem(raw_item_name="GHEE-1L", quantity=Decimal("2")),
        ExtractedLineItem(raw_item_name="OIL-5L", quantity=Decimal("1")),
    ])
    summary = await _say(db, s["tenant"], s["customer"].whatsapp_phone, both, tmp)
    return s, summary


async def _send(
    db: AsyncSession, tenant: Tenant, phone: str, extractor: RecordingExtractor, tmp: Path
) -> OrchestrationOutcome:
    event = WebhookEvent(
        tenant_id=tenant.id, meta_message_id=f"wamid.E{next(_ids)}", sender_phone=phone,
        message_type="text", text_body="change", payload_hash="h", signature_valid=True,
        processing_status="ready_for_ai",
    )
    db.add(event)
    await db.commit()
    return await process_ready_webhook_event(
        db, webhook_event_id=event.id, stt_provider=StubSTT(), extraction_provider=extractor,
        storage=LocalMediaStorage(tmp),
    )


async def _draft(db: AsyncSession) -> Conversation:
    return (await db.execute(
        select(Conversation).execution_options(populate_existing=True)
    )).scalar_one()


def _lines(conv: Conversation) -> dict[str, str]:
    return {i["sku"]: i["quantity"] for i in conv.draft_payload.get("items", [])}


async def test_the_ai_is_shown_the_open_draft(db_session: AsyncSession, tmp_path: Path) -> None:
    s, _ = await _seeded_draft(db_session, "edit-context", tmp_path)
    ext = RecordingExtractor(_edit(("Desi Ghee 1L", SET, "5")))
    await _send(db_session, s["tenant"], s["customer"].whatsapp_phone, ext, tmp_path)
    assert ext.draft_items == [
        "Desi Ghee 1L (SKU GHEE-1L): 2 TIN", "Mustard Oil 5L (SKU OIL-5L): 1 CAN",
    ]


async def test_set_add_and_remove_change_only_those_lines_and_reprice(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    s, first = await _seeded_draft(db_session, "edit-apply", tmp_path)
    tenant, phone = s["tenant"], s["customer"].whatsapp_phone

    out = await _send(db_session, tenant, phone, RecordingExtractor(_edit(
        ("desi ghee 1l", SET, "5"),      # draft line, matched by name (any case)
        ("OIL-5L", REMOVE, None),        # draft line, matched by SKU
        ("Sugar 50kg", ADD, "2"),        # new item, from the catalog
    )), tmp_path)
    assert out.reply_text.startswith("Updated order.")
    assert "5 TIN x Rs.600.00 = Rs.3000.00" in out.reply_text
    assert "Mustard Oil" not in out.reply_text
    assert "Subtotal: Rs.7000.00" in out.reply_text
    assert _lines(await _draft(db_session)) == {"GHEE-1L": "5", "SUGAR-50": "2"}

    # "2 more ghee" adds to what's there.
    await _send(db_session, tenant, phone,
                RecordingExtractor(_edit(("Desi Ghee 1L", ADD, "2"))), tmp_path)
    assert _lines(await _draft(db_session))["GHEE-1L"] == "7"

    # The first summary's buttons no longer work; the latest one's do.
    stale = await _tap(db_session, tenant, phone, first.buttons[0][0], tmp_path)
    assert stale.reply_text == OLD_SUMMARY_REPLY
    latest = (await _draft(db_session)).draft_payload["draft_id"]
    placed = await _tap(db_session, tenant, phone, f"order:confirm:{latest}", tmp_path)
    assert placed.order_total == Decimal("8200.00")


async def test_a_change_that_cannot_be_applied_leaves_the_draft_untouched(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    s, _ = await _seeded_draft(db_session, "edit-reject", tmp_path)
    tenant, phone = s["tenant"], s["customer"].whatsapp_phone
    before = (await _draft(db_session)).draft_payload

    # One good change plus one unknown item: nothing is applied.
    out = await _send(db_session, tenant, phone, RecordingExtractor(_edit(
        ("Desi Ghee 1L", SET, "5"), ("unicorn oil", ADD, "1"),
    )), tmp_path)
    assert "couldn't find unicorn oil" in out.reply_text
    assert out.reply_text.endswith("Your order is unchanged.")
    assert (await _draft(db_session)).draft_payload == before

    no_qty = await _send(db_session, tenant, phone,
                         RecordingExtractor(_edit(("Sugar 50kg", ADD, None))), tmp_path)
    assert "How many Sugar 50kg" in no_qty.reply_text
    assert (await _draft(db_session)).draft_payload == before

    unsure = await _send(db_session, tenant, phone,
                         RecordingExtractor(_edit(("Desi Ghee 1L", SET, "5"), confidence=0.2)),
                         tmp_path)
    assert unsure.reply_text == UNCLEAR_CHANGE_REPLY
    assert (await _draft(db_session)).draft_payload == before


async def test_removing_an_item_not_in_the_order_says_so(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    s, _ = await _seeded_draft(db_session, "edit-notin", tmp_path)
    out = await _send(db_session, s["tenant"], s["customer"].whatsapp_phone, RecordingExtractor(
        _edit(("Sugar 50kg", REMOVE, None), ("Desi Ghee 1L", SET, "3"))
    ), tmp_path)
    assert "Not in your order, so nothing removed: Sugar 50kg" in out.reply_text
    assert _lines(await _draft(db_session)) == {"GHEE-1L": "3", "OIL-5L": "1"}


async def test_removing_every_item_cancels_the_draft(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    s, _ = await _seeded_draft(db_session, "edit-empty", tmp_path)
    out = await _send(db_session, s["tenant"], s["customer"].whatsapp_phone, RecordingExtractor(
        _edit(("Desi Ghee 1L", REMOVE, None), ("Mustard Oil 5L", REMOVE, None))
    ), tmp_path)
    assert out.reply_text == ALL_ITEMS_REMOVED_REPLY and out.show_menu
    conv = await _draft(db_session)
    assert conv.state == ConversationState.IDLE.value and conv.draft_payload == {}
    assert (await db_session.execute(select(Order))).first() is None


async def test_item_deactivated_since_the_draft_is_left_out_on_edit(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    s, _ = await _seeded_draft(db_session, "edit-inactive", tmp_path)
    await db_session.execute(
        update(CatalogItem).where(CatalogItem.sku == "OIL-5L").values(is_active=False)
    )
    await db_session.commit()
    out = await _send(db_session, s["tenant"], s["customer"].whatsapp_phone,
                      RecordingExtractor(_edit(("Desi Ghee 1L", SET, "4"))), tmp_path)
    assert "Left out (no longer available): Mustard Oil 5L" in out.reply_text
    assert _lines(await _draft(db_session)) == {"GHEE-1L": "4"}


async def test_edit_without_an_open_draft_does_nothing(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    s, _ = await _seeded_draft(db_session, "edit-none", tmp_path)
    tenant, phone = s["tenant"], s["customer"].whatsapp_phone
    await _say(db_session, tenant, phone, CONFIRM, tmp_path)  # the draft becomes an order
    out = await _send(db_session, tenant, phone,
                      RecordingExtractor(_edit(("Desi Ghee 1L", SET, "5"))), tmp_path)
    assert out.reply_text == NO_OPEN_DRAFT_REPLY
    [order] = (await db_session.execute(select(Order))).scalars().all()
    assert order.total_amount == Decimal("2100.00")
