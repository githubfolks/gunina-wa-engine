import base64
import binascii
import hashlib
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime

from fastapi import HTTPException, status
from sqlalchemy import and_, case, func, null, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.gst import normalize_gstin, normalize_hsn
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
from app.services.registration_service import link_synced_customers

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
                hsn_code=normalize_hsn(item.hsn_code),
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
                    "hsn_code": normalize_hsn(item.hsn_code),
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


@dataclass(frozen=True)
class _CustomerRowError:
    message: str
    retry: bool = False  # a mobile clash that later rows of the batch may resolve


async def _upsert_customer(
    db: AsyncSession, *, agent: SyncAgent, cust: InboundCustomerPayload, now: datetime
) -> _CustomerRowError | None:
    name = cust.name.strip()
    phone = normalize_phone(cust.whatsapp_phone)
    if len(phone) < 8:
        return _CustomerRowError(f"Invalid phone for customer {name}")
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

    clash = False
    if by_guid is not None and by_phone is not None and by_phone.id != by_guid.id:
        clash = True  # phone held by a different customer
    elif by_guid is None and by_phone is not None:
        other_guid = by_phone.tally_ledger_guid
        clash = bool(guid and other_guid and other_guid != guid)  # another ledger's mobile
    if clash and by_phone is not None:
        if by_phone.is_active:
            # Never merge two ledgers: their balances and limits would overwrite each other.
            return _CustomerRowError(
                f"Mobile {phone} of ledger '{ledger_name}' is already used by ledger "
                f"'{by_phone.tally_ledger_name or by_phone.name}'",
                retry=True,
            )
        # The holder's ledger was deleted in Tally: the mobile now belongs to this ledger.
        await _release_phone(db, agent=agent, holder=by_phone, to_ledger=ledger_name)
        by_phone = None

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
    customer.gstin = normalize_gstin(cust.gstin)
    customer.address = (cust.address or "").strip() or None
    customer.last_synced_at = now
    customer.is_active = True  # back in Tally after being removed
    await db.flush()  # later rows in this batch must see this one
    return None


async def _release_phone(
    db: AsyncSession, *, agent: SyncAgent, holder: Customer, to_ledger: str
) -> None:
    """Take the mobile from an inactive customer (its ledger was deleted in Tally) so a new
    ledger can use it. The old customer keeps its orders and bills, without a number."""
    phone = holder.whatsapp_phone
    holder.whatsapp_phone = None
    db.add(AuditLog(
        tenant_id=agent.tenant_id, actor_type="sync_agent", actor_id=str(agent.id),
        action="customers.mobile_released", entity_type="customer", entity_id=str(holder.id),
        before_state={"whatsapp_phone": phone,
                      "ledger": holder.tally_ledger_name or holder.name},
        after_state={"whatsapp_phone": None, "taken_by_ledger": to_ledger,
                     "reason": "ledger no longer in Tally"},
    ))
    await db.flush()  # free the number before the new ledger takes it (unique per tenant)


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

    deferred: list[InboundCustomerPayload] = []
    for cust in customers:
        outcome = await _upsert_customer(db, agent=agent, cust=cust, now=now)
        if outcome is None:
            processed += 1
        elif outcome.retry:
            deferred.append(cust)
        else:
            failed += 1
            errors.append(outcome.message)
    # A mobile moved from one ledger to another in Tally: the ledger giving it up may come
    # later in the list, so a clash is tried again once the rest are saved.
    for cust in deferred:
        outcome = await _upsert_customer(db, agent=agent, cust=cust, now=now)
        if outcome is None:
            processed += 1
        else:
            failed += 1
            errors.append(outcome.message)

    # Shops that asked to register on WhatsApp and now have a ledger in Tally.
    await link_synced_customers(
        db, tenant_id=agent.tenant_id,
        phones={normalize_phone(c.whatsapp_phone) for c in customers},
    )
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


# A complete list that would deactivate more than this share of the active rows (and more
# than MASS_DEACTIVATION_MIN of them) is refused: a wrong or half-loaded company in Tally
# looks like everything was deleted.
MASS_DEACTIVATION_SHARE = 0.5
MASS_DEACTIVATION_MIN = 10
AUDIT_NAMES_LIMIT = 50


