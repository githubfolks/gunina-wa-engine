import uuid

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.ai_providers import EmbeddingProvider
from app.models.catalog import CatalogItem, StorePolicy


async def search_catalog_items(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    query_text: str | None = None,
    query_embedding: list[float] | None = None,
    limit: int = 5,
) -> list[CatalogItem]:
    """Retrieve active catalog items strictly scoped to tenant_id."""
    if query_embedding is not None:
        distance = CatalogItem.embedding.cosine_distance(query_embedding)
        stmt = (
            select(CatalogItem)
            .where(
                CatalogItem.tenant_id == tenant_id,
                CatalogItem.is_active.is_(True),
                CatalogItem.embedding.is_not(None),
            )
            .order_by(distance)
            .limit(limit)
        )
        return list((await db.execute(stmt)).scalars().all())

    if query_text:
        needle = f"%{query_text.strip()}%"
        stmt = (
            select(CatalogItem)
            .where(
                CatalogItem.tenant_id == tenant_id,
                CatalogItem.is_active.is_(True),
                or_(
                    CatalogItem.sku.ilike(needle),
                    CatalogItem.tally_item_name.ilike(needle),
                ),
            )
            .order_by(CatalogItem.tally_item_name)
            .limit(limit)
        )
        return list((await db.execute(stmt)).scalars().all())

    stmt = (
        select(CatalogItem)
        .where(CatalogItem.tenant_id == tenant_id, CatalogItem.is_active.is_(True))
        .order_by(CatalogItem.tally_item_name)
        .limit(limit)
    )
    return list((await db.execute(stmt)).scalars().all())


async def resolve_catalog_item(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    raw_item_name: str,
    embedding_provider: EmbeddingProvider | None = None,
    max_cosine_distance: float = 0.28,
) -> CatalogItem | None:
    """Resolve an extracted item name to a verified active CatalogItem (BR-01)."""
    cleaned = raw_item_name.strip().lower()
    if not cleaned:
        return None

    # 1. Exact SKU or exact Tally item name match (case-insensitive)
    exact_stmt = select(CatalogItem).where(
        CatalogItem.tenant_id == tenant_id,
        CatalogItem.is_active.is_(True),
        or_(
            func.lower(CatalogItem.sku) == cleaned,
            func.lower(CatalogItem.tally_item_name) == cleaned,
        ),
    )
    exact = (await db.execute(exact_stmt)).scalar_one_or_none()
    if exact is not None:
        return exact

    # 2. Alias match (case-insensitive across tenant's active catalog)
    all_active_stmt = select(CatalogItem).where(
        CatalogItem.tenant_id == tenant_id,
        CatalogItem.is_active.is_(True),
    )
    active_items = list((await db.execute(all_active_stmt)).scalars().all())
    for item in active_items:
        aliases_lower = {a.strip().lower() for a in (item.aliases or [])}
        if cleaned in aliases_lower:
            return item

    # 3. Semantic pgvector cosine similarity search (tenant-scoped)
    if embedding_provider is not None:
        query_vec = await embedding_provider.embed_text(raw_item_name)
        distance_expr = CatalogItem.embedding.cosine_distance(query_vec).label("distance")
        vec_stmt = (
            select(CatalogItem, distance_expr)
            .where(
                CatalogItem.tenant_id == tenant_id,
                CatalogItem.is_active.is_(True),
                CatalogItem.embedding.is_not(None),
            )
            .order_by(distance_expr)
            .limit(1)
        )
        row = (await db.execute(vec_stmt)).first()
        if row is not None:
            candidate, dist = row
            if dist is not None and float(dist) <= max_cosine_distance:
                return candidate

    return None


async def search_store_policies(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    query_embedding: list[float] | None = None,
    limit: int = 3,
) -> list[StorePolicy]:
    """Retrieve verified store policies strictly scoped to tenant_id (BR-01)."""
    if query_embedding is not None:
        distance = StorePolicy.embedding.cosine_distance(query_embedding)
        stmt = (
            select(StorePolicy)
            .where(
                StorePolicy.tenant_id == tenant_id,
                StorePolicy.is_active.is_(True),
                StorePolicy.embedding.is_not(None),
            )
            .order_by(distance)
            .limit(limit)
        )
        return list((await db.execute(stmt)).scalars().all())

    stmt = (
        select(StorePolicy)
        .where(StorePolicy.tenant_id == tenant_id, StorePolicy.is_active.is_(True))
        .order_by(StorePolicy.title)
        .limit(limit)
    )
    return list((await db.execute(stmt)).scalars().all())
