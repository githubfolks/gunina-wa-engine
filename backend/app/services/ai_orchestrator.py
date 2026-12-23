import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import select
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
from app.models.catalog import Customer
from app.models.order import Conversation, ConversationState, Order, OrderStatus, WebhookEvent
from app.models.tenant import Tenant
from app.schemas.ai import AIExtractionResult, CustomerIntent, ExtractedLineItem
from app.services.escalation_service import open_escalation_task
from app.services.media_storage import MediaStorage, get_media_storage
from app.services.notification_service import (
    notify_credit_approval_needed,
    notify_dispatch_task,
    notify_escalation,
)
from app.services.order_engine import (
    PricedDraftResult,
    finalize_confirmed_order,
    price_draft_items,
)
from app.services.push_service import PushProvider
from app.services.rag_service import search_catalog_items, search_store_policies

logger = logging.getLogger(__name__)

AI_FAILURE_REPLY = (
    "Sorry, we couldn't process your message just now. "
    "Our team has been notified and will get back to you shortly."
)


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


CONFIRM_PROMPT = "Please reply CONFIRM to place your order, or CANCEL to discard it."
DRAFT_EXPIRED_REPLY = (
    "Your earlier draft order has expired, so nothing was placed. "
    "Please send your item list again."
)
PRICE_CHANGED_PREFIX = "Prices have changed since your last summary. Updated order:"

# WhatsApp opt-out keywords (exact message, case-insensitive). Opted-out customers still get
# replies when they write to us, but no proactive order updates or templates.
OPT_OUT_KEYWORDS = frozenset({"stop", "unsubscribe", "stop all", "opt out", "optout"})
OPT_IN_KEYWORDS = frozenset({"start", "subscribe", "unstop", "opt in", "optin"})
OPT_OUT_REPLY = (
    "You will no longer receive order update messages from us. You can still message us to "
    "order anytime. Reply START to turn updates back on."
)
OPT_IN_REPLY = "Order update messages are turned back on. Reply STOP to turn them off."

ORDER_STATUS_LABELS = {
    OrderStatus.PENDING_APPROVAL.value: "awaiting credit approval",
    OrderStatus.CONFIRMED.value: "confirmed, being prepared",
    OrderStatus.SYNCED_TO_TALLY.value: "confirmed, being prepared",
    OrderStatus.PACKED.value: "packed, ready to dispatch",
    OrderStatus.DISPATCHED.value: "dispatched, on the way",
    OrderStatus.DELIVERED.value: "delivered",
    OrderStatus.REJECTED.value: "not approved",
    OrderStatus.CANCELLED.value: "cancelled",
}
ORDER_STATUS_LOOKBACK = timedelta(days=30)
NO_RECENT_ORDERS_REPLY = (
    "I couldn't find any orders from your number in the last 30 days. "
    "Send your item list anytime to place a new order."
)


def _opt_keyword(event: WebhookEvent) -> str | None:
    """Return "out" / "in" when the whole message is an opt-out / opt-in keyword."""
    if event.message_type != "text" or not event.text_body:
        return None
    text = " ".join(event.text_body.strip().lower().split()).strip(".!")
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
    if not orders:
        return NO_RECENT_ORDERS_REPLY
    lines = ["Your recent orders:"]
    for o in orders:
        label = ORDER_STATUS_LABELS.get(o.status, o.status.replace("_", " "))
        lines.append(
            f"- {o.order_reference} ({o.created_at:%d %b}, Rs.{o.total_amount}): {label}"
        )
    return "\n".join(lines)


def _draft_payload(priced: PricedDraftResult) -> dict[str, object]:
    return {
        "items": [
            {
                "sku": p.sku,
                "quantity": str(p.quantity),
                "unit": p.unit,
                "unit_price": str(p.unit_price),
            }
            for p in priced.priced_items
        ],
        "subtotal": str(priced.subtotal),
        "created_at": datetime.now(UTC).isoformat(),
    }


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


