import logging
import uuid
from datetime import timedelta
from typing import Any

from arq import cron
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
from app.services.whatsapp_service import (
    fetch_and_store_event_media,
    requeue_stuck_webhook_events,
)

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
        # Already-processed events return "processed" here, so re-runs never re-process.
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


class _RedisContextEnqueuer:
    """JobEnqueuer backed by the worker's own ARQ redis pool."""

    def __init__(self, redis: Any) -> None:
        self._redis = redis

    async def enqueue(self, function_name: str, *args: Any, **kwargs: Any) -> str | None:
        job = await self._redis.enqueue_job(function_name, *args, **kwargs)
        return job.job_id if job else None


async def sweep_stuck_webhook_events(ctx: dict[str, Any]) -> int:
    """Cron: re-enqueue webhook events stranded by a failed enqueue or a crashed worker."""
    settings = get_settings()
    async with AsyncSessionLocal() as db:
        requeued = await requeue_stuck_webhook_events(
            db,
            enqueuer=_RedisContextEnqueuer(ctx["redis"]),
            older_than=timedelta(minutes=settings.stuck_webhook_event_minutes),
        )
    if requeued:
        logger.warning("Re-enqueued %s stuck webhook events", requeued)
    return requeued


class WorkerSettings:
    functions = [ping_job, process_inbound_whatsapp_event]
    cron_jobs = [cron(sweep_stuck_webhook_events, second=0)]  # every minute
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = RedisSettings.from_dsn(get_settings().redis_url)
