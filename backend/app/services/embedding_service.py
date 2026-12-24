"""Generate pgvector embeddings for catalog items and store policies.

Rows are embedded asynchronously by an ARQ job so syncs and admin edits never wait on the
embedding API. A row needs (re-)embedding whenever its ``embedding`` is NULL: new rows start
NULL, and the catalog sync / policy edits reset it when the embedded text changes.
"""

import asyncio
import logging
import uuid
from dataclasses import dataclass

from sqlalchemy import select, union
from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.ai_providers import AIProviderError, EmbeddingProvider
from app.models.catalog import CatalogItem, StorePolicy
from app.services.queue import JobEnqueuer

logger = logging.getLogger(__name__)

EMBED_CONTENT_JOB = "embed_tenant_content_job"
EMBED_CHUNK_SIZE = 20  # rows embedded concurrently, then committed together
MAX_ROWS_PER_RUN = 500  # bound one job's runtime; the cron sweep picks up the rest


def embed_job_id(tenant_id: uuid.UUID | str) -> str:
    return f"embed-content:{tenant_id}"


def catalog_embedding_text(item: CatalogItem) -> str:
    aliases = ", ".join(a.strip() for a in (item.aliases or []) if a.strip())
    text = f"{item.tally_item_name} (SKU {item.sku}, unit {item.unit})"
    return f"{text}. Also known as: {aliases}" if aliases else text


def policy_embedding_text(policy: StorePolicy) -> str:
    return f"{policy.title}\n{policy.content}"


@dataclass
class EmbeddingRunReport:
    catalog_embedded: int = 0
    policies_embedded: int = 0
    failed: int = 0


async def enqueue_embedding_job(enqueuer: JobEnqueuer, tenant_id: uuid.UUID) -> bool:
    """Best effort: a failure is logged, and the cron sweep embeds the rows later."""
    try:
        await enqueuer.enqueue(EMBED_CONTENT_JOB, str(tenant_id), _job_id=embed_job_id(tenant_id))
        return True
    except Exception as exc:
        logger.warning(
            "Failed to enqueue embedding job; sweep will retry",
            extra={"extra_data": {"tenant_id": str(tenant_id), "error": str(exc)}},
        )
        return False


async def tenants_with_pending_embeddings(db: AsyncSession) -> list[uuid.UUID]:
    stmt = union(
        select(CatalogItem.tenant_id).where(
            CatalogItem.is_active.is_(True), CatalogItem.embedding.is_(None)
        ),
        select(StorePolicy.tenant_id).where(
            StorePolicy.is_active.is_(True), StorePolicy.embedding.is_(None)
        ),
    )
    return list((await db.execute(stmt)).scalars().all())


async def _embed_rows(
    db: AsyncSession,
    rows: list[CatalogItem] | list[StorePolicy],
    texts: list[str],
    provider: EmbeddingProvider,
) -> tuple[int, int]:
    """Embed rows chunk by chunk, committing each chunk. Stops early on a transient
    provider error so the next run retries instead of hammering a failing API."""
    embedded = failed = 0
    for start in range(0, len(rows), EMBED_CHUNK_SIZE):
        chunk = list(zip(rows[start : start + EMBED_CHUNK_SIZE],
                         texts[start : start + EMBED_CHUNK_SIZE], strict=True))
        results = await asyncio.gather(
            *(provider.embed_text(text) for _, text in chunk), return_exceptions=True
        )
        stop = False
        for (row, _), result in zip(chunk, results, strict=True):
            if isinstance(result, BaseException):
                failed += 1
                logger.warning(
                    "Embedding failed",
                    extra={"extra_data": {"row_id": str(row.id), "error": str(result)}},
                )
                if not isinstance(result, AIProviderError) or result.transient:
                    stop = True
                continue
            row.embedding = result
            embedded += 1
        await db.commit()
        if stop:
            break
    return embedded, failed


async def embed_pending_content(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    provider: EmbeddingProvider,
    max_rows: int = MAX_ROWS_PER_RUN,
) -> EmbeddingRunReport:
    report = EmbeddingRunReport()

    items = list(
        (
            await db.execute(
                select(CatalogItem)
                .where(
                    CatalogItem.tenant_id == tenant_id,
                    CatalogItem.is_active.is_(True),
                    CatalogItem.embedding.is_(None),
                )
                .order_by(CatalogItem.created_at)
                .limit(max_rows)
            )
        ).scalars().all()
    )
    report.catalog_embedded, failed = await _embed_rows(
        db, items, [catalog_embedding_text(i) for i in items], provider
    )
    report.failed += failed

    remaining = max_rows - len(items)
    if remaining > 0:
        policies = list(
            (
                await db.execute(
                    select(StorePolicy)
                    .where(
                        StorePolicy.tenant_id == tenant_id,
                        StorePolicy.is_active.is_(True),
                        StorePolicy.embedding.is_(None),
                    )
                    .order_by(StorePolicy.created_at)
                    .limit(remaining)
                )
            ).scalars().all()
        )
        report.policies_embedded, failed = await _embed_rows(
            db, policies, [policy_embedding_text(p) for p in policies], provider
        )
        report.failed += failed
    return report