def _format_confirmation_summary(priced: PricedDraftResult) -> str:
    lines = ["Order Summary (verified catalog rates):"]
    for item in priced.priced_items:
        lines.append(
            f"- {item.item_name} ({item.sku}): {item.quantity} {item.unit} x "
            f"Rs.{item.unit_price} = Rs.{item.line_total}"
        )
    lines.append(f"Subtotal: Rs.{priced.subtotal} (+ GST as applicable)")

    if priced.stock_warnings:
        lines.append("")
        lines.append("Low stock notice:")
        for w in priced.stock_warnings:
            lines.append(
                f"- {w.item_name}: requested {w.requested_qty} {w.unit}, "
                f"currently synced stock {w.available_stock} {w.unit}."
            )
        lines.append("Reply with updated quantities to adjust, or reply 'CONFIRM' to proceed.")
    else:
        lines.append("Reply 'CONFIRM' to place this order or 'CANCEL' to discard.")
    return "\n".join(lines)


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

    customer = (
        await db.execute(
            select(Customer)
            .where(
                Customer.tenant_id == tenant.id,
                Customer.whatsapp_phone == normalize_phone(event.sender_phone),
            )
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()

    if customer is None:
        outcome = OrchestrationOutcome(
            reply_text=(
                "Your WhatsApp number is not yet linked to a registered account. "
                "Please contact our sales desk for assistance."
            ),
            conversation_state=ConversationState.ESCALATED.value,
            escalated=True,
        )
        event.processing_status = "processed"
        await db.commit()
        await _send_reply_if_configured(tenant, event.sender_phone, outcome.reply_text, wa_client)
        return outcome

    conv = await _get_or_create_conversation(db, tenant_id=tenant.id, customer=customer)
    conv.last_customer_msg_at = datetime.now(UTC)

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
            reply_text=OPT_OUT_REPLY if opt == "out" else OPT_IN_REPLY,
            conversation_state=conv.state,
        )
        event.processing_status = "processed"
        event.error_message = None
        await db.commit()
        await _send_reply_if_configured(
            tenant, customer.whatsapp_phone, outcome.reply_text, wa_client
        )
        return outcome

    catalog_preview = await search_catalog_items(db, tenant_id=tenant.id, limit=25)
    catalog_context = [f"{c.sku} | {c.tally_item_name} ({c.unit})" for c in catalog_preview]
    media_storage = storage or get_media_storage()

    try:
        extraction = await _extract_from_event(
            event=event,
            conversation_state=conv.state,
            catalog_context=catalog_context,
            stt_provider=stt_provider,
            extraction_provider=extraction_provider,
            storage=media_storage,
        )
        outcome = await _apply_state_transition(
            db=db,
            tenant=tenant,
            customer=customer,
            conv=conv,
            event=event,
            extraction=extraction,
            embedding_provider=embedding_provider,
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

    await _send_reply_if_configured(tenant, customer.whatsapp_phone, outcome.reply_text, wa_client)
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
    customer = (
        await db.execute(
            select(Customer)
            .where(
                Customer.tenant_id == tenant.id,
                Customer.whatsapp_phone == normalize_phone(event.sender_phone),
            )
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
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
    await db.commit()

    await _send_reply_if_configured(tenant, phone, reply_text, wa_client)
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
) -> OrchestrationOutcome:
    if extraction.intent == CustomerIntent.CANCEL_ORDER:
        conv.state = ConversationState.IDLE.value
        conv.draft_payload = {}
        return OrchestrationOutcome(
            reply_text="Your draft order has been cancelled. Send a new list anytime.",
            conversation_state=conv.state,
        )

    if extraction.intent == CustomerIntent.ORDER_STATUS:
        return OrchestrationOutcome(
            reply_text=await _order_status_reply(db, tenant_id=tenant.id, customer=customer),
            conversation_state=conv.state,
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
                reply_text="I don't have a verified policy on file for that. Escalating to staff.",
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
                reply_text=(
                    "I could not find verified catalog pricing for the requested item(s). "
                    "Our sales team will assist you shortly."
                ),
                conversation_state=conv.state,
                escalated=True,
            )
        lines = [
            f"- {p.item_name} ({p.sku}): Rs.{p.unit_price} / {p.unit} (+ GST as applicable)"
            for p in priced.priced_items
        ]
        if priced.unmapped_items:
            lines.append(
                f"Unverified items (staff will confirm): {', '.join(priced.unmapped_items)}"
            )
        return OrchestrationOutcome(reply_text="\n".join(lines), conversation_state=conv.state)

    if (
        extraction.intent == CustomerIntent.CONFIRM_ORDER
        and conv.state == ConversationState.AWAITING_CONFIRMATION.value
        and conv.draft_payload.get("items")
    ):
        if extraction.confidence < get_settings().ai_min_confidence:
            # Never place an order on a message we're unsure was a confirmation.
            return OrchestrationOutcome(reply_text=CONFIRM_PROMPT, conversation_state=conv.state)
        if _draft_expired(conv.draft_payload, datetime.now(UTC)):
            conv.state = ConversationState.IDLE.value
            conv.draft_payload = {}
            return OrchestrationOutcome(
                reply_text=DRAFT_EXPIRED_REPLY, conversation_state=conv.state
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
                reply_text=(
                    "One or more items in your draft are no longer active in our catalog. "
                    "Please re-submit your order or contact our team."
                ),
                conversation_state=conv.state,
                escalated=True,
            )
        if _prices_changed(conv.draft_payload, priced):
            # The customer agreed to the old total; show the new one and ask again.
            conv.draft_payload = _draft_payload(priced)
            return OrchestrationOutcome(
                reply_text=f"{PRICE_CHANGED_PREFIX}\n{_format_confirmation_summary(priced)}",
                conversation_state=conv.state,
            )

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

        if finalized.requires_credit_approval:
            reply = (
                f"Order {finalized.order.order_reference} (Rs.{finalized.order.total_amount} "
                "+ GST as applicable) has been received and is awaiting credit approval. "
                "We will notify you once approved."
            )
        else:
            reply = (
                f"Order {finalized.order.order_reference} (Rs.{finalized.order.total_amount} "
                "+ GST as applicable) is confirmed and queued for dispatch."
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

    if extraction.intent == CustomerIntent.PLACE_ORDER and extraction.items:
        if extraction.confidence < get_settings().ai_min_confidence:
            return OrchestrationOutcome(
                reply_text=(
                    extraction.clarification_needed
                    or "Your message/image was slightly unclear. Please resend clearly."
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
            missing_str = ", ".join(priced.unmapped_items)
            return OrchestrationOutcome(
                reply_text=(
                    f"I could not match these item(s) in our verified catalog: {missing_str}. "
                    "Please clarify the exact product name(s), or our sales team will help."
                ),
                conversation_state=conv.state,
                escalated=True,
            )

        conv.draft_payload = _draft_payload(priced)
        conv.state = ConversationState.AWAITING_CONFIRMATION.value
        return OrchestrationOutcome(
            reply_text=_format_confirmation_summary(priced),
            conversation_state=conv.state,
        )

    return OrchestrationOutcome(
        reply_text=(
            extraction.clarification_needed
            or "Please send your item list (text, voice note, or photo) to place an order."
        ),
        conversation_state=conv.state,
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
