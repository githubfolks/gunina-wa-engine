import hashlib
import logging
import mimetypes
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import decrypt_secret
from app.integrations.whatsapp_client import MetaWhatsAppClient, WhatsAppAPIError
from app.models.order import WebhookEvent
from app.models.tenant import Tenant
from app.schemas.whatsapp import NormalizedInboundMessage, WebhookAckResponse
from app.services.media_storage import MediaStorage, get_media_storage
from app.services.queue import JobEnqueuer

logger = logging.getLogger(__name__)

SUPPORTED_MESSAGE_TYPES = {"text", "audio", "image", "document"}
# A tapped reply button or list row; stored as message_type "interactive".
REPLY_MESSAGE_TYPES = {"interactive", "button"}
PROCESS_EVENT_JOB = "process_inbound_whatsapp_event"
# Statuses meaning "accepted but not finished"; a worker crash or Redis outage can strand these.
UNFINISHED_EVENT_STATUSES = ("queued", "ready_for_ai")


def event_job_id(event_id: uuid.UUID | str) -> str:
    """Deterministic ARQ job id so re-enqueueing an event already queued/running is a no-op."""
    return f"wa-event:{event_id}"


async def enqueue_webhook_event(enqueuer: JobEnqueuer, event_id: uuid.UUID) -> bool:
    """Enqueue an event for processing. Returns False (and logs) instead of raising on failure:
    the event is already persisted and the stuck-event sweeper will pick it up later."""
    try:
        await enqueuer.enqueue(PROCESS_EVENT_JOB, str(event_id), _job_id=event_job_id(event_id))
        return True
    except Exception as exc:  # Redis down, network error, etc.
        logger.warning(
            "Failed to enqueue webhook event; sweeper will retry",
            extra={"extra_data": {"event_id": str(event_id), "error": str(exc)}},
        )
        return False


def _tapped_reply(msg: dict[str, Any]) -> tuple[str, str] | None:
    """Return ``(reply id, title)`` for a tapped reply button or list row, else None.

    ``interactive`` covers our own reply buttons and list rows; ``button`` is a quick-reply
    button on a template message (its payload is the id).
    """
    if msg.get("type") == "button":
        btn = msg.get("button") or {}
        reply_id, title = btn.get("payload"), btn.get("text")
    else:
        inter = msg.get("interactive") or {}
        kind = inter.get("type")
        if kind not in {"button_reply", "list_reply"}:
            return None
        chosen = inter.get(kind) or {}
        reply_id, title = chosen.get("id"), chosen.get("title")
    if not isinstance(reply_id, str) or not reply_id:
        return None
    return reply_id[:256], str(title or "")


def extract_inbound_messages(
    payload: dict[str, Any], expected_phone_number_id: str | None = None
) -> tuple[list[NormalizedInboundMessage], int]:
    """Parse Meta WhatsApp Cloud API webhook payload into normalized inbound messages.

    When ``expected_phone_number_id`` is set, messages addressed to any other business
    number (or with no ``metadata.phone_number_id``) are ignored: one Meta app can serve
    several numbers, and a message to another tenant's number must not become an order here.
    """
    messages: list[NormalizedInboundMessage] = []
    ignored = 0

    for entry in payload.get("entry") or []:
        if not isinstance(entry, dict):
            continue
        for change in entry.get("changes") or []:
            if not isinstance(change, dict) or change.get("field") != "messages":
                continue
            value = change.get("value") or {}
            if not isinstance(value, dict):
                continue
            if expected_phone_number_id is not None:
                metadata = value.get("metadata")
                if not isinstance(metadata, dict):
                    metadata = {}
                if str(metadata.get("phone_number_id") or "") != expected_phone_number_id:
                    ignored += len(value.get("messages") or [])
                    continue

            for msg in value.get("messages") or []:
                if not isinstance(msg, dict):
                    ignored += 1
                    continue

                msg_id = msg.get("id")
                sender = msg.get("from")
                msg_type = msg.get("type")

                if not msg_id or not sender:
                    ignored += 1
                    continue

                if msg_type in REPLY_MESSAGE_TYPES:
                    reply = _tapped_reply(msg)
                    if reply is None:
                        ignored += 1
                        continue
                    reply_id, title = reply
                    messages.append(
                        NormalizedInboundMessage(
                            meta_message_id=str(msg_id),
                            sender_phone=str(sender),
                            message_type="interactive",
                            text_body=title,
                            interactive_reply_id=reply_id,
                        )
                    )
                    continue

                if msg_type not in SUPPORTED_MESSAGE_TYPES:
                    ignored += 1
                    continue

                text_body: str | None = None
                media_id: str | None = None
                media_mime_type: str | None = None
                caption: str | None = None

                if msg_type == "text":
                    text_obj = msg.get("text") or {}
                    text_body = text_obj.get("body")
                else:
                    media_obj = msg.get(msg_type) or {}
                    media_id = media_obj.get("id")
                    media_mime_type = media_obj.get("mime_type")
                    caption = media_obj.get("caption")
                    if not media_id:
                        ignored += 1
                        continue
                    if caption:
                        text_body = caption

                messages.append(
                    NormalizedInboundMessage(
                        meta_message_id=str(msg_id),
                        sender_phone=str(sender),
                        message_type=str(msg_type),
                        text_body=text_body,
                        media_id=media_id,
                        media_mime_type=media_mime_type,
                        caption=caption,
                    )
                )

    return messages, ignored


