import base64
import binascii
import uuid
from datetime import UTC, datetime

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.phone import normalize_phone
from app.models.audit import AuditLog, SyncDirection, SyncLog
from app.models.catalog import CatalogItem, Customer
from app.models.order import ErpSyncStatus, Invoice, Order, OrderItem, OrderStatus
from app.models.tenant import SyncAgent
from app.schemas.sync import (
    InboundCatalogItemPayload,
    InboundCustomerPayload,
    InboundInvoicePayload,
    InboundSyncSummary,
    OutboundOrderAckRequest,
    OutboundOrderItemPayload,
    OutboundOrderPayload,
)
from app.services.media_storage import MediaStorage, get_media_storage

# Orders that are approved and live. Fulfilment (packed/dispatched/...) can run ahead of the
# TallyPrime write-back, so the outbound queue is driven by erp_sync_status, not order status.
WRITEBACK_ELIGIBLE_STATUSES = (
    OrderStatus.CONFIRMED.value,
    OrderStatus.PACKED.value,
    OrderStatus.DISPATCHED.value,
    OrderStatus.DELIVERED.value,
)
WRITEBACK_BLOCKED_STATUSES = frozenset(
    {
        OrderStatus.DRAFT.value,
        OrderStatus.PENDING_APPROVAL.value,
        OrderStatus.REJECTED.value,
        OrderStatus.CANCELLED.value,
    }
)


async def sync_inbound_catalog(
    db: AsyncSession,
    *,
    agent: SyncAgent,
    items: list[InboundCatalogItemPayload],
) -> InboundSyncSummary:
    started = datetime.now(UTC)
    processed = 0
    for item in items:
        stmt = (
            pg_insert(CatalogItem)
            .values(
                id=uuid.uuid4(),
                tenant_id=agent.tenant_id,
                sku=item.sku.strip(),
                tally_item_guid=item.tally_item_guid,
                tally_item_name=item.tally_item_name.strip(),
                aliases=item.aliases,
                unit=item.unit.strip(),
                base_price=item.base_price,
                gst_rate=item.gst_rate,
                stock_qty=item.stock_qty,
                is_active=item.is_active,
            )
            .on_conflict_do_update(
                constraint="uq_catalog_items_tenant_sku",
                set_={
                    "tally_item_guid": item.tally_item_guid,
                    "tally_item_name": item.tally_item_name.strip(),
                    "aliases": item.aliases,
                    "unit": item.unit.strip(),
                    "base_price": item.base_price,
                    "gst_rate": item.gst_rate,
                    "stock_qty": item.stock_qty,
                    "is_active": item.is_active,
                    "updated_at": datetime.now(UTC),
                },
            )
        )
        await db.execute(stmt)
        processed += 1

    now = datetime.now(UTC)
    agent.last_inbound_sync_at = now
    db.add(
        SyncLog(
            tenant_id=agent.tenant_id,
            agent_id=agent.id,
            direction=SyncDirection.INBOUND.value,
            records_processed=processed,
            records_failed=0,
            status="success",
            started_at=started,
            finished_at=now,
        )
    )
    await db.commit()
    return InboundSyncSummary(processed=processed, failed=0)


