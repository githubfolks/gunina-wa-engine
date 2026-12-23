import hashlib
import logging
import mimetypes
import uuid
from typing import Any

from sqlalchemy import select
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


def extract_inbound_messages(payload: dict[str, Any]) -> tuple[list[NormalizedInboundMessage], int]:
    """Parse Meta WhatsApp Cloud API webhook payload into normalized inbound messages."""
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

            for msg in value.get("messages") or []:
                if not isinstance(msg, dict):
                    ignored += 1
                    continue

                msg_id = msg.get("id")
                sender = msg.get("from")
                msg_type = msg.get("type")

                if not msg_id or not sender or msg_type not in SUPPORTED_MESSAGE_TYPES:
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
    messages, ignored = extract_inbound_messages(payload)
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

    for event_id in accepted_ids:
        await enqueuer.enqueue("process_inbound_whatsapp_event", str(event_id))

    return WebhookAckResponse(
        status="accepted",
        accepted=len(accepted_ids),
        duplicates=duplicates,
        ignored=ignored,
    )


async def fetch_and_store_event_media(
    db: AsyncSession,
    *,
    webhook_event_id: uuid.UUID,
    wa_client: MetaWhatsAppClient | None = None,
    storage: MediaStorage | None = None,
) -> WebhookEvent:
    """Download media for a queued webhook event before Meta's 5-minute URL TTL expires."""
    stmt = select(WebhookEvent).where(WebhookEvent.id == webhook_event_id)
    event = (await db.execute(stmt)).scalar_one_or_none()
    if event is None:
        raise LookupError(f"WebhookEvent not found: {webhook_event_id}")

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
        logger.warning(
            "Failed to download WhatsApp media",
            extra={"extra_data": {"event_id": str(event.id), "error": str(exc)}},
        )
        event.processing_status = "media_failed"
        event.error_message = str(exc)

    await db.commit()
    await db.refresh(event)
    return event