async def _deactivate_missing(
    db: AsyncSession,
    *,
    agent: SyncAgent,
    model: type[CatalogItem] | type[Customer],
    active_count: int,
    missing: dict[uuid.UUID, str],
) -> InboundSyncSummary:
    """Deactivate the ``missing`` rows (id -> name) of ``model`` unless that is so many of the
    ``active_count`` active rows that Tally's list is more likely incomplete."""
    kind = "catalog items" if model is CatalogItem else "customers"
    missing_ids = list(missing)
    started = datetime.now(UTC)
    if not missing_ids:
        return InboundSyncSummary(processed=0, failed=0)
    if (
        len(missing_ids) > MASS_DEACTIVATION_MIN
        and len(missing_ids) > active_count * MASS_DEACTIVATION_SHARE
    ):
        error = (
            f"Not deactivating {len(missing_ids)} of {active_count} active {kind}: Tally's list "
            "looks incomplete (is the right company open?). Nothing was changed."
        )
        db.add(SyncLog(
            tenant_id=agent.tenant_id, agent_id=agent.id,
            direction=SyncDirection.INBOUND.value, records_processed=0,
            records_failed=len(missing_ids), status="failed", error_summary=error,
            started_at=started, finished_at=datetime.now(UTC),
        ))
        await db.commit()
        return InboundSyncSummary(processed=0, failed=len(missing_ids), errors=[error])

    await db.execute(
        update(model)
        .where(model.tenant_id == agent.tenant_id, model.id.in_(missing_ids))
        .values(is_active=False, updated_at=datetime.now(UTC))
    )
    removed = sorted(missing.values())
    db.add(AuditLog(
        tenant_id=agent.tenant_id, actor_type="sync_agent", actor_id=str(agent.id),
        action="catalog.items_deactivated" if model is CatalogItem else "customers.deactivated",
        entity_type="catalog_item" if model is CatalogItem else "customer",
        entity_id=str(agent.tenant_id),
        after_state={"count": len(removed), "names": removed[:AUDIT_NAMES_LIMIT],
                     "reason": "no longer in Tally"},
    ))
    db.add(SyncLog(
        tenant_id=agent.tenant_id, agent_id=agent.id, direction=SyncDirection.INBOUND.value,
        records_processed=len(missing_ids), records_failed=0, status="success",
        error_summary=None, started_at=started, finished_at=datetime.now(UTC),
    ))
    await db.commit()
    return InboundSyncSummary(processed=len(missing_ids), failed=0)


async def deactivate_missing_catalog(
    db: AsyncSession, *, agent: SyncAgent, skus: list[str]
) -> InboundSyncSummary:
    """Deactivate active catalog items whose SKU isn't in Tally's complete list."""
    in_tally = {s.strip() for s in skus}
    active = list((await db.execute(
        select(CatalogItem.id, CatalogItem.sku, CatalogItem.tally_item_name).where(
            CatalogItem.tenant_id == agent.tenant_id, CatalogItem.is_active.is_(True)
        )
    )).all())
    missing = {row.id: row.tally_item_name for row in active if row.sku not in in_tally}
    return await _deactivate_missing(
        db, agent=agent, model=CatalogItem, active_count=len(active), missing=missing
    )


async def deactivate_missing_customers(
    db: AsyncSession, *, agent: SyncAgent, guids: list[str], phones: list[str]
) -> InboundSyncSummary:
    """Deactivate active customers whose ledger isn't in Tally's complete list: matched by
    ledger GUID, or by phone for customers saved without one."""
    in_tally_guids = {g.strip() for g in guids if g.strip()}
    in_tally_phones = {normalize_phone(p) for p in phones}
    active = list((await db.execute(
        select(Customer.id, Customer.tally_ledger_guid, Customer.whatsapp_phone, Customer.name)
        .where(Customer.tenant_id == agent.tenant_id, Customer.is_active.is_(True))
    )).all())
    missing = {
        row.id: row.name
        for row in active
        if (
            row.tally_ledger_guid not in in_tally_guids
            if row.tally_ledger_guid
            else row.whatsapp_phone not in in_tally_phones
        )
    }
    return await _deactivate_missing(
        db, agent=agent, model=Customer, active_count=len(active), missing=missing
    )


_UNSAFE_KEY_CHARS = re.compile(r"[^A-Za-z0-9._-]+")


def invoice_pdf_key(
    tenant_id: uuid.UUID, voucher_no: str, voucher_guid: str | None = None
) -> str:
    """Storage key for an invoice PDF. The readable part is sanitized (so ``A/1`` and ``A_1``
    look alike); the hash of the voucher's identity (GUID if known, else the exact number)
    keeps their files distinct, including numbers reused in another financial year."""
    readable = _UNSAFE_KEY_CHARS.sub("_", voucher_no).strip("._")[:80] or "invoice"
    digest = hashlib.sha256((voucher_guid or voucher_no).encode("utf-8")).hexdigest()[:12]
    return f"{tenant_id}/invoices/{readable}-{digest}.pdf"