async def sync_inbound_customers(
    db: AsyncSession,
    *,
    agent: SyncAgent,
    customers: list[InboundCustomerPayload],
) -> InboundSyncSummary:
    started = datetime.now(UTC)
    now = datetime.now(UTC)
    processed = 0
    failed = 0
    errors: list[str] = []

    for cust in customers:
        phone = normalize_phone(cust.whatsapp_phone)
        if len(phone) < 8:
            failed += 1
            errors.append(f"Invalid phone for customer {cust.name.strip()}")
            continue
        stmt = (
            pg_insert(Customer)
            .values(
                id=uuid.uuid4(),
                tenant_id=agent.tenant_id,
                whatsapp_phone=phone,
                name=cust.name.strip(),
                tally_ledger_guid=cust.tally_ledger_guid,
                tally_ledger_name=cust.tally_ledger_name or cust.name.strip(),
                credit_limit=cust.credit_limit,
                ledger_balance=cust.ledger_balance,
                last_synced_at=now,
            )
            .on_conflict_do_update(
                constraint="uq_customers_tenant_wa_phone",
                set_={
                    "name": cust.name.strip(),
                    "tally_ledger_guid": cust.tally_ledger_guid,
                    "tally_ledger_name": cust.tally_ledger_name or cust.name.strip(),
                    "credit_limit": cust.credit_limit,
                    "ledger_balance": cust.ledger_balance,
                    "last_synced_at": now,
                    "updated_at": now,
                },
            )
        )
        await db.execute(stmt)
        processed += 1

    agent.last_inbound_sync_at = now
    db.add(
        SyncLog(
            tenant_id=agent.tenant_id,
            agent_id=agent.id,
            direction=SyncDirection.INBOUND.value,
            records_processed=processed,
            records_failed=failed,
            status="partial" if failed and processed else ("failed" if failed else "success"),
            error_summary="; ".join(errors) if errors else None,
            started_at=started,
            finished_at=now,
        )
    )
    await db.commit()
    return InboundSyncSummary(processed=processed, failed=failed, errors=errors)


async def sync_inbound_invoices(
    db: AsyncSession,
    *,
    agent: SyncAgent,
    invoices: list[InboundInvoicePayload],
    storage: MediaStorage | None = None,
) -> InboundSyncSummary:
    started = datetime.now(UTC)
    media_storage = storage or get_media_storage()
    processed = 0
    failed = 0
    errors: list[str] = []

    for inv in invoices:
        customer = (
            await db.execute(
                select(Customer).where(
                    Customer.tenant_id == agent.tenant_id,
                    Customer.whatsapp_phone == normalize_phone(inv.customer_whatsapp_phone),
                )
            )
        ).scalar_one_or_none()
        if customer is None:
            failed += 1
            errors.append(f"Customer not found for voucher {inv.tally_voucher_no}")
            continue

        order_id: uuid.UUID | None = None
        if inv.order_reference:
            order_id = (
                await db.execute(
                    select(Order.id).where(
                        Order.tenant_id == agent.tenant_id,
                        Order.order_reference == inv.order_reference,
                    )
                )
            ).scalar_one_or_none()

        try:
            pdf_bytes = base64.b64decode(inv.pdf_base64, validate=True)
        except (binascii.Error, ValueError):
            failed += 1
            errors.append(f"Invalid base64 PDF for voucher {inv.tally_voucher_no}")
            continue

        safe_voucher = inv.tally_voucher_no.replace("/", "_").replace("..", "_")
        key = f"{agent.tenant_id}/invoices/{safe_voucher}.pdf"
        stored_key = await media_storage.put_bytes(key, pdf_bytes, "application/pdf")

        db.add(
            Invoice(
                tenant_id=agent.tenant_id,
                customer_id=customer.id,
                order_id=order_id,
                tally_voucher_no=inv.tally_voucher_no.strip(),
                invoice_date=inv.invoice_date,
                amount=inv.amount,
                pdf_object_key=stored_key,
            )
        )
        processed += 1

    now = datetime.now(UTC)
    agent.last_inbound_sync_at = now
    db.add(
        SyncLog(
            tenant_id=agent.tenant_id,
            agent_id=agent.id,
            direction=SyncDirection.INBOUND.value,
            records_processed=processed,
            records_failed=failed,
            status="partial" if failed and processed else ("failed" if failed else "success"),
            error_summary="; ".join(errors) if errors else None,
            started_at=started,
            finished_at=now,
        )
    )
    await db.commit()
    return InboundSyncSummary(processed=processed, failed=failed, errors=errors)


