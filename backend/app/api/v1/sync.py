from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_sync_agent
from app.core.database import get_db
from app.models.tenant import SyncAgent
from app.schemas.sync import (
    InboundCatalogBatchRequest,
    InboundCustomerBatchRequest,
    InboundInvoiceBatchRequest,
    InboundSyncSummary,
    OutboundOrderAckRequest,
    OutboundOrderAckResponse,
    OutboundOrderPayload,
)
from app.schemas.tenant import SyncAgentRead
from app.services.embedding_service import enqueue_embedding_job
from app.services.media_storage import MediaStorage, get_media_storage
from app.services.queue import JobEnqueuer, get_job_enqueuer
from app.services.sync_service import (
    ack_outbound_order,
    fetch_queued_outbound_orders,
    sync_inbound_catalog,
    sync_inbound_customers,
    sync_inbound_invoices,
)

router = APIRouter(prefix="/sync", tags=["sync-agent"])


@router.post("/heartbeat", response_model=SyncAgentRead)
async def sync_heartbeat(
    agent: SyncAgent = Depends(get_current_sync_agent),
    db: AsyncSession = Depends(get_db),
) -> SyncAgentRead:
    agent.last_heartbeat_at = datetime.now(UTC)
    agent.stale_alert_sent_at = None  # back online: re-arm the stale-agent alert
    await db.commit()
    await db.refresh(agent)
    return SyncAgentRead.model_validate(agent)


@router.post("/inbound/catalog", response_model=InboundSyncSummary)
async def inbound_catalog(
    payload: InboundCatalogBatchRequest,
    agent: SyncAgent = Depends(get_current_sync_agent),
    db: AsyncSession = Depends(get_db),
    enqueuer: JobEnqueuer = Depends(get_job_enqueuer),
) -> InboundSyncSummary:
    summary = await sync_inbound_catalog(db, agent=agent, items=payload.items)
    if summary.processed:
        await enqueue_embedding_job(enqueuer, agent.tenant_id)
    return summary


@router.post("/inbound/customers", response_model=InboundSyncSummary)
async def inbound_customers(
    payload: InboundCustomerBatchRequest,
    agent: SyncAgent = Depends(get_current_sync_agent),
    db: AsyncSession = Depends(get_db),
) -> InboundSyncSummary:
    return await sync_inbound_customers(db, agent=agent, customers=payload.customers)


@router.post("/inbound/invoices", response_model=InboundSyncSummary)
async def inbound_invoices(
    payload: InboundInvoiceBatchRequest,
    agent: SyncAgent = Depends(get_current_sync_agent),
    db: AsyncSession = Depends(get_db),
    storage: MediaStorage = Depends(get_media_storage),
) -> InboundSyncSummary:
    return await sync_inbound_invoices(
        db, agent=agent, invoices=payload.invoices, storage=storage
    )


@router.get("/outbound/orders", response_model=list[OutboundOrderPayload])
async def outbound_orders(
    limit: int = Query(default=50, ge=1, le=200),
    agent: SyncAgent = Depends(get_current_sync_agent),
    db: AsyncSession = Depends(get_db),
) -> list[OutboundOrderPayload]:
    return await fetch_queued_outbound_orders(db, agent=agent, limit=limit)


@router.post("/outbound/orders/{order_reference}/ack", response_model=OutboundOrderAckResponse)
async def outbound_order_ack(
    order_reference: str,
    payload: OutboundOrderAckRequest,
    agent: SyncAgent = Depends(get_current_sync_agent),
    db: AsyncSession = Depends(get_db),
) -> OutboundOrderAckResponse:
    order = await ack_outbound_order(
        db, agent=agent, order_reference=order_reference, payload=payload
    )
    return OutboundOrderAckResponse(
        order_reference=order.order_reference,
        order_status=order.status,
        erp_sync_status=order.erp_sync_status,
        tally_voucher_id=order.tally_voucher_id,
    )
