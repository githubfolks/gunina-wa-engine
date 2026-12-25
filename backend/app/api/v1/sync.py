from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_sync_agent
from app.core.database import get_db
from app.integrations.whatsapp_client import MetaWhatsAppClient, get_whatsapp_client
from app.models.tenant import SyncAgent
from app.schemas.sync import (
    InboundCatalogBatchRequest,
    InboundCatalogCompleteRequest,
    InboundCustomerBatchRequest,
    InboundCustomersCompleteRequest,
    InboundInvoiceBatchRequest,
    InboundInvoicesCompleteRequest,
    InboundSyncSummary,
    OutboundOrderAckRequest,
    OutboundOrderAckResponse,
    OutboundOrderPayload,
)
from app.schemas.tenant import SyncAgentRead
from app.services.embedding_service import enqueue_embedding_job
from app.services.media_storage import MediaStorage, get_media_storage
from app.services.queue import JobEnqueuer, get_job_enqueuer
from app.services.registration_service import announce_outcomes
from app.services.sync_service import (
    ack_outbound_order,
    cancel_missing_invoices,
    deactivate_missing_catalog,
    deactivate_missing_customers,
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
    wa_client: MetaWhatsAppClient = Depends(get_whatsapp_client),
) -> InboundSyncSummary:
    summary = await sync_inbound_customers(db, agent=agent, customers=payload.customers)
    # Shops whose registration this sync completed are told they can order.
    await announce_outcomes(db, tenant_id=agent.tenant_id, wa_client=wa_client)
    return summary


@router.post("/inbound/catalog/complete", response_model=InboundSyncSummary)
async def inbound_catalog_complete(
    payload: InboundCatalogCompleteRequest,
    agent: SyncAgent = Depends(get_current_sync_agent),
    db: AsyncSession = Depends(get_db),
) -> InboundSyncSummary:
    """Every SKU in Tally now: active items not listed are deactivated (processed = count)."""
    return await deactivate_missing_catalog(db, agent=agent, skus=payload.skus)


@router.post("/inbound/customers/complete", response_model=InboundSyncSummary)
async def inbound_customers_complete(
    payload: InboundCustomersCompleteRequest,
    agent: SyncAgent = Depends(get_current_sync_agent),
    db: AsyncSession = Depends(get_db),
) -> InboundSyncSummary:
    """Every debtor ledger in Tally now: active customers not listed are deactivated."""
    return await deactivate_missing_customers(
        db, agent=agent, guids=payload.tally_ledger_guids, phones=payload.whatsapp_phones
    )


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


@router.post("/inbound/invoices/complete", response_model=InboundSyncSummary)
async def inbound_invoices_complete(
    payload: InboundInvoicesCompleteRequest,
    agent: SyncAgent = Depends(get_current_sync_agent),
    db: AsyncSession = Depends(get_db),
) -> InboundSyncSummary:
    """Every invoice Tally has in the agent's date window: stored ones not listed are marked
    cancelled (processed = count)."""
    return await cancel_missing_invoices(
        db, agent=agent, from_date=payload.from_date, to_date=payload.to_date,
        vouchers=[(v.tally_voucher_no, v.tally_voucher_guid) for v in payload.vouchers],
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