async def ingest_webhook_payload(
    db: AsyncSession,
    *,
    tenant: Tenant,
    raw_body: bytes,
    payload: dict[str, Any],
    enqueuer: JobEnqueuer,
) -> WebhookAckResponse:
    """Persist new webhook messages idempotently and enqueue them for Layer 2 processing."""
    messages, ignored = extract_inbound_messages(payload, tenant.wa_phone_number_id)
    payload_hash = hashlib.sha256(raw_body).hexdigest()

    accepted_ids: list[uuid.UUID] = []
    duplicates = 0

    for msg in messages:
        event_id = uuid.uuid4()
        stmt = (
            pg_insert(WebhookEvent)
            .values(
                id=event_id,
                tenant_id=tenant.id,
                meta_message_id=msg.meta_message_id,
                sender_phone=msg.sender_phone,
                message_type=msg.message_type,
                text_body=msg.text_body,
                media_id=msg.media_id,
                media_mime_type=msg.media_mime_type,
                interactive_reply_id=msg.interactive_reply_id,
                payload_hash=payload_hash,
                signature_valid=True,
                processing_status="queued",
            )
            .on_conflict_do_nothing(index_elements=["meta_message_id"])
            .returning(WebhookEvent.id)
        )
        inserted_id = (await db.execute(stmt)).scalar_one_or_none()
        if inserted_id is None:
            duplicates += 1
        else:
            accepted_ids.append(inserted_id)

    await db.commit()

    # Always ack Meta once events are persisted: failing here would make Meta retry, and the
    # retry would be deduplicated, stranding the event. The sweeper re-enqueues instead.
    for event_id in accepted_ids:
        await enqueue_webhook_event(enqueuer, event_id)

    return WebhookAckResponse(
        status="accepted",
        accepted=len(accepted_ids),
        duplicates=duplicates,
        ignored=ignored,
    )


class MediaDownloadRetry(Exception):
    """A media download failed for a reason worth retrying (network, 429, Meta 5xx)."""


MEDIA_FAILURE_REPLY = (
    "Sorry, we couldn't open the photo or voice note you sent (files must be under 25 MB). "
    "Please send it again, or type your order as a message. Our team has also been notified."
)