async def fetch_queued_outbound_orders(
    db: AsyncSession,
    *,
    agent: SyncAgent,
    limit: int = 50,
) -> list[OutboundOrderPayload]:
    """Return approved orders queued for TallyPrime write-back (never pending_approval)."""
    stmt = (
        select(Order, Customer)
        .join(Customer, Customer.id == Order.customer_id)
        .where(
            Order.tenant_id == agent.tenant_id,
            Order.status.in_(WRITEBACK_ELIGIBLE_STATUSES),
            Order.erp_sync_status == ErpSyncStatus.QUEUED.value,
        )
        .order_by(Order.created_at.asc())
        .limit(limit)
    )
    rows = (await db.execute(stmt)).all()
    if not rows:
        return []

    results: list[OutboundOrderPayload] = []
    for order, customer in rows:
        items_stmt = (
            select(OrderItem, CatalogItem.sku)
            .join(CatalogItem, CatalogItem.id == OrderItem.catalog_item_id)
            .where(OrderItem.order_id == order.id, OrderItem.tenant_id == agent.tenant_id)
        )
        item_rows = (await db.execute(items_stmt)).all()
        results.append(
            OutboundOrderPayload(
                order_id=order.id,
                order_reference=order.order_reference,
                order_date=order.created_at,
                customer_name=customer.name,
                tally_ledger_name=customer.tally_ledger_name or customer.name,
                tally_ledger_guid=customer.tally_ledger_guid,
                total_amount=order.total_amount,
                items=[
                    OutboundOrderItemPayload(
                        sku=sku,
                        tally_item_name=oi.item_name_snapshot,
                        quantity=oi.quantity,
                        unit=oi.unit,
                        unit_price=oi.unit_price,
                        line_total=oi.line_total,
                    )
                    for oi, sku in item_rows
                ],
            )
        )
    return results


async def ack_outbound_order(
    db: AsyncSession,
    *,
    agent: SyncAgent,
    order_reference: str,
    payload: OutboundOrderAckRequest,
) -> Order:
    """Idempotently record TallyPrime Sales Order write-back result."""
    stmt = select(Order).where(
        Order.tenant_id == agent.tenant_id,
        Order.order_reference == order_reference,
    )
    order = (await db.execute(stmt)).scalar_one_or_none()
    if order is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found")

    if order.status in WRITEBACK_BLOCKED_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Orders in status {order.status} cannot be written back to TallyPrime",
        )

    if order.erp_sync_status == ErpSyncStatus.SYNCED.value:
        if payload.status == "failed":
            # A stale failure report must never overwrite a recorded successful write-back.
            return order
        if payload.tally_voucher_id and order.tally_voucher_id != payload.tally_voucher_id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Order is already synced with a different TallyPrime voucher",
            )
        return order  # idempotent replay

    now = datetime.now(UTC)
    before = {"status": order.status, "erp_sync_status": order.erp_sync_status}

    if payload.status == "synced":
        if not payload.tally_voucher_id:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="tally_voucher_id is required when status is synced",
            )
        order.erp_sync_status = ErpSyncStatus.SYNCED.value
        if order.status == OrderStatus.CONFIRMED.value:
            # Don't move an order that is already packed/dispatched back to synced_to_tally.
            order.status = OrderStatus.SYNCED_TO_TALLY.value
        order.tally_voucher_id = payload.tally_voucher_id.strip()
        sync_status = "success"
        records_ok, records_fail = 1, 0
    else:
        order.erp_sync_status = ErpSyncStatus.FAILED.value
        sync_status = "failed"
        records_ok, records_fail = 0, 1

    agent.last_outbound_sync_at = now
    db.add(
        SyncLog(
            tenant_id=agent.tenant_id,
            agent_id=agent.id,
            direction=SyncDirection.OUTBOUND.value,
            records_processed=records_ok,
            records_failed=records_fail,
            status=sync_status,
            error_summary=payload.error_message,
            started_at=now,
            finished_at=now,
        )
    )
    db.add(
        AuditLog(
            tenant_id=agent.tenant_id,
            actor_type="sync_agent",
            actor_id=str(agent.id),
            action=f"order.tally_writeback_{payload.status}",
            entity_type="order",
            entity_id=str(order.id),
            before_state=before,
            after_state={
                "status": order.status,
                "erp_sync_status": order.erp_sync_status,
                "tally_voucher_id": order.tally_voucher_id,
            },
        )
    )
    await db.commit()
    await db.refresh(order)
    return order
