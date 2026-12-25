import logging
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.phone import normalize_phone
from app.core.security import decrypt_secret
from app.integrations.ai_providers import (
    AIProviderError,
    EmbeddingProvider,
    OrderExtractionProvider,
    STTProvider,
)
from app.integrations.whatsapp_client import MetaWhatsAppClient, WhatsAppAPIError
from app.models.audit import AuditLog
from app.models.catalog import CatalogItem, Customer
from app.models.order import (
    Conversation,
    ConversationState,
    Invoice,
    Order,
    OrderItem,
    OrderStatus,
    WebhookEvent,
)
from app.models.tenant import Tenant
from app.schemas.ai import (
    AIExtractionResult,
    CustomerIntent,
    DraftChangeAction,
    ExtractedLineItem,
)
from app.services.bill_pdf import invoice_pdf_bytes
from app.services.bot_text import (
    customer_language,
    has_devanagari,
    localize,
    t,
    use_tenant_texts,
)
from app.services.escalation_service import open_escalation_task
from app.services.media_storage import MediaStorage, get_media_storage
from app.services.notification_service import (
    notify_credit_approval_needed,
    notify_dispatch_task,
    notify_escalation,
)
from app.services.order_engine import (
    PricedDraftResult,
    calculate_effective_exposure,
    finalize_confirmed_order,
    price_draft_items,
)
from app.services.push_service import PushProvider
from app.services.rag_service import (
    resolve_catalog_item,
    search_catalog_items,
    search_store_policies,
)
from app.services.registration_service import handle_unregistered_message

logger = logging.getLogger(__name__)

# English texts, kept as names for callers and tests; replies go out in the customer's
# language via bot_text.
AI_FAILURE_REPLY = t("ai_failure", "en")


@dataclass
class OrchestrationOutcome:
    reply_text: str
    conversation_state: str
    order_reference: str | None = None
    requires_credit_approval: bool = False
    escalated: bool = False
    already_processed: bool = False
    # Set when an order was created, so staff can be notified after commit.
    task_id: uuid.UUID | None = None
    task_assigned_user_id: uuid.UUID | None = None
    order_total: Decimal | None = None
    # Set when this message opened a new escalation task (staff are pushed after commit).
    escalation_task_id: uuid.UUID | None = None
    # Quick-reply buttons sent with the reply, as (id, title) pairs.
    buttons: list[tuple[str, str]] = field(default_factory=list)
    # Send the reply with the main menu (a WhatsApp list) attached.
    show_menu: bool = False
    # A PDF sent after the reply: (its bytes, filename, caption).
    document: tuple[bytes, str, str] | None = None


CONFIRM_PROMPT = t("confirm_prompt", "en")
DRAFT_EXPIRED_REPLY = t("draft_expired", "en")
PRICE_CHANGED_PREFIX = t("price_changed_prefix", "en")
DRAFT_CANCELLED_REPLY = t("draft_cancelled", "en")

# ---- Main menu and buttons. Taps arrive as "interactive" events carrying these ids and are
# handled without the AI. Meta limits: button title 20 chars, list row title 24, description
# 72, button/list body 1024 (we keep list bodies to the same limit).
INTERACTIVE_BODY_LIMIT = 1024
MENU_ORDER, MENU_REORDER, MENU_STATUS, MENU_STAFF, MENU_LANGUAGE = (
    "menu:order", "menu:reorder", "menu:status", "menu:staff", "menu:language",
)
MENU_BALANCE, MENU_BILLS = "menu:balance", "menu:bills"
_MENU_KEYS = [
    (MENU_ORDER, "menu_order"),
    (MENU_REORDER, "menu_reorder"),
    (MENU_STATUS, "menu_status"),
    (MENU_BALANCE, "menu_balance"),
    (MENU_BILLS, "menu_bills"),
    (MENU_STAFF, "menu_staff"),
    (MENU_LANGUAGE, "menu_language"),
]


def menu_rows(lang: str) -> list[tuple[str, str, str]]:
    return [(rid, t(key, lang), t(f"{key}_desc", lang)) for rid, key in _MENU_KEYS]


MENU_ROWS = menu_rows("en")
LANGUAGE_BUTTONS = [("lang:en", "English"), ("lang:hi", "Hinglish")]
WELCOME_REPLY = t("welcome", "en")
# Whole-message greetings that open the menu without asking the AI.
GREETING_KEYWORDS = frozenset({
    "hi", "hii", "hiii", "hello", "helo", "hey", "namaste", "namaskar", "menu", "help",
})
# Whole-message requests to switch the reply language.
LANGUAGE_KEYWORDS = {
    "english": "en", "angrezi": "en",
    "hindi": "hi", "hinglish": "hi", "\u0939\u093f\u0902\u0926\u0940": "hi",
    "\u0939\u093f\u0928\u094d\u0926\u0940": "hi",
}
ORDER_HOW_TO_REPLY = t("order_how_to", "en")
STAFF_REPLY = t("staff", "en")
NO_PREVIOUS_ORDER_REPLY = t("no_previous_order", "en")
EDIT_DRAFT_REPLY = t("edit_draft", "en")
NO_OPEN_DRAFT_REPLY = t("no_open_draft", "en")
UNCLEAR_CHANGE_REPLY = t("unclear_change", "en")
ALL_ITEMS_REMOVED_REPLY = t("all_items_removed", "en")
STALE_BUTTON_REPLY = t("stale_button", "en")
OLD_SUMMARY_REPLY = t("old_summary", "en")
SHORT_BUTTON_PROMPT = t("short_button_prompt", "en")

# WhatsApp opt-out keywords (exact message, case-insensitive). Opted-out customers still get
# replies when they write to us, but no proactive order updates or templates.
# Typed answers to an open order summary, matched on the whole message (see _whole_message),
# so they work without the AI. Anything longer ("confirm but make ghee 5") goes to the AI.
CONFIRM_KEYWORDS = frozenset({
    "confirm", "confirmed", "confirm order", "yes confirm", "ok confirm", "haan confirm",
    "\u0915\u0928\u094d\u092b\u0930\u094d\u092e",  # कन्फर्म
})
CANCEL_KEYWORDS = frozenset({
    "cancel", "cancel order", "cancel karo", "cancel kar do",
    "\u0915\u0948\u0902\u0938\u0932",  # कैंसल
})
OPT_OUT_KEYWORDS = frozenset({"stop", "unsubscribe", "stop all", "opt out", "optout"})
OPT_IN_KEYWORDS = frozenset({"start", "subscribe", "unstop", "opt in", "optin"})
OPT_OUT_REPLY = t("opt_out", "en")
OPT_IN_REPLY = t("opt_in", "en")

