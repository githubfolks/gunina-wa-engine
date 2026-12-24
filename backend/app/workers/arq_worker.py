import logging
import uuid
from datetime import timedelta
from typing import Any

from arq import Retry, cron, func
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
from app.services.ai_orchestrator import is_retryable_ai_error, process_ready_webhook_event
from app.services.auth_service import purge_expired_refresh_tokens
from app.services.embedding_service import (
    embed_pending_content,
    enqueue_embedding_job,
    tenants_with_pending_embeddings,
)
from app.services.notification_service import alert_stale_sync_agents
from app.services.push_service import get_push_provider
from app.services.whatsapp_service import (
    fetch_and_store_event_media,
    requeue_stuck_webhook_events,
)

logger = logging.getLogger(__name__)

# Attempts for transient AI provider failures (timeouts, 429, 5xx) before giving up and
# sending the customer the fallback reply. Backoff: 30s, 60s.
AI_MAX_ATTEMPTS = 3
AI_RETRY_BASE_SECONDS = 30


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

        attempt = int(ctx.get("job_try") or 1)
        try:
            outcome = await process_ready_webhook_event(
                db,
                webhook_event_id=event_uuid,
                stt_provider=SarvamSTTAdapter(),
                extraction_provider=GeminiExtractionAdapter(),
                embedding_provider=GeminiEmbeddingAdapter(),
                wa_client=MetaWhatsAppClient(),
                final_attempt=attempt >= AI_MAX_ATTEMPTS,
                push_provider=get_push_provider(),
            )
        except Exception as exc:
            if is_retryable_ai_error(exc) and attempt < AI_MAX_ATTEMPTS:
                raise Retry(defer=AI_RETRY_BASE_SECONDS * attempt) from exc
            raise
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


async def embed_tenant_content_job(ctx: dict[str, Any], tenant_id: str) -> dict[str, int]:
    """Embed a tenant's catalog items and store policies that have no embedding yet."""
    async with AsyncSessionLocal() as db:
        report = await embed_pending_content(
            db, tenant_id=uuid.UUID(tenant_id), provider=GeminiEmbeddingAdapter()
        )
    return {
        "catalog_embedded": report.catalog_embedded,
        "policies_embedded": report.policies_embedded,
        "failed": report.failed,
    }


async def sweep_pending_embeddings(ctx: dict[str, Any]) -> int:
    """Cron: enqueue embedding jobs for tenants with rows still missing embeddings."""
    async with AsyncSessionLocal() as db:
        tenant_ids = await tenants_with_pending_embeddings(db)
    enqueuer = _RedisContextEnqueuer(ctx["redis"])
    for tenant_id in tenant_ids:
        await enqueue_embedding_job(enqueuer, tenant_id)
    return len(tenant_ids)


async def alert_stale_sync_agents_job(ctx: dict[str, Any]) -> int:
    """Cron: push admins once when a tenant's Tally sync agent stops heartbeating."""
    settings = get_settings()
    async with AsyncSessionLocal() as db:
        return await alert_stale_sync_agents(
            db,
            get_push_provider(),
            stale_after=timedelta(minutes=settings.stale_agent_alert_minutes),
        )


async def purge_expired_refresh_tokens_job(ctx: dict[str, Any]) -> int:
    async with AsyncSessionLocal() as db:
        return await purge_expired_refresh_tokens(db, older_than=timedelta(days=1))


class WorkerSettings:
    functions = [
        ping_job,
        func(process_inbound_whatsapp_event, max_tries=AI_MAX_ATTEMPTS),
        embed_tenant_content_job,
    ]
    cron_jobs = [
        cron(sweep_stuck_webhook_events, second=0),  # every minute
        cron(sweep_pending_embeddings, minute=set(range(0, 60, 10)), second=30),
        cron(alert_stale_sync_agents_job, minute=set(range(0, 60, 5)), second=15),
        cron(purge_expired_refresh_tokens_job, hour=3, minute=0, second=45),
    ]
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = RedisSettings.from_dsn(get_settings().redis_url)
