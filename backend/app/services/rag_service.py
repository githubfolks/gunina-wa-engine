import uuid

from sqlalchemy import func, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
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
    """Resolve an extracted item name to a verified active CatalogItem (BR-01).

    Tries, in order: exact SKU, exact Tally item name, alias, then semantic similarity. A step
    only resolves when exactly one item matches; if several items match equally (e.g. two
    stock items sharing a name), the name is treated as unmapped so the customer is asked to
    clarify rather than an arbitrary item being priced.
    """
    cleaned = raw_item_name.strip().lower()
    if not cleaned:
        return None

    active_in_tenant = (CatalogItem.tenant_id == tenant_id, CatalogItem.is_active.is_(True))
    alias = func.unnest(CatalogItem.aliases).column_valued("alias")
    deterministic_matches = (
        func.lower(CatalogItem.sku) == cleaned,
        func.lower(CatalogItem.tally_item_name) == cleaned,
        select(literal(1)).where(func.lower(func.trim(alias)) == cleaned).exists(),
    )
    for condition in deterministic_matches:
        matches = (
            await db.execute(select(CatalogItem).where(*active_in_tenant, condition).limit(2))
        ).scalars().all()
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            return None  # ambiguous at this level; never guess between items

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
    query_embedding: list[float] | None,
    limit: int = 3,
    max_cosine_distance: float | None = None,
) -> list[StorePolicy]:
    """Retrieve verified store policies relevant to the query, strictly scoped to tenant_id.

    Returns nothing rather than an unrelated policy: without a query embedding, or when no
    policy is within ``max_cosine_distance``, the caller escalates to staff (BR-01).
    """
    if query_embedding is None:
        return []
    threshold = (
        get_settings().policy_max_cosine_distance
        if max_cosine_distance is None
        else max_cosine_distance
    )
    distance = StorePolicy.embedding.cosine_distance(query_embedding)
    stmt = (
        select(StorePolicy)
        .where(
            StorePolicy.tenant_id == tenant_id,
            StorePolicy.is_active.is_(True),
            StorePolicy.embedding.is_not(None),
            distance <= threshold,
        )
        .order_by(distance)
        .limit(limit)
    )
    return list((await db.execute(stmt)).scalars().all())
