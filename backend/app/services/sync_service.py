import base64
import binascii
import hashlib
import re
import uuid
from datetime import UTC, datetime

from fastapi import HTTPException, status
from sqlalchemy import and_, case, null, select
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
        name = item.tally_item_name.strip()
        unit = item.unit.strip()
        sku = item.sku.strip()
        # Keep the embedding only if the text it was built from is unchanged; otherwise
        # clear it so the embedding job regenerates it.
        embedding_still_valid = and_(
            CatalogItem.tally_item_name == name,
            CatalogItem.aliases == item.aliases,
            CatalogItem.unit == unit,
            CatalogItem.sku == sku,
        )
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
                    "embedding": case(
                        (embedding_still_valid, CatalogItem.embedding), else_=null()
                    ),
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
        name = cust.name.strip()
        phone = normalize_phone(cust.whatsapp_phone)
        if len(phone) < 8:
            failed += 1
            errors.append(f"Invalid phone for customer {name}")
            continue
        guid = (cust.tally_ledger_guid or "").strip() or None
        ledger_name = cust.tally_ledger_name or name

        # A Tally ledger is identified by its GUID, so a changed mobile number updates the
        # same customer. Falls back to the phone for ledgers without a GUID.
        by_guid = None
        if guid:
            by_guid = (
                await db.execute(
                    select(Customer)
                    .where(
                        Customer.tenant_id == agent.tenant_id,
                        Customer.tally_ledger_guid == guid,
                    )
                    .order_by(Customer.last_synced_at.desc().nulls_last())
                    .limit(1)
                )
            ).scalar_one_or_none()
        by_phone = (
            await db.execute(
                select(Customer).where(
                    Customer.tenant_id == agent.tenant_id, Customer.whatsapp_phone == phone
                )
            )
        ).scalar_one_or_none()

        owner = by_phone
        if by_guid is not None and by_phone is not None and by_phone.id != by_guid.id:
            owner = None  # phone held by a different customer
        elif by_guid is None and by_phone is not None:
            other_guid = by_phone.tally_ledger_guid
            if guid and other_guid and other_guid != guid:
                owner = None  # another ledger already uses this mobile
        if by_phone is not None and owner is None:
            # Never merge two ledgers: their balances and limits would overwrite each other.
            failed += 1
            errors.append(
                f"Mobile {phone} of ledger '{ledger_name}' is already used by ledger "
                f"'{by_phone.tally_ledger_name or by_phone.name}'"
            )
            continue

        customer = by_guid or by_phone
        if customer is None:
            customer = Customer(id=uuid.uuid4(), tenant_id=agent.tenant_id)
            db.add(customer)
        customer.whatsapp_phone = phone
        customer.name = name
        customer.tally_ledger_guid = guid or customer.tally_ledger_guid
        customer.tally_ledger_name = ledger_name
        customer.credit_limit = cust.credit_limit
        customer.ledger_balance = cust.ledger_balance
        customer.last_synced_at = now
        await db.flush()  # later rows in this batch must see this one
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


_UNSAFE_KEY_CHARS = re.compile(r"[^A-Za-z0-9._-]+")


def invoice_pdf_key(tenant_id: uuid.UUID, voucher_no: str) -> str:
    """Storage key for an invoice PDF. The readable part is sanitized (so ``A/1`` and ``A_1``
    look alike); the hash of the exact voucher number keeps their files distinct."""
    readable = _UNSAFE_KEY_CHARS.sub("_", voucher_no).strip("._")[:80] or "invoice"
    digest = hashlib.sha256(voucher_no.encode("utf-8")).hexdigest()[:12]
    return f"{tenant_id}/invoices/{readable}-{digest}.pdf"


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

        if not pdf_bytes.startswith(b"%PDF-"):
            failed += 1
            errors.append(f"Attachment is not a PDF for voucher {inv.tally_voucher_no}")
            continue

        voucher_no = inv.tally_voucher_no.strip()
        stored_key = await media_storage.put_bytes(
            invoice_pdf_key(agent.tenant_id, voucher_no), pdf_bytes, "application/pdf"
        )

        # Re-syncing a voucher (agent retry, amended invoice) updates the existing row.
        await db.execute(
            pg_insert(Invoice)
            .values(
                id=uuid.uuid4(),
                tenant_id=agent.tenant_id,
                customer_id=customer.id,
                order_id=order_id,
                tally_voucher_no=voucher_no,
                invoice_date=inv.invoice_date,
                amount=inv.amount,
                pdf_object_key=stored_key,
            )
            .on_conflict_do_update(
                constraint="uq_invoices_tenant_voucher_no",
                set_={
                    "customer_id": customer.id,
                    "order_id": order_id,
                    "invoice_date": inv.invoice_date,
                    "amount": inv.amount,
                    "pdf_object_key": stored_key,
                    "updated_at": datetime.now(UTC),
                },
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