async def _invoice_customer(
    db: AsyncSession, tenant_id: uuid.UUID, inv: InboundInvoicePayload
) -> tuple[Customer | None, str]:
    """Match by Tally ledger name (what the voucher carries), then by phone."""
    if inv.tally_ledger_name:
        matches = (
            await db.execute(
                select(Customer)
                .where(
                    Customer.tenant_id == tenant_id,
                    Customer.tally_ledger_name == inv.tally_ledger_name.strip(),
                )
                .limit(2)
            )
        ).scalars().all()
        if len(matches) == 1:
            return matches[0], ""
        if len(matches) > 1:
            return None, f"Ledger '{inv.tally_ledger_name}' matches several customers"
    if inv.customer_whatsapp_phone:
        customer = (
            await db.execute(
                select(Customer).where(
                    Customer.tenant_id == tenant_id,
                    Customer.whatsapp_phone == normalize_phone(inv.customer_whatsapp_phone),
                )
            )
        ).scalar_one_or_none()
        if customer is not None:
            return customer, ""
    return None, (
        f"Customer not found for voucher {inv.tally_voucher_no} "
        f"(ledger '{inv.tally_ledger_name or '-'}')"
    )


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
        customer, problem = await _invoice_customer(db, agent.tenant_id, inv)
        if customer is None:
            failed += 1
            errors.append(problem)
            continue

        voucher_no = inv.tally_voucher_no.strip()
        voucher_guid = (inv.tally_voucher_guid or "").strip() or None
        refs = inv.all_order_references()
        details = (
            {
                "lines": [
                    {**line.model_dump(mode="json"), "hsn": normalize_hsn(line.hsn)}
                    for line in inv.lines
                ],
                "charges": [charge.model_dump(mode="json") for charge in inv.charges],
                "order_references": refs,
                "party_gstin": normalize_gstin(inv.party_gstin),
            }
            if inv.lines or inv.charges
            else None
        )

        stored_key: str | None = None
        if inv.pdf_base64:
            try:
                pdf_bytes = base64.b64decode(inv.pdf_base64, validate=True)
            except (binascii.Error, ValueError):
                failed += 1
                errors.append(f"Invalid base64 PDF for voucher {voucher_no}")
                continue
            if not pdf_bytes.startswith(b"%PDF-"):
                failed += 1
                errors.append(f"Attachment is not a PDF for voucher {voucher_no}")
                continue
            stored_key = await media_storage.put_bytes(
                invoice_pdf_key(agent.tenant_id, voucher_no, voucher_guid),
                pdf_bytes,
                "application/pdf",
            )

        # Only the customer's own orders can be linked.
        linked_orders = (
            (
                await db.execute(
                    select(Order)
                    .where(
                        Order.tenant_id == agent.tenant_id,
                        Order.customer_id == customer.id,
                        Order.order_reference.in_(refs),
                    )
                    .order_by(Order.created_at)
                )
            ).scalars().all()
            if refs
            else []
        )
        first_order_id = linked_orders[0].id if linked_orders else None

        insert = pg_insert(Invoice).values(
            id=uuid.uuid4(),
            tenant_id=agent.tenant_id,
            customer_id=customer.id,
            order_id=first_order_id,
            tally_voucher_no=voucher_no,
            tally_voucher_guid=voucher_guid,
            invoice_date=inv.invoice_date,
            amount=inv.amount,
            pdf_object_key=stored_key,
            details=details,
        )
        # Re-syncing a voucher (every cycle re-sends recent invoices, or it was amended)
        # updates the row; an existing PDF or order link is kept if this sync has none.
        updates = {
            "customer_id": customer.id,
            "tally_voucher_no": voucher_no,
            "order_id": func.coalesce(insert.excluded.order_id, Invoice.order_id),
            "invoice_date": inv.invoice_date,
            "amount": inv.amount,
            "pdf_object_key": func.coalesce(
                insert.excluded.pdf_object_key, Invoice.pdf_object_key
            ),
            "details": func.coalesce(insert.excluded.details, Invoice.details),
            "cancelled_at": None,  # in Tally's export again
            "updated_at": datetime.now(UTC),
        }
        if voucher_guid:
            stmt = insert.on_conflict_do_update(
                constraint="uq_invoices_tenant_voucher_guid", set_=updates
            )
        else:
            stmt = insert.on_conflict_do_update(
                index_elements=["tenant_id", "tally_voucher_no"],
                index_where=Invoice.tally_voucher_guid.is_(None),
                set_=updates,
            )
        await db.execute(stmt)

        if linked_orders:
            # Credit exposure stops counting these once a later ledger snapshot includes them.
            await db.execute(
                update(Order)
                .where(
                    Order.id.in_([o.id for o in linked_orders]),
                    Order.invoiced_at.is_(None),
                )
                .values(invoiced_at=datetime.now(UTC))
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


async def cancel_missing_invoices(
    db: AsyncSession,
    *,
    agent: SyncAgent,
    from_date: date,
    to_date: date,
    vouchers: list[tuple[str, str | None]],
) -> InboundSyncSummary:
    """Mark invoices dated in the agent's export window that Tally no longer lists (cancelled
    or deleted there) as cancelled, so their orders count toward credit exposure again.

    ``vouchers`` is every (number, guid) Tally has in the window. Stored invoices are matched
    by GUID, or by number when stored without one. Cancelling can only raise exposure (more
    approvals, never fewer), so there is no mass-change guard here.
    """
    started = datetime.now(UTC)
    guids = {g.strip() for _, g in vouchers if g and g.strip()}
    numbers = {n.strip() for n, _ in vouchers}
    stored = list((await db.execute(
        select(Invoice.id, Invoice.tally_voucher_no, Invoice.tally_voucher_guid).where(
            Invoice.tenant_id == agent.tenant_id,
            Invoice.cancelled_at.is_(None),
            Invoice.invoice_date >= from_date,
            Invoice.invoice_date <= to_date,
        )
    )).all())
    gone = {
        row.id: row.tally_voucher_no
        for row in stored
        if (row.tally_voucher_guid not in guids if row.tally_voucher_guid
            else row.tally_voucher_no not in numbers)
    }
    if not gone:
        return InboundSyncSummary(processed=0, failed=0)
    now = datetime.now(UTC)
    await db.execute(
        update(Invoice).where(Invoice.id.in_(list(gone))).values(cancelled_at=now, updated_at=now)
    )
    removed = sorted(gone.values())
    db.add(AuditLog(
        tenant_id=agent.tenant_id, actor_type="sync_agent", actor_id=str(agent.id),
        action="invoices.cancelled_in_tally", entity_type="invoice",
        entity_id=str(agent.tenant_id),
        after_state={"count": len(removed), "vouchers": removed[:AUDIT_NAMES_LIMIT],
                     "window": [from_date.isoformat(), to_date.isoformat()]},
    ))
    db.add(SyncLog(
        tenant_id=agent.tenant_id, agent_id=agent.id, direction=SyncDirection.INBOUND.value,
        records_processed=len(gone), records_failed=0, status="success",
        started_at=started, finished_at=now,
    ))
    await db.commit()
    return InboundSyncSummary(processed=len(gone), failed=0)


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


async def _ack_cancelled_order(
    db: AsyncSession, *, agent: SyncAgent, order: Order, payload: OutboundOrderAckRequest
) -> Order:
    """Staff cancelled the order while the agent was writing it to Tally. Record the Sales
    Order so staff know to cancel it in Tally; never reject the ack (the agent would retry)."""
    if payload.status != "synced" or not payload.tally_voucher_id:
        return order  # nothing was created in Tally
    voucher_id = payload.tally_voucher_id.strip()
    if order.erp_sync_status == ErpSyncStatus.SYNCED.value and order.tally_voucher_id == voucher_id:
        return order  # replay
    order.erp_sync_status = ErpSyncStatus.SYNCED.value
    order.tally_voucher_id = voucher_id
    order.tally_cancel_required = True
    db.add(
        AuditLog(
            tenant_id=agent.tenant_id,
            actor_type="sync_agent",
            actor_id=str(agent.id),
            action="order.tally_writeback_after_cancel",
            entity_type="order",
            entity_id=str(order.id),
            after_state={"tally_voucher_id": voucher_id, "tally_cancel_required": True},
        )
    )
    await db.commit()
    await db.refresh(order)
    return order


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

    if order.status == OrderStatus.CANCELLED.value and order.cancelled_at is not None:
        return await _ack_cancelled_order(db, agent=agent, order=order, payload=payload)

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
