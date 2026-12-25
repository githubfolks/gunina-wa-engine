import logging
import uuid
from datetime import timedelta
from typing import Any

from arq import Retry, cron, func
from arq.connections import RedisSettings

from app.core.config import get_settings
from app.core.database import AsyncSessionLocal
from app.core.logging import configure_logging
from app.core.monitoring import init_monitoring
from app.integrations.ai_providers import (
    AIProviderError,
    GeminiEmbeddingAdapter,
    GeminiExtractionAdapter,
    SarvamSTTAdapter,
)
from app.integrations.whatsapp_client import MetaWhatsAppClient
from app.services.ai_orchestrator import (
    AI_FAILURE_REPLY,
    fail_event,
    is_retryable_ai_error,
    process_ready_webhook_event,
)
from app.services.auth_service import purge_expired_refresh_tokens
from app.services.embedding_service import (
    embed_pending_content,
    enqueue_embedding_job,
    tenants_with_pending_embeddings,
)
from app.services.notification_service import alert_stale_sync_agents, check_push_receipts
from app.services.push_service import get_push_provider, get_receipt_provider
from app.services.whatsapp_service import (
    MEDIA_FAILURE_REPLY,
    MediaDownloadRetry,
    begin_event_attempt,
    fetch_and_store_event_media,
    requeue_stuck_webhook_events,
)

logger = logging.getLogger(__name__)

# Attempts for transient AI provider failures (timeouts, 429, 5xx) before giving up and
# sending the customer the fallback reply. Counted per message across worker runs.
AI_MAX_ATTEMPTS = 3
RETRY_BASE_SECONDS = 30
RETRY_MAX_SECONDS = 600


def retry_delay(attempts: int) -> int:
    return min(RETRY_BASE_SECONDS * attempts, RETRY_MAX_SECONDS)


async def startup(ctx: dict[str, Any]) -> None:
    settings = get_settings()
    configure_logging(settings.log_level)
    init_monitoring("worker")
    logger.info("ARQ worker started")


async def shutdown(ctx: dict[str, Any]) -> None:
    logger.info("ARQ worker shutting down")


async def ping_job(ctx: dict[str, Any]) -> str:
    return "pong"


async def process_inbound_whatsapp_event(ctx: dict[str, Any], webhook_event_id: str) -> str:
    """Layer 1 -> Layer 2 pipeline: fetch media, then run AI brain & order engine.

    Every run is counted on the event. Transient failures are retried with backoff; once
    ``max_event_attempts`` runs are used up (whatever the cause, even crashes), the message
    is marked failed, the customer gets a reply and staff get an escalation task.
    """
    event_uuid = uuid.UUID(webhook_event_id)
    max_attempts = get_settings().max_event_attempts
    wa_client = MetaWhatsAppClient()
    push_provider = get_push_provider()
    async with AsyncSessionLocal() as db:
        attempts, status = await begin_event_attempt(db, event_uuid)
        if attempts == 0:
            return status  # already finished (processed or failed): never re-process
        if attempts > max_attempts:
            await fail_event(
                db, webhook_event_id=event_uuid, status="failed",
                error=f"Gave up after {max_attempts} processing attempts",
                reply_text=AI_FAILURE_REPLY, wa_client=wa_client, push_provider=push_provider,
            )
            return "failed"
        final = attempts >= max_attempts

        try:
            event = await fetch_and_store_event_media(
                db, webhook_event_id=event_uuid, wa_client=wa_client, final_attempt=final
            )
        except MediaDownloadRetry as exc:
            raise Retry(defer=retry_delay(attempts)) from exc
        if event.processing_status == "media_failed":
            await fail_event(
                db, webhook_event_id=event_uuid, status="media_failed",
                error=event.error_message or "Media download failed",
                reply_text=MEDIA_FAILURE_REPLY, wa_client=wa_client,
                push_provider=push_provider,
            )
            return "media_failed"
        if event.processing_status != "ready_for_ai":
            return event.processing_status

        ai_final = final or attempts >= AI_MAX_ATTEMPTS
        try:
            outcome = await process_ready_webhook_event(
                db,
                webhook_event_id=event_uuid,
                stt_provider=SarvamSTTAdapter(),
                extraction_provider=GeminiExtractionAdapter(),
                embedding_provider=GeminiEmbeddingAdapter(),
                wa_client=wa_client,
                final_attempt=ai_final,
                push_provider=push_provider,
            )
        except (AIProviderError, FileNotFoundError, ValueError) as exc:
            # Already recorded on the event (and the customer told, if final).
            if is_retryable_ai_error(exc) and not ai_final:
                raise Retry(defer=retry_delay(attempts)) from exc
            raise
        except Exception as exc:
            # Unexpected (bug, database hiccup): retry with backoff, then give up visibly.
            logger.exception("Unexpected error processing webhook event %s", event_uuid)
            if final:
                await fail_event(
                    db, webhook_event_id=event_uuid, status="failed", error=repr(exc),
                    reply_text=AI_FAILURE_REPLY, wa_client=wa_client,
                    push_provider=push_provider,
                )
                return "failed"
            await db.rollback()
            raise Retry(defer=retry_delay(attempts)) from exc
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


async def check_push_receipts_job(ctx: dict[str, Any]) -> int:
    """Cron: remove device tokens that Expo's push receipts report as no longer registered."""
    async with AsyncSessionLocal() as db:
        return await check_push_receipts(db, get_receipt_provider())


async def purge_expired_refresh_tokens_job(ctx: dict[str, Any]) -> int:
    async with AsyncSessionLocal() as db:
        return await purge_expired_refresh_tokens(db, older_than=timedelta(days=1))


class WorkerSettings:
    functions = [
        ping_job,
        # Our own attempt counter decides when to give up; this only bounds ARQ retries.
        func(process_inbound_whatsapp_event, max_tries=get_settings().max_event_attempts + 1),
        embed_tenant_content_job,
    ]
    cron_jobs = [
        cron(sweep_stuck_webhook_events, second=0),  # every minute
        cron(sweep_pending_embeddings, minute=set(range(0, 60, 10)), second=30),
        cron(alert_stale_sync_agents_job, minute=set(range(0, 60, 5)), second=15),
        cron(check_push_receipts_job, minute={5, 20, 35, 50}, second=40),
        cron(purge_expired_refresh_tokens_job, hour=3, minute=0, second=45),
    ]
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = RedisSettings.from_dsn(get_settings().redis_url)