async def fetch_and_store_event_media(
    db: AsyncSession,
    *,
    webhook_event_id: uuid.UUID,
    wa_client: MetaWhatsAppClient | None = None,
    storage: MediaStorage | None = None,
    final_attempt: bool = True,
) -> WebhookEvent:
    """Download media for a queued webhook event before Meta's 5-minute URL TTL expires.

    The row lock + ``processed`` check stop a re-run job from resetting an event that another
    job already finished back to ``ready_for_ai`` (which would process it twice).
    """
    stmt = (
        select(WebhookEvent)
        .where(WebhookEvent.id == webhook_event_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    event = (await db.execute(stmt)).scalar_one_or_none()
    if event is None:
        raise LookupError(f"WebhookEvent not found: {webhook_event_id}")
    if event.processing_status == "processed":
        await db.commit()  # nothing pending; ends the transaction and releases the row lock
        return event

    if not event.media_id:
        event.processing_status = "ready_for_ai"
        await db.commit()
        await db.refresh(event)
        return event

    tenant = (
        await db.execute(select(Tenant).where(Tenant.id == event.tenant_id))
    ).scalar_one_or_none()
    if tenant is None or not tenant.wa_access_token_enc:
        event.processing_status = "failed"
        event.error_message = "Tenant WhatsApp access token is not configured"
        await db.commit()
        await db.refresh(event)
        return event

    client = wa_client or MetaWhatsAppClient()
    media_storage = storage or get_media_storage()

    try:
        access_token = decrypt_secret(tenant.wa_access_token_enc)
        raw_bytes, mime_type = await client.download_media(
            access_token=access_token,
            media_id=event.media_id,
        )
        ext = mimetypes.guess_extension(mime_type.split(";")[0].strip()) or ".bin"
        object_key = f"{tenant.id}/inbound/{event.id}{ext}"
        stored_key = await media_storage.put_bytes(object_key, raw_bytes, mime_type)

        event.media_mime_type = mime_type
        event.media_object_key = stored_key
        event.processing_status = "ready_for_ai"
        event.error_message = None
    except (WhatsAppAPIError, ValueError, OSError) as exc:
        retry = isinstance(exc, WhatsAppAPIError) and exc.transient and not final_attempt
        logger.warning(
            "Failed to download WhatsApp media",
            extra={
                "extra_data": {"event_id": str(event.id), "error": str(exc), "retry": retry}
            },
        )
        event.error_message = str(exc)
        if retry:
            event.processing_status = "queued"
            await db.commit()
            raise MediaDownloadRetry(str(exc)) from exc
        event.processing_status = "media_failed"

    await db.commit()
    await db.refresh(event)
    return event


async def begin_event_attempt(db: AsyncSession, webhook_event_id: uuid.UUID) -> tuple[int, str]:
    """Count a processing run for an unfinished event, committed before the run starts so a
    crash mid-run still counts. Returns (attempts, status); finished events are untouched."""
    row = (
        await db.execute(
            update(WebhookEvent)
            .where(
                WebhookEvent.id == webhook_event_id,
                WebhookEvent.processing_status.in_(UNFINISHED_EVENT_STATUSES),
            )
            .values(attempts=WebhookEvent.attempts + 1)
            .returning(WebhookEvent.attempts, WebhookEvent.processing_status)
        )
    ).one_or_none()
    if row is None:
        status = (
            await db.execute(
                select(WebhookEvent.processing_status).where(WebhookEvent.id == webhook_event_id)
            )
        ).scalar_one_or_none()
        await db.commit()
        if status is None:
            raise LookupError(f"WebhookEvent not found: {webhook_event_id}")
        return 0, status
    await db.commit()
    return int(row[0]), str(row[1])


async def requeue_stuck_webhook_events(
    db: AsyncSession,
    *,
    enqueuer: JobEnqueuer,
    older_than: timedelta,
    limit: int = 500,
) -> int:
    """Re-enqueue events that were accepted but never finished (enqueue failed, worker died).

    Safe to run while the original job is still queued or running: the deterministic job id
    makes ARQ ignore the duplicate, and processing itself is idempotent per event.
    """
    cutoff = datetime.now(UTC) - older_than
    stmt = (
        select(WebhookEvent.id)
        .where(
            WebhookEvent.processing_status.in_(UNFINISHED_EVENT_STATUSES),
            WebhookEvent.updated_at < cutoff,
        )
        .order_by(WebhookEvent.created_at.asc())
        .limit(limit)
    )
    event_ids = list((await db.execute(stmt)).scalars().all())
    requeued = 0
    for event_id in event_ids:
        if await enqueue_webhook_event(enqueuer, event_id):
            requeued += 1
    return requeued