ORDER_STATUS_KEYS = {
    OrderStatus.PENDING_APPROVAL.value: "status_pending_approval",
    OrderStatus.CONFIRMED.value: "status_confirmed",
    OrderStatus.SYNCED_TO_TALLY.value: "status_confirmed",
    OrderStatus.PACKED.value: "status_packed",
    OrderStatus.DISPATCHED.value: "status_dispatched",
    OrderStatus.DELIVERED.value: "status_delivered",
    OrderStatus.REJECTED.value: "status_rejected",
    OrderStatus.CANCELLED.value: "status_cancelled",
}
ORDER_STATUS_LOOKBACK = timedelta(days=30)
RECENT_BILLS_SHOWN = 5
# Customers are in India; IST has no daylight saving, so a fixed offset is exact.
IST = timezone(timedelta(hours=5, minutes=30))
NO_RECENT_ORDERS_REPLY = t("no_recent_orders", "en")


def _whole_message(event: WebhookEvent) -> str | None:
    """The text message, lower-cased with spacing and trailing ./! tidied; None otherwise."""
    if event.message_type != "text" or not event.text_body:
        return None
    return " ".join(event.text_body.strip().lower().split()).strip(".!")


def _draft_keyword(event: WebhookEvent, conv: Conversation) -> str | None:
    """Return "confirm" / "cancel" when the whole message is that keyword and an order summary
    is waiting for an answer; None otherwise (the message then goes to the AI as usual)."""
    if not _open_draft_items(conv):
        return None
    text = _whole_message(event)
    if text in CONFIRM_KEYWORDS:
        return "confirm"
    if text in CANCEL_KEYWORDS:
        return "cancel"
    return None


def _cancel_draft(conv: Conversation, lang: str) -> OrchestrationOutcome:
    conv.state = ConversationState.IDLE.value
    conv.draft_payload = {}
    return OrchestrationOutcome(
        reply_text=t("draft_cancelled", lang), conversation_state=conv.state, show_menu=True
    )


def _opt_keyword(event: WebhookEvent) -> str | None:
    """Return "out" / "in" when the whole message is an opt-out / opt-in keyword."""
    text = _whole_message(event)
    if text in OPT_OUT_KEYWORDS:
        return "out"
    if text in OPT_IN_KEYWORDS:
        return "in"
    return None


async def _order_status_reply(db: AsyncSession, *, tenant_id: uuid.UUID, customer: Customer) -> str:
    orders = (
        await db.execute(
            select(Order)
            .where(
                Order.tenant_id == tenant_id,
                Order.customer_id == customer.id,
                Order.status != OrderStatus.DRAFT.value,
                Order.created_at >= datetime.now(UTC) - ORDER_STATUS_LOOKBACK,
            )
            .order_by(Order.created_at.desc(), Order.id.desc())
            .limit(3)
        )
    ).scalars().all()
    lang = customer_language(customer)
    if not orders:
        return t("no_recent_orders", lang)
    lines = [t("recent_orders_header", lang)]
    for o in orders:
        key = ORDER_STATUS_KEYS.get(o.status)
        label = t(key, lang) if key else o.status.replace("_", " ")
        lines.append(
            f"- {o.order_reference} ({o.created_at:%d %b}, Rs.{o.total_amount}): {label}"
        )
    return "\n".join(lines)


def _draft_payload(priced: PricedDraftResult) -> dict[str, object]:
    return {
        "items": [
            {
                "sku": p.sku,
                "name": p.item_name,
                "quantity": str(p.quantity),
                "unit": p.unit,
                "unit_price": str(p.unit_price),
            }
            for p in priced.priced_items
        ],
        "subtotal": str(priced.subtotal),
        "created_at": datetime.now(UTC).isoformat(),
        # Ties the summary's buttons to this draft, so a tap on an older summary can't
        # confirm a newer one.
        "draft_id": uuid.uuid4().hex[:12],
    }


def _summary_buttons(draft_id: str, lang: str) -> list[tuple[str, str]]:
    return [
        (f"order:confirm:{draft_id}", t("btn_confirm", lang)),
        (f"order:edit:{draft_id}", t("btn_edit", lang)),
        (f"order:cancel:{draft_id}", t("btn_cancel", lang)),
    ]


def _is_greeting(event: WebhookEvent) -> bool:
    return _whole_message(event) in GREETING_KEYWORDS


def _draft_expired(draft: dict[str, object], now: datetime) -> bool:
    """Drafts without a timestamp predate expiry tracking and count as expired."""
    try:
        created = datetime.fromisoformat(str(draft["created_at"]))
    except (KeyError, ValueError):
        return True
    return now - created > timedelta(hours=get_settings().draft_expiry_hours)


def _prices_changed(draft: dict[str, object], priced: PricedDraftResult) -> bool:
    quoted = {
        str(i["sku"]): Decimal(str(i.get("unit_price", "-1")))
        for i in draft.get("items", [])  # type: ignore[union-attr]
    }
    current = {p.sku: p.unit_price for p in priced.priced_items}
    return quoted != current or str(draft.get("subtotal")) != str(priced.subtotal)


def _format_confirmation_summary(priced: PricedDraftResult, lang: str) -> str:
    lines = [t("summary_header", lang)]
    for item in priced.priced_items:
        lines.append(
            f"- {item.item_name} ({item.sku}): {item.quantity} {item.unit} x "
            f"Rs.{item.unit_price} = Rs.{item.line_total}"
        )
    lines.append(t("summary_subtotal", lang, subtotal=priced.subtotal))

    if priced.stock_warnings:
        lines.append("")
        lines.append(t("low_stock_header", lang))
        for w in priced.stock_warnings:
            lines.append(
                t("low_stock_line", lang, name=w.item_name, requested=w.requested_qty,
                  unit=w.unit, available=w.available_stock)
            )
        lines.append(t("summary_cta_low_stock", lang))
    else:
        lines.append(t("summary_cta", lang))
    lines.append(t("summary_typed", lang))
    return "\n".join(lines)


def _summary_outcome(
    conv: Conversation, priced: PricedDraftResult, lang: str, *, prefix: str = ""
) -> OrchestrationOutcome:
    """Open (or replace) the customer's draft and reply with its summary and buttons."""
    conv.draft_payload = _draft_payload(priced)
    conv.state = ConversationState.AWAITING_CONFIRMATION.value
    summary = _format_confirmation_summary(priced, lang)
    return OrchestrationOutcome(
        reply_text=f"{prefix}\n{summary}" if prefix else summary,
        conversation_state=conv.state,
        buttons=_summary_buttons(str(conv.draft_payload["draft_id"]), lang),
    )


