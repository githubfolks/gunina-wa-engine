import logging
import uuid
from typing import Any

from arq.connections import RedisSettings

from app.core.config import get_settings
from app.core.database import AsyncSessionLocal
from app.core.logging import configure_logging
from app.integrations.ai_providers import (
    GeminiEmbeddingAdapter,
    GeminiExtractionAdapter,
    SarvamSTTAdapter,
)
from app.integrations.whatsapp_client import MetaWhatsAppClient
from app.services.ai_orchestrator import process_ready_webhook_event
from app.services.whatsapp_service import fetch_and_store_event_media

logger = logging.getLogger(__name__)


async def startup(ctx: dict[str, Any]) -> None:
    settings = get_settings()
    configure_logging(settings.log_level)
    logger.info("ARQ worker started")


async def shutdown(ctx: dict[str, Any]) -> None:
    logger.info("ARQ worker shutting down")


async def ping_job(ctx: dict[str, Any]) -> str:
    return "pong"


async def process_inbound_whatsapp_event(ctx: dict[str, Any], webhook_event_id: str) -> str:
    """Layer 1 -> Layer 2 pipeline: fetch media, then run AI brain & order engine."""
    event_uuid = uuid.UUID(webhook_event_id)
    async with AsyncSessionLocal() as db:
        event = await fetch_and_store_event_media(db, webhook_event_id=event_uuid)
        if event.processing_status != "ready_for_ai":
            return event.processing_status

        outcome = await process_ready_webhook_event(
            db,
            webhook_event_id=event_uuid,
            stt_provider=SarvamSTTAdapter(),
            extraction_provider=GeminiExtractionAdapter(),
            embedding_provider=GeminiEmbeddingAdapter(),
            wa_client=MetaWhatsAppClient(),
        )
        return outcome.conversation_state


class WorkerSettings:
    functions = [ping_job, process_inbound_whatsapp_event]
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = RedisSettings.from_dsn(get_settings().redis_url)