async def _get_or_create_conversation(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    customer: Customer,
) -> Conversation:
    """Return the customer's single conversation row, locked for this transaction.

    This lock is the per-customer serialization point: a concurrent message from the same
    customer waits here until the first one commits, then sees its committed state.
    """
    await db.execute(
        pg_insert(Conversation)
        .values(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            customer_id=customer.id,
            wa_thread_id=customer.whatsapp_phone,
            state=ConversationState.IDLE.value,
            draft_payload={},
        )
        .on_conflict_do_nothing(constraint="uq_conversations_tenant_customer")
    )
    stmt = (
        select(Conversation)
        .where(
            Conversation.tenant_id == tenant_id,
            Conversation.customer_id == customer.id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return (await db.execute(stmt)).scalar_one()


async def process_ready_webhook_event(
    db: AsyncSession,
    *,
    webhook_event_id: uuid.UUID,
    stt_provider: STTProvider,
    extraction_provider: OrderExtractionProvider,
    embedding_provider: EmbeddingProvider | None = None,
    storage: MediaStorage | None = None,
    wa_client: MetaWhatsAppClient | None = None,
    final_attempt: bool = True,
    push_provider: PushProvider | None = None,
) -> OrchestrationOutcome:
    """Execute Layer 2 multimodal parsing, RAG grounding, and deterministic order transitions.

    Safe to run more than once for the same event and concurrently for the same customer:
    the event row lock + ``processed`` check make re-runs no-ops, and the lock on the
    customer's single conversation row serializes their messages so drafts, confirmations
    and credit checks cannot race. All state changes for one event commit in one transaction.

    On an AI/provider failure nothing from this message is kept and the error is re-raised.
    A transient failure on a non-final attempt leaves the event ``ready_for_ai`` so the
    worker can retry; otherwise the event becomes ``ai_failed`` and the customer gets a
    fallback reply instead of silence.
    """
    event = (
        await db.execute(
            select(WebhookEvent)
            .where(WebhookEvent.id == webhook_event_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if event is None:
        raise LookupError(f"WebhookEvent not found: {webhook_event_id}")
    if event.processing_status == "processed":
        await db.commit()  # nothing pending; ends the transaction and releases the row lock
        return OrchestrationOutcome(
            reply_text="",
            conversation_state="already_processed",
            already_processed=True,
        )

    tenant = (
        await db.execute(select(Tenant).where(Tenant.id == event.tenant_id))
    ).scalar_one()
    use_tenant_texts(tenant.bot_text_overrides)

    customer = (
        await db.execute(
            select(Customer)
            .where(
                Customer.tenant_id == tenant.id,
                Customer.whatsapp_phone == normalize_phone(event.sender_phone),
                Customer.is_active.is_(True),  # removed from Tally: treated as unregistered
            )
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()

    if customer is None:
        # Not in Tally (or removed from it): the shop can ask to register.
        event.processing_status = "processed"
        reply = await handle_unregistered_message(
            db, tenant=tenant, event=event, push_provider=push_provider
        )
        outcome = OrchestrationOutcome(
            reply_text=reply,
            conversation_state=ConversationState.ESCALATED.value,
            escalated=True,
        )
        await _send_reply_if_configured(tenant, event.sender_phone, outcome.reply_text, wa_client)
        return outcome

    conv = await _get_or_create_conversation(db, tenant_id=tenant.id, customer=customer)
    conv.last_customer_msg_at = datetime.now(UTC)
    if has_devanagari(event.text_body):
        _learn_language(customer, "hi", source="auto")

    opt = _opt_keyword(event)
    if opt is not None:
        before = customer.wa_opted_out_at
        customer.wa_opted_out_at = (before or datetime.now(UTC)) if opt == "out" else None
        if (before is None) != (customer.wa_opted_out_at is None):
            db.add(
                AuditLog(
                    tenant_id=tenant.id,
                    actor_type="customer_whatsapp",
                    actor_id=str(customer.id),
                    action=f"customer.whatsapp_opted_{opt}",
                    entity_type="customer",
                    entity_id=str(customer.id),
                )
            )
        outcome = OrchestrationOutcome(
            reply_text=t("opt_out" if opt == "out" else "opt_in", customer_language(customer)),
            conversation_state=conv.state,
        )
        event.processing_status = "processed"
        event.error_message = None
        await db.commit()
        await _send_reply_if_configured(
            tenant, customer.whatsapp_phone, outcome.reply_text, wa_client
        )
        return outcome

    media_storage = storage or get_media_storage()
    try:
        if event.message_type == "interactive":
            outcome = await _handle_reply_tap(
                db=db,
                tenant=tenant,
                customer=customer,
                conv=conv,
                event=event,
                embedding_provider=embedding_provider,
                storage=media_storage,
            )
        elif (keyword := _draft_keyword(event, conv)) is not None:
            # Typed CONFIRM / CANCEL is as certain as a button tap: no AI, so it works when
            # the AI is down, as the summary's "reply CONFIRM or CANCEL" promises.
            if keyword == "confirm":
                outcome = await _confirm_draft(
                    db=db,
                    tenant=tenant,
                    customer=customer,
                    conv=conv,
                    event=event,
                    embedding_provider=embedding_provider,
                )
            else:
                outcome = _cancel_draft(conv, customer_language(customer))
        elif (choice := LANGUAGE_KEYWORDS.get(_whole_message(event) or "")) is not None:
            _learn_language(customer, choice, source="customer")
            outcome = OrchestrationOutcome(
                reply_text=t("language_set", choice), conversation_state=conv.state
            )
        elif _is_greeting(event):
            outcome = OrchestrationOutcome(
                reply_text=t("welcome", customer_language(customer)),
                conversation_state=conv.state,
                show_menu=True,
            )
        else:
            catalog_preview = await search_catalog_items(db, tenant_id=tenant.id, limit=25)
            catalog_context = [
                f"{c.sku} | {c.tally_item_name} ({c.unit})" for c in catalog_preview
            ]
            extraction = await _extract_from_event(
                event=event,
                conversation_state=conv.state,
                draft_items=_draft_context(conv),
                catalog_context=catalog_context,
                stt_provider=stt_provider,
                extraction_provider=extraction_provider,
                storage=media_storage,
            )
            if extraction.language in ("en", "hi"):
                _learn_language(customer, extraction.language, source="auto")
            outcome = await _apply_state_transition(
                db=db,
                tenant=tenant,
                customer=customer,
                conv=conv,
                event=event,
                extraction=extraction,
                embedding_provider=embedding_provider,
                storage=media_storage,
            )
    except (AIProviderError, FileNotFoundError, ValueError) as exc:
        await _handle_ai_failure(
            db,
            webhook_event_id=webhook_event_id,
            exc=exc,
            final_attempt=final_attempt,
            wa_client=wa_client,
            push_provider=push_provider,
        )
        raise

    if outcome.escalated:
        escalation = await open_escalation_task(
            db,
            tenant_id=tenant.id,
            customer=customer,
            customer_message=event.text_body or f"[{event.message_type} message]",
            bot_reply=outcome.reply_text,
        )
        if escalation.created:
            outcome.escalation_task_id = escalation.task.id
            outcome.task_assigned_user_id = escalation.task.assigned_user_id

    event.processing_status = "processed"
    event.error_message = None
    await db.commit()

    await _send_outcome(
        tenant, customer.whatsapp_phone, outcome, wa_client, customer_language(customer)
    )
    if outcome.document is not None:
        await _send_document(tenant, customer.whatsapp_phone, outcome.document, wa_client)
    await _notify_staff_of_new_order(db, push_provider, tenant_id=tenant.id, outcome=outcome)
    if outcome.escalation_task_id is not None:
        await notify_escalation(
            db,
            push_provider,
            tenant_id=tenant.id,
            customer_name=customer.name,
            task_id=outcome.escalation_task_id,
            assigned_user_id=outcome.task_assigned_user_id,
        )
    return outcome


def _learn_language(customer: Customer, lang: str, *, source: str) -> None:
    """Remember the customer's reply language. Detection ("auto") never overrides a choice
    made by the customer or staff; a choice always wins."""
    if source == "auto" and customer.reply_language_source in ("customer", "staff"):
        return
    customer.reply_language = lang
    customer.reply_language_source = source


async def _notify_staff_of_new_order(
    db: AsyncSession,
    provider: PushProvider | None,
    *,
    tenant_id: uuid.UUID,
    outcome: OrchestrationOutcome,
) -> None:
    if outcome.order_reference is None or outcome.task_id is None:
        return
    if outcome.requires_credit_approval:
        await notify_credit_approval_needed(
            db,
            provider,
            tenant_id=tenant_id,
            order_reference=outcome.order_reference,
            total_amount=outcome.order_total or Decimal("0"),
            task_id=outcome.task_id,
        )
    else:
        await notify_dispatch_task(
            db,
            provider,
            tenant_id=tenant_id,
            order_reference=outcome.order_reference,
            task_id=outcome.task_id,
            assigned_user_id=outcome.task_assigned_user_id,
        )


def is_retryable_ai_error(exc: BaseException) -> bool:
    return isinstance(exc, AIProviderError) and exc.transient


async def _handle_ai_failure(
    db: AsyncSession,
    *,
    webhook_event_id: uuid.UUID,
    exc: BaseException,
    final_attempt: bool,
    wa_client: MetaWhatsAppClient | None,
    push_provider: PushProvider | None = None,
) -> None:
    """Discard partial work from this message and record the failure; when no retry will
    follow, tell the customer and hand the conversation to staff.

    Note: the rollback expires every object loaded in ``db``; callers must not read ORM
    attributes from this session afterwards without re-selecting (the worker doesn't).
    """
    will_retry = not final_attempt and is_retryable_ai_error(exc)
    logger.warning(
        "Layer 2 AI processing failed",
        extra={
            "extra_data": {
                "event_id": str(webhook_event_id),
                "error": str(exc),
                "will_retry": will_retry,
            }
        },
    )
    if not will_retry:
        await fail_event(
            db,
            webhook_event_id=webhook_event_id,
            status="ai_failed",
            error=str(exc),
            reply_text=AI_FAILURE_REPLY,
            wa_client=wa_client,
            push_provider=push_provider,
        )
        return

    await db.rollback()  # drops any flushed draft/order changes and releases row locks
    event = (
        await db.execute(
            select(WebhookEvent)
            .where(WebhookEvent.id == webhook_event_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    event.processing_status = "ready_for_ai"
    event.error_message = str(exc)[:2000]
    await db.commit()


async def fail_event(
    db: AsyncSession,
    *,
    webhook_event_id: uuid.UUID,
    status: str,
    error: str,
    reply_text: str,
    wa_client: MetaWhatsAppClient | None,
    push_provider: PushProvider | None = None,
) -> None:
    """Give up on an inbound message: mark it failed, reply to the customer and open (or add
    to) an escalation task so a person follows up. Discards uncommitted work in ``db``.
    A message that was meanwhile processed by another run is left alone.
    """
    await db.rollback()
    event = (
        await db.execute(
            select(WebhookEvent)
            .where(WebhookEvent.id == webhook_event_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    if event.processing_status == "processed":
        await db.commit()
        return
    event.processing_status = status
    event.error_message = error[:2000]

    tenant = (
        await db.execute(
            select(Tenant)
            .where(Tenant.id == event.tenant_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    use_tenant_texts(tenant.bot_text_overrides)
    customer = (
        await db.execute(
            select(Customer)
            .where(
                Customer.tenant_id == tenant.id,
                Customer.whatsapp_phone == normalize_phone(event.sender_phone),
                Customer.is_active.is_(True),  # removed from Tally: treated as unregistered
            )
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if customer is not None and has_devanagari(event.text_body):
        # The rollback above also undid the language learned from this message: learn it
        # again so the apology goes out in Hindi, as any other reply to it would.
        _learn_language(customer, "hi", source="auto")
    escalation = None
    if customer is not None:
        await _get_or_create_conversation(db, tenant_id=tenant.id, customer=customer)
        escalation = await open_escalation_task(
            db,
            tenant_id=tenant.id,
            customer=customer,
            customer_message=event.text_body or f"[{event.message_type} message]",
            bot_reply=f"{reply_text} (automatic: {status})",
        )
    customer_name = customer.name if customer is not None else ""
    phone = event.sender_phone
    lang = customer_language(customer)
    await db.commit()

    await _send_reply_if_configured(tenant, phone, localize(reply_text, lang), wa_client)
    if escalation is not None and escalation.created:
        await notify_escalation(
            db,
            push_provider,
            tenant_id=tenant.id,
            customer_name=customer_name,
            task_id=escalation.task.id,
            assigned_user_id=escalation.task.assigned_user_id,
        )


async def _extract_from_event(
    *,
    event: WebhookEvent,
    conversation_state: str,
    draft_items: list[str],
    catalog_context: list[str],
    stt_provider: STTProvider,
    extraction_provider: OrderExtractionProvider,
    storage: MediaStorage,
) -> AIExtractionResult:
    if event.message_type == "text":
        text = (event.text_body or "").strip()
        return await extraction_provider.extract_from_text(
            text,
            catalog_context=catalog_context,
            conversation_state=conversation_state,
            draft_items=draft_items,
        )

    if event.message_type == "audio":
        if not event.media_object_key:
            raise AIProviderError("Audio event missing downloaded media_object_key")
        audio_bytes = await storage.get_bytes(event.media_object_key)
        transcript = await stt_provider.transcribe_audio(
            audio_bytes, mime_type=event.media_mime_type or "audio/ogg"
        )
        return await extraction_provider.extract_from_text(
            transcript,
            catalog_context=catalog_context,
            conversation_state=conversation_state,
            draft_items=draft_items,
        )

    if event.message_type in {"image", "document"}:
        if not event.media_object_key:
            raise AIProviderError("Image/document event missing downloaded media_object_key")
        img_bytes = await storage.get_bytes(event.media_object_key)
        return await extraction_provider.extract_from_image(
            img_bytes,
            mime_type=event.media_mime_type or "image/jpeg",
            caption=event.text_body,
            catalog_context=catalog_context,
        )

    raise AIProviderError(f"Unsupported message type: {event.message_type}")


async def _apply_state_transition(
    *,
    db: AsyncSession,
    tenant: Tenant,
    customer: Customer,
    conv: Conversation,
    event: WebhookEvent,
    extraction: AIExtractionResult,
    embedding_provider: EmbeddingProvider | None,
    storage: MediaStorage,
) -> OrchestrationOutcome:
    lang = customer_language(customer)
    if extraction.intent == CustomerIntent.CANCEL_ORDER:
        conv.state = ConversationState.IDLE.value
        conv.draft_payload = {}
        return OrchestrationOutcome(
            reply_text=t("draft_cancelled", lang), conversation_state=conv.state
        )

    if extraction.intent == CustomerIntent.ORDER_STATUS:
        return OrchestrationOutcome(
            reply_text=await _order_status_reply(db, tenant_id=tenant.id, customer=customer),
            conversation_state=conv.state,
        )

    if extraction.intent == CustomerIntent.BALANCE_INQUIRY:
        return await _balance_reply(db, tenant=tenant, customer=customer, conv=conv)

    if extraction.intent == CustomerIntent.INVOICE_REQUEST:
        return await _bills_reply(
            db, tenant=tenant, customer=customer, conv=conv, storage=storage,
            bill_number=extraction.query_text,
        )

    if extraction.intent == CustomerIntent.POLICY_INQUIRY:
        query_vec = (
            await embedding_provider.embed_text(extraction.query_text or event.text_body or "")
            if embedding_provider is not None
            else None
        )
        policies = await search_store_policies(
            db, tenant_id=tenant.id, query_embedding=query_vec, limit=2
        )
        if not policies:
            return OrchestrationOutcome(
                reply_text=t("no_policy", lang),
                conversation_state=conv.state,
                escalated=True,
            )
        policy_text = "\n\n".join(f"{p.title}: {p.content}" for p in policies)
        return OrchestrationOutcome(reply_text=policy_text, conversation_state=conv.state)

    if extraction.intent == CustomerIntent.PRICE_INQUIRY:
        priced = await price_draft_items(
            db,
            tenant_id=tenant.id,
            extracted_items=extraction.items,
            embedding_provider=embedding_provider,
        )
        if not priced.priced_items:
            return OrchestrationOutcome(
                reply_text=t("price_not_found", lang),
                conversation_state=conv.state,
                escalated=True,
            )
        lines = [
            t("price_line", lang, name=p.item_name, sku=p.sku, price=p.unit_price, unit=p.unit)
            for p in priced.priced_items
        ]
        if priced.unmapped_items:
            lines.append(t("unverified_items", lang, items=", ".join(priced.unmapped_items)))
        return OrchestrationOutcome(reply_text="\n".join(lines), conversation_state=conv.state)

    if (
        extraction.intent == CustomerIntent.CONFIRM_ORDER
        and conv.state == ConversationState.AWAITING_CONFIRMATION.value
        and conv.draft_payload.get("items")
    ):
        if extraction.confidence < get_settings().ai_min_confidence:
            # Never place an order on a message we're unsure was a confirmation.
            return OrchestrationOutcome(
                reply_text=t("confirm_prompt", lang), conversation_state=conv.state
            )
        return await _confirm_draft(
            db=db,
            tenant=tenant,
            customer=customer,
            conv=conv,
            event=event,
            embedding_provider=embedding_provider,
        )

    if extraction.intent == CustomerIntent.MODIFY_ORDER:
        return await _modify_draft(
            db=db,
            tenant=tenant,
            conv=conv,
            lang=lang,
            extraction=extraction,
            embedding_provider=embedding_provider,
        )

    if extraction.intent == CustomerIntent.PLACE_ORDER and extraction.items:
        if extraction.confidence < get_settings().ai_min_confidence:
            return OrchestrationOutcome(
                reply_text=(
                    extraction.clarification_needed or t("unclear_input", lang)
                ),
                conversation_state=conv.state,
                escalated=True,
            )

        priced = await price_draft_items(
            db,
            tenant_id=tenant.id,
            extracted_items=extraction.items,
            embedding_provider=embedding_provider,
        )
        if priced.unmapped_items:
            # BR-01: Never invent prices or drop unmapped items silently
            return OrchestrationOutcome(
                reply_text=t("unmatched_items", lang, items=", ".join(priced.unmapped_items)),
                conversation_state=conv.state,
                escalated=True,
            )

        return _summary_outcome(conv, priced, lang)

    return OrchestrationOutcome(
        reply_text=extraction.clarification_needed or t("send_list_prompt", lang),
        conversation_state=conv.state,
        show_menu=True,
    )


async def _confirm_draft(
    *,
    db: AsyncSession,
    tenant: Tenant,
    customer: Customer,
    conv: Conversation,
    event: WebhookEvent,
    embedding_provider: EmbeddingProvider | None,
) -> OrchestrationOutcome:
    """Place the customer's open draft: re-price it live, then finalize (or re-ask on change)."""
    lang = customer_language(customer)
    if _draft_expired(conv.draft_payload, datetime.now(UTC)):
        conv.state = ConversationState.IDLE.value
        conv.draft_payload = {}
        return OrchestrationOutcome(
            reply_text=t("draft_expired", lang), conversation_state=conv.state
        )
    draft_items = [
        ExtractedLineItem(
            raw_item_name=i["sku"],
            quantity=Decimal(str(i["quantity"])),
            unit=i.get("unit"),
        )
        for i in conv.draft_payload["items"]
    ]
    # Re-price live against catalog_items so prices are always verified at confirmation time
    priced = await price_draft_items(
        db,
        tenant_id=tenant.id,
        extracted_items=draft_items,
        embedding_provider=embedding_provider,
    )
    if priced.unmapped_items or not priced.priced_items:
        conv.state = ConversationState.ESCALATED.value
        return OrchestrationOutcome(
            reply_text=t("draft_items_inactive", lang),
            conversation_state=conv.state,
            escalated=True,
        )
    if _prices_changed(conv.draft_payload, priced):
        # The customer agreed to the old total; show the new one and ask again.
        return _summary_outcome(conv, priced, lang, prefix=t("price_changed_prefix", lang))

    media_urls = [event.media_object_key] if event.media_object_key else []
    finalized = await finalize_confirmed_order(
        db,
        tenant=tenant,
        customer=customer,
        priced_draft=priced,
        raw_input_media_urls=media_urls,
    )
    conv.state = ConversationState.IDLE.value
    conv.draft_payload = {}

    reply = t(
        "order_pending_approval" if finalized.requires_credit_approval else "order_confirmed",
        lang,
        ref=finalized.order.order_reference,
        total=finalized.order.total_amount,
    )
    return OrchestrationOutcome(
        reply_text=reply,
        conversation_state=conv.state,
        order_reference=finalized.order.order_reference,
        requires_credit_approval=finalized.requires_credit_approval,
        task_id=finalized.task.id,
        task_assigned_user_id=finalized.task.assigned_user_id,
        order_total=finalized.order.total_amount,
    )


async def _send_reply_if_configured(
    tenant: Tenant,
    to_phone: str | None,
    reply_text: str,
    wa_client: MetaWhatsAppClient | None,
) -> None:
    if wa_client is None or not to_phone:
        return
    if not tenant.wa_phone_number_id or not tenant.wa_access_token_enc:
        return
    try:
        token = decrypt_secret(tenant.wa_access_token_enc)
        await wa_client.send_text_message(
            phone_number_id=tenant.wa_phone_number_id,
            access_token=token,
            to_phone=to_phone,
            body=reply_text,
        )
    except (WhatsAppAPIError, ValueError) as exc:
        logger.warning(
            "Failed to dispatch WhatsApp reply",
            extra={"extra_data": {"tenant_id": str(tenant.id), "error": str(exc)}},
        )


async def _handle_reply_tap(
    *,
    db: AsyncSession,
    tenant: Tenant,
    customer: Customer,
    conv: Conversation,
    event: WebhookEvent,
    embedding_provider: EmbeddingProvider | None,
    storage: MediaStorage,
) -> OrchestrationOutcome:
    """Act on a tapped button or menu row. Deterministic: the AI is never asked."""
    reply_id = event.interactive_reply_id or ""
    lang = customer_language(customer)

    if reply_id.startswith("order:"):
        _, action, draft_id = (reply_id.split(":", 2) + ["", ""])[:3]
        open_draft_id = (
            str(conv.draft_payload.get("draft_id") or "")
            if conv.state == ConversationState.AWAITING_CONFIRMATION.value
            and conv.draft_payload.get("items")
            else ""
        )
        if not open_draft_id:
            # Already placed, cancelled or expired: a second tap must never re-order.
            return OrchestrationOutcome(
                reply_text=t("stale_button", lang), conversation_state=conv.state, show_menu=True
            )
        if draft_id != open_draft_id:
            return OrchestrationOutcome(
                reply_text=t("old_summary", lang), conversation_state=conv.state
            )
        if action == "confirm":
            return await _confirm_draft(
                db=db,
                tenant=tenant,
                customer=customer,
                conv=conv,
                event=event,
                embedding_provider=embedding_provider,
            )
        if action == "edit":
            return OrchestrationOutcome(
                reply_text=t("edit_draft", lang), conversation_state=conv.state
            )
        if action == "cancel":
            return _cancel_draft(conv, lang)

    if reply_id in ("lang:en", "lang:hi"):
        choice = reply_id.removeprefix("lang:")
        _learn_language(customer, choice, source="customer")
        return OrchestrationOutcome(
            reply_text=t("language_set", choice), conversation_state=conv.state
        )
    if reply_id == MENU_LANGUAGE:
        return OrchestrationOutcome(
            reply_text=t("language_prompt", lang),
            conversation_state=conv.state,
            buttons=LANGUAGE_BUTTONS,
        )
    if reply_id == MENU_ORDER:
        return OrchestrationOutcome(
            reply_text=t("order_how_to", lang), conversation_state=conv.state
        )
    if reply_id == MENU_REORDER:
        return await _repeat_last_order(db, tenant=tenant, customer=customer, conv=conv)
    if reply_id == MENU_STATUS:
        return OrchestrationOutcome(
            reply_text=await _order_status_reply(db, tenant_id=tenant.id, customer=customer),
            conversation_state=conv.state,
        )
    if reply_id == MENU_BALANCE:
        return await _balance_reply(db, tenant=tenant, customer=customer, conv=conv)
    if reply_id == MENU_BILLS:
        return await _bills_reply(
            db, tenant=tenant, customer=customer, conv=conv, storage=storage
        )
    if reply_id == MENU_STAFF:
        return OrchestrationOutcome(
            reply_text=t("staff", lang), conversation_state=conv.state, escalated=True
        )
    # Unknown id (e.g. a button from an older bot version): offer the menu.
    return OrchestrationOutcome(
        reply_text=t("welcome", lang), conversation_state=conv.state, show_menu=True
    )


def _plain_qty(qty: Decimal) -> Decimal:
    """3.000 -> 3 and 2.500 -> 2.5 (order lines store three decimals), never 1E+1."""
    q = Decimal(qty)
    return q.quantize(Decimal(1)) if q == q.to_integral_value() else q.normalize()


async def _repeat_last_order(
    db: AsyncSession, *, tenant: Tenant, customer: Customer, conv: Conversation
) -> OrchestrationOutcome:
    """Draft the customer's last placed order again at today's verified rates.

    Items are matched by exact SKU only (no semantic search), so an item that has since been
    deactivated is listed as left out rather than swapped for a look-alike.
    """
    lang = customer_language(customer)
    last = (
        await db.execute(
            select(Order)
            .where(
                Order.tenant_id == tenant.id,
                Order.customer_id == customer.id,
                Order.status.notin_(
                    [
                        OrderStatus.DRAFT.value,
                        OrderStatus.CANCELLED.value,
                        OrderStatus.REJECTED.value,
                    ]
                ),
            )
            .order_by(Order.created_at.desc(), Order.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    rows = (
        (
            await db.execute(
                select(OrderItem, CatalogItem.sku)
                .join(CatalogItem, CatalogItem.id == OrderItem.catalog_item_id)
                .where(OrderItem.tenant_id == tenant.id, OrderItem.order_id == last.id)
                .order_by(OrderItem.created_at, OrderItem.id)
            )
        ).all()
        if last is not None
        else []
    )
    if last is None or not rows:
        return OrchestrationOutcome(
            reply_text=t("no_previous_order", lang), conversation_state=conv.state
        )

    names = {sku: item.item_name_snapshot for item, sku in rows}
    priced = await price_draft_items(
        db,
        tenant_id=tenant.id,
        extracted_items=[
            ExtractedLineItem(raw_item_name=sku, quantity=_plain_qty(item.quantity), unit=item.unit)
            for item, sku in rows
        ],
        embedding_provider=None,
    )
    left_out = [names.get(raw.removesuffix(" (price not available)"), raw)
                for raw in priced.unmapped_items]
    if not priced.priced_items:
        return OrchestrationOutcome(
            reply_text=t("reorder_none_available", lang, ref=last.order_reference),
            conversation_state=conv.state,
        )
    prefix = t("reorder_prefix", lang, ref=last.order_reference)
    if left_out:
        prefix += "\n" + t("left_out", lang, items=", ".join(left_out))
    return _summary_outcome(conv, priced, lang, prefix=prefix)


async def _send_outcome(
    tenant: Tenant,
    to_phone: str | None,
    outcome: OrchestrationOutcome,
    wa_client: MetaWhatsAppClient | None,
    lang: str = "en",
) -> None:
    """Send the reply, with its buttons or the menu when it has them.

    A body too long for an interactive message goes out as plain text first, followed by the
    buttons or menu under a short prompt. If Meta rejects the interactive message, the reply
    is sent as plain text: summaries also say "reply CONFIRM or CANCEL", so typing still works.
    """
    if not outcome.buttons and not outcome.show_menu:
        await _send_reply_if_configured(tenant, to_phone, outcome.reply_text, wa_client)
        return
    if wa_client is None or not to_phone:
        return
    if not tenant.wa_phone_number_id or not tenant.wa_access_token_enc:
        return

    text_sent = False
    try:
        token = decrypt_secret(tenant.wa_access_token_enc)
        body = outcome.reply_text
        if len(body) > INTERACTIVE_BODY_LIMIT:
            await wa_client.send_text_message(
                phone_number_id=tenant.wa_phone_number_id,
                access_token=token,
                to_phone=to_phone,
                body=body,
            )
            text_sent = True
            body = t("short_button_prompt" if outcome.buttons else "welcome", lang)
        if outcome.buttons:
            await wa_client.send_reply_buttons(
                phone_number_id=tenant.wa_phone_number_id,
                access_token=token,
                to_phone=to_phone,
                body=body,
                buttons=outcome.buttons,
            )
        else:
            await wa_client.send_list_message(
                phone_number_id=tenant.wa_phone_number_id,
                access_token=token,
                to_phone=to_phone,
                body=body,
                button_label=t("menu_button", lang),
                rows=menu_rows(lang),
            )
    except (WhatsAppAPIError, ValueError) as exc:
        logger.warning(
            "Failed to send interactive WhatsApp reply",
            extra={
                "extra_data": {
                    "tenant_id": str(tenant.id),
                    "error": str(exc),
                    "fallback_to_text": not text_sent,
                }
            },
        )
        if not text_sent:
            await _send_reply_if_configured(tenant, to_phone, outcome.reply_text, wa_client)


def _open_draft_items(conv: Conversation) -> list[dict[str, str]]:
    if conv.state != ConversationState.AWAITING_CONFIRMATION.value:
        return []
    return list(conv.draft_payload.get("items") or [])


def _draft_context(conv: Conversation) -> list[str]:
    """The open draft as the AI sees it, so "make the ghee 5" can name a draft item."""
    return [
        f"{i.get('name') or i['sku']} (SKU {i['sku']}): {_plain_qty(Decimal(str(i['quantity'])))}"
        f" {i.get('unit') or ''}".rstrip()
        for i in _open_draft_items(conv)
    ]


async def _modify_draft(
    *,
    db: AsyncSession,
    tenant: Tenant,
    conv: Conversation,
    lang: str,
    extraction: AIExtractionResult,
    embedding_provider: EmbeddingProvider | None,
) -> OrchestrationOutcome:
    """Apply "change one line" edits to the open draft, all or nothing, then re-price it.

    Item names are matched to draft lines first (by name or SKU), then to the catalog as in a
    new order (BR-01). If any change can't be applied safely (unknown item, no quantity), the
    draft is left as it was and the customer is told what to fix. A successful edit opens a
    new draft id, so the buttons on the previous summary stop working.
    """
    draft = _open_draft_items(conv)
    if not draft:
        return OrchestrationOutcome(
            reply_text=t("no_open_draft", lang), conversation_state=conv.state
        )
    if not extraction.changes or extraction.confidence < get_settings().ai_min_confidence:
        return OrchestrationOutcome(
            reply_text=extraction.clarification_needed or t("unclear_change", lang),
            conversation_state=conv.state,
        )
    if _draft_expired(conv.draft_payload, datetime.now(UTC)):
        conv.state = ConversationState.IDLE.value
        conv.draft_payload = {}
        return OrchestrationOutcome(
            reply_text=t("draft_expired", lang), conversation_state=conv.state
        )

    quantities: dict[str, Decimal] = {i["sku"]: Decimal(str(i["quantity"])) for i in draft}
    # Drafts saved before names were stored have SKUs only.
    by_name = {str(i["name"]).strip().lower(): i["sku"] for i in draft if i.get("name")}
    by_name.update({i["sku"].strip().lower(): i["sku"] for i in draft})
    names = {i["sku"]: str(i.get("name") or i["sku"]) for i in draft}

    unknown: list[str] = []
    needs_qty: list[str] = []
    not_in_order: list[str] = []
    for change in extraction.changes:
        sku = by_name.get(change.raw_item_name.strip().lower())
        if sku is None:
            item = await resolve_catalog_item(
                db,
                tenant_id=tenant.id,
                raw_item_name=change.raw_item_name,
                embedding_provider=embedding_provider,
            )
            if item is not None:
                sku = item.sku
                names.setdefault(sku, item.tally_item_name)
        if change.action == DraftChangeAction.REMOVE:
            if sku is None or sku not in quantities:
                not_in_order.append(change.raw_item_name)
            else:
                del quantities[sku]
            continue
        if sku is None:
            unknown.append(change.raw_item_name)
        elif change.quantity is None:
            needs_qty.append(names[sku])
        elif change.action == DraftChangeAction.SET:
            quantities[sku] = change.quantity
        else:
            quantities[sku] = quantities.get(sku, Decimal("0")) + change.quantity

    if unknown or needs_qty:
        problems = []
        if unknown:
            problems.append(t("edit_unknown", lang, items=", ".join(unknown)))
        if needs_qty:
            problems.append(t("edit_needs_qty", lang, items=", ".join(needs_qty)))
        # Nothing applied: the draft and its buttons stay as they were.
        return OrchestrationOutcome(
            reply_text=" ".join([*problems, t("edit_unchanged", lang)]),
            conversation_state=conv.state,
        )
    if not quantities:
        conv.state = ConversationState.IDLE.value
        conv.draft_payload = {}
        return OrchestrationOutcome(
            reply_text=t("all_items_removed", lang),
            conversation_state=conv.state,
            show_menu=True,
        )

    units = {i["sku"]: i.get("unit") for i in draft}
    priced = await price_draft_items(
        db,
        tenant_id=tenant.id,
        extracted_items=[
            ExtractedLineItem(raw_item_name=sku, quantity=qty, unit=units.get(sku))
            for sku, qty in quantities.items()
        ],
        embedding_provider=None,
    )
    if not priced.priced_items:
        conv.state = ConversationState.IDLE.value
        conv.draft_payload = {}
        return OrchestrationOutcome(
            reply_text=t("edit_none_available", lang),
            conversation_state=conv.state,
        )
    prefix = t("updated_order", lang)
    left_out = [
        names.get(raw.removesuffix(" (price not available)"), raw)
        for raw in priced.unmapped_items
    ]
    if left_out:
        prefix += "\n" + t("left_out", lang, items=", ".join(left_out))
    if not_in_order:
        prefix += "\n" + t("not_in_order", lang, items=", ".join(not_in_order))
    return _summary_outcome(conv, priced, lang, prefix=prefix)


async def _balance_reply(
    db: AsyncSession, *, tenant: Tenant, customer: Customer, conv: Conversation
) -> OrchestrationOutcome:
    """Outstanding from the last Tally sync, plus orders placed since that Tally hasn't billed
    (the same figure the credit check uses), with the time of the Tally snapshot."""
    lang = customer_language(customer)
    if customer.last_synced_at is None:
        return OrchestrationOutcome(
            reply_text=t("balance_unavailable", lang),
            conversation_state=conv.state,
            escalated=True,
        )
    balance = Decimal(customer.ledger_balance)
    exposure = await calculate_effective_exposure(db, tenant_id=tenant.id, customer=customer)
    unbilled = exposure - balance
    lines = [
        t("balance_due", lang, amount=balance) if balance > 0 else t("balance_none", lang)
    ]
    if unbilled > 0:
        lines.append(t("balance_unbilled", lang, amount=unbilled))
    when = customer.last_synced_at.astimezone(IST).strftime("%d %b %Y, %I:%M %p")
    lines.append(t("balance_as_of", lang, when=when))
    return OrchestrationOutcome(reply_text="\n".join(lines), conversation_state=conv.state)


def _bill_filename(number: str) -> str:
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in number).strip("-")
    return f"Bill-{safe or 'copy'}.pdf"


async def _bills_reply(
    db: AsyncSession,
    *,
    tenant: Tenant,
    customer: Customer,
    conv: Conversation,
    storage: MediaStorage,
    bill_number: str | None = None,
) -> OrchestrationOutcome:
    """The customer's recent bills, then the PDF of the asked-for bill (else the latest):
    the uploaded PDF, or a bill copy generated from its Tally lines. Only this customer's
    bills are ever shown."""
    lang = customer_language(customer)
    mine = (
        Invoice.tenant_id == tenant.id,
        Invoice.customer_id == customer.id,
        Invoice.cancelled_at.is_(None),  # cancelled or deleted in Tally
    )
    recent = list(
        (
            await db.execute(
                select(Invoice)
                .where(*mine)
                .order_by(Invoice.invoice_date.desc(), Invoice.created_at.desc())
                .limit(RECENT_BILLS_SHOWN)
            )
        ).scalars()
    )
    if not recent:
        return OrchestrationOutcome(reply_text=t("bills_none", lang), conversation_state=conv.state)

    lines: list[str] = []
    wanted: Invoice | None = recent[0]
    asked = (bill_number or "").strip()
    if asked:
        wanted = (
            await db.execute(
                select(Invoice)
                .where(*mine, func.lower(Invoice.tally_voucher_no) == asked.lower())
                .order_by(Invoice.invoice_date.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if wanted is None:
            lines.append(t("bill_not_found", lang, number=asked))
    lines.append(t("bills_header", lang))
    for inv in recent:
        lines.append(
            t("bill_line", lang, number=inv.tally_voucher_no,
              date=f"{inv.invoice_date:%d %b %Y}", amount=inv.amount)
        )
    if wanted is not None and wanted not in recent:
        lines.append(
            t("bill_line", lang, number=wanted.tally_voucher_no,
              date=f"{wanted.invoice_date:%d %b %Y}", amount=wanted.amount)
        )

    document = None
    pdf = await invoice_pdf_bytes(db, wanted, storage) if wanted is not None else None
    if wanted is not None and pdf is not None:
        lines.append(t("bill_pdf_attached", lang, number=wanted.tally_voucher_no))
        document = (
            pdf,
            _bill_filename(wanted.tally_voucher_no),
            t("bill_caption", lang, number=wanted.tally_voucher_no),
        )
    else:
        lines.append(t("bill_pdf_missing", lang))
    return OrchestrationOutcome(
        reply_text="\n".join(lines), conversation_state=conv.state, document=document
    )


async def _send_document(
    tenant: Tenant,
    to_phone: str | None,
    document: tuple[bytes, str, str],
    wa_client: MetaWhatsAppClient | None,
) -> None:
    """Upload a PDF to Meta and send it. Failures are logged, never raised: the
    customer already has the text reply."""
    if wa_client is None or not to_phone:
        return
    if not tenant.wa_phone_number_id or not tenant.wa_access_token_enc:
        return
    data, filename, caption = document
    try:
        token = decrypt_secret(tenant.wa_access_token_enc)
        media_id = await wa_client.upload_media(
            phone_number_id=tenant.wa_phone_number_id,
            access_token=token,
            data=data,
            mime_type="application/pdf",
            filename=filename,
        )
        await wa_client.send_document(
            phone_number_id=tenant.wa_phone_number_id,
            access_token=token,
            to_phone=to_phone,
            media_id=media_id,
            filename=filename,
            caption=caption,
        )
    except (WhatsAppAPIError, ValueError, OSError) as exc:
        logger.warning(
            "Failed to send WhatsApp document",
            extra={"extra_data": {"tenant_id": str(tenant.id), "error": str(exc)}},
        )
