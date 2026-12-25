import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from fastapi import HTTPException, status
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.ai_providers import EmbeddingProvider
from app.models.audit import AuditLog
from app.models.catalog import CatalogItem, Customer
from app.models.order import (
    ErpSyncStatus,
    Invoice,
    Order,
    OrderItem,
    OrderStatus,
    Task,
    TaskStatus,
    TaskType,
)
from app.models.tenant import Tenant, User, UserRole
from app.schemas.ai import ExtractedLineItem
from app.services.rag_service import resolve_catalog_item

TWO_PLACES = Decimal("0.01")

# Live orders that may not be in the customer's Tally ledger balance yet. Fulfilment can run
# ahead of the Tally write-back (an order may be packed before it syncs).
OPEN_EXPOSURE_STATUSES = frozenset(
    {
        OrderStatus.PENDING_APPROVAL.value,
        OrderStatus.CONFIRMED.value,
        OrderStatus.SYNCED_TO_TALLY.value,
        OrderStatus.PACKED.value,
        OrderStatus.DISPATCHED.value,
        OrderStatus.DELIVERED.value,
    }
)


def _money(value: Decimal) -> Decimal:
    return value.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


@dataclass
class PricedLineItem:
    catalog_item_id: uuid.UUID
    sku: str
    item_name: str
    quantity: Decimal
    unit: str
    unit_price: Decimal
    line_total: Decimal
    available_stock: Decimal


@dataclass
class StockShortfallWarning:
    sku: str
    item_name: str
    requested_qty: Decimal
    available_stock: Decimal
    unit: str


@dataclass
class PricedDraftResult:
    priced_items: list[PricedLineItem]
    unmapped_items: list[str]
    stock_warnings: list[StockShortfallWarning]
    subtotal: Decimal


@dataclass
class FinalizedOrderResult:
    order: Order
    task: Task
    requires_credit_approval: bool


async def price_draft_items(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    extracted_items: list[ExtractedLineItem],
    embedding_provider: EmbeddingProvider | None = None,
) -> PricedDraftResult:
    """Resolve and price items strictly from verified tenant CatalogItems (BR-01)."""
    priced: list[PricedLineItem] = []
    unmapped: list[str] = []
    warnings: list[StockShortfallWarning] = []
    subtotal = Decimal("0.00")

    for req in extracted_items:
        item: CatalogItem | None = await resolve_catalog_item(
            db,
            tenant_id=tenant_id,
            raw_item_name=req.raw_item_name,
            embedding_provider=embedding_provider,
        )
        if item is None:
            unmapped.append(req.raw_item_name)
            continue
        if Decimal(item.base_price) <= 0:
            # No selling rate set in Tally: never quote or order an item at Rs.0.
            unmapped.append(f"{req.raw_item_name} (price not available)")
            continue

        unit_price = _money(Decimal(item.base_price))
        line_total = _money(Decimal(req.quantity) * unit_price)
        subtotal = _money(subtotal + line_total)

        priced.append(
            PricedLineItem(
                catalog_item_id=item.id,
                sku=item.sku,
                item_name=item.tally_item_name,
                quantity=Decimal(req.quantity),
                unit=item.unit,
                unit_price=unit_price,
                line_total=line_total,
                available_stock=Decimal(item.stock_qty),
            )
        )

        if Decimal(req.quantity) > Decimal(item.stock_qty):
            warnings.append(
                StockShortfallWarning(
                    sku=item.sku,
                    item_name=item.tally_item_name,
                    requested_qty=Decimal(req.quantity),
                    available_stock=Decimal(item.stock_qty),
                    unit=item.unit,
                )
            )

    return PricedDraftResult(
        priced_items=priced,
        unmapped_items=unmapped,
        stock_warnings=warnings,
        subtotal=subtotal,
    )


_QUANTITY = re.compile(r"-?\d[\d,]*(?:\.\d+)?")


def billed_quantity(text: str | None) -> Decimal | None:
    """The number in Tally's quantity text ("2 TIN", "1,200.500 Kg"); None if there is none."""
    match = _QUANTITY.search(text or "")
    if match is None:
        return None
    try:
        return Decimal(match.group().replace(",", ""))
    except InvalidOperation:
        return None


def _item_key(name: str | None) -> str:
    return " ".join((name or "").lower().split())


def _billed_by_order(
    invoices: list[Invoice], orders: dict[str, Order], items: dict[str, list[OrderItem]]
) -> tuple[dict[tuple[str, str], Decimal], set[str]]:
    """What the invoices bill, per (order reference, item): quantities from item lines, and
    the orders billed by an invoice that has no item lines (counted as fully billed).

    A line goes to the order Tally recorded on it; otherwise, for an invoice made against
    several orders, it fills them oldest first, each up to what it still waits for.
    """
    billed: dict[tuple[str, str], Decimal] = {}
    fully_billed: set[str] = set()
    ordered = {
        (ref, _item_key(it.item_name_snapshot)): Decimal(it.quantity)
        for ref, its in items.items()
        for it in its
    }
    for inv in invoices:
        details = inv.details or {}
        refs = [r for r in details.get("order_references") or [] if r in orders]
        if not refs and inv.order_id is not None:
            refs = [ref for ref, o in orders.items() if o.id == inv.order_id]
        lines = details.get("lines") or []
        if not lines:
            fully_billed.update(refs)  # synced before lines were sent: the old rule
            continue
        refs.sort(key=lambda r: orders[r].created_at)
        for line in lines:
            qty = billed_quantity(line.get("quantity"))
            if qty is None or qty <= 0:
                continue  # unreadable: leave the order counting
            item = _item_key(line.get("name"))
            own = line.get("order_reference")
            candidates = [own] if own in orders else refs
            for i, ref in enumerate(candidates):
                left = ordered.get((ref, item), Decimal(0)) - billed.get((ref, item), Decimal(0))
                # Fill each order up to what it still waits for; the last takes any excess.
                take = qty if i == len(candidates) - 1 else min(qty, max(left, Decimal(0)))
                if take > 0:
                    billed[(ref, item)] = billed.get((ref, item), Decimal(0)) + take
                    qty -= take
                if qty <= 0:
                    break
    return billed, fully_billed


async def calculate_effective_exposure(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    customer: Customer,
    now: datetime | None = None,
) -> Decimal:
    """Tally ledger balance + the part of live orders that the balance doesn't include yet.

    Orders reach Tally as *Sales Orders*, which don't touch the ledger; only invoices do. An
    order counts for what is still unbilled: each item's ordered quantity minus what synced
    invoices made against it have billed, valued at the order's rate. Only invoices synced
    before the customer's ledger snapshot count (the balance then includes them), and an
    invoice cancelled or deleted in Tally doesn't count at all. When a line can't be read
    (no quantity, an item name that doesn't match) the order keeps counting: that can mean
    more approvals, never fewer.

    Orders already in Tally stop counting after the tenant's ``exposure_max_days`` even if
    no invoice is seen, for clients who invoice without picking the Sales Order. Orders not
    yet written to Tally always count.
    """
    current = now or datetime.now(UTC)
    max_days = (
        await db.execute(select(Tenant.exposure_max_days).where(Tenant.id == tenant_id))
    ).scalar_one()
    orders = list((await db.execute(
        select(Order).where(
            Order.tenant_id == tenant_id,
            Order.customer_id == customer.id,
            Order.status.in_(sorted(OPEN_EXPOSURE_STATUSES)),
            or_(
                Order.erp_sync_status != ErpSyncStatus.SYNCED.value,
                Order.created_at >= current - timedelta(days=max_days),
            ),
        )
    )).scalars())
    total = Decimal(customer.ledger_balance)
    in_tally = {
        o.order_reference: o for o in orders if o.erp_sync_status == ErpSyncStatus.SYNCED.value
    }
    for order in orders:
        if order.order_reference not in in_tally:
            total += Decimal(order.total_amount)

    ledger_as_of = customer.last_synced_at
    invoices: list[Invoice] = []
    if in_tally and ledger_as_of is not None:
        invoices = list((await db.execute(
            select(Invoice).where(
                Invoice.tenant_id == tenant_id,
                Invoice.customer_id == customer.id,
                Invoice.cancelled_at.is_(None),
                Invoice.created_at <= ledger_as_of,
            ).order_by(Invoice.created_at)
        )).scalars())
    if not invoices:
        return _money(total + sum((Decimal(o.total_amount) for o in in_tally.values()),
                                  Decimal(0)))

    items: dict[str, list[OrderItem]] = {ref: [] for ref in in_tally}
    by_id = {o.id: ref for ref, o in in_tally.items()}
    for item in (await db.execute(
        select(OrderItem).where(OrderItem.order_id.in_(list(by_id)))
    )).scalars():
        items[by_id[item.order_id]].append(item)
    billed, fully_billed = _billed_by_order(invoices, in_tally, items)

    for ref, order in in_tally.items():
        if ref in fully_billed:
            continue
        if not items[ref]:
            total += Decimal(order.total_amount)
            continue
        for it in items[ref]:
            ordered_qty = Decimal(it.quantity)
            if ordered_qty <= 0:
                continue
            left = max(ordered_qty - billed.get((ref, _item_key(it.item_name_snapshot)),
                                                Decimal(0)), Decimal(0))
            total += Decimal(it.line_total) * left / ordered_qty
    return _money(total)


def is_erp_snapshot_stale(
    *,
    tenant: Tenant,
    customer: Customer,
    now: datetime | None = None,
) -> bool:
    """BR-03: flag when customer ERP snapshot is older than tenant stale threshold."""
    if customer.last_synced_at is None:
        return True
    current = now or datetime.now(UTC)
    synced_at = customer.last_synced_at
    if synced_at.tzinfo is None:
        synced_at = synced_at.replace(tzinfo=UTC)
    return (current - synced_at) > timedelta(minutes=tenant.stale_sync_threshold_min)


async def finalize_confirmed_order(
    db: AsyncSession,
    *,
    tenant: Tenant,
    customer: Customer,
    priced_draft: PricedDraftResult,
    raw_input_media_urls: list[str] | None = None,
) -> FinalizedOrderResult:
    """Create order + items + mobile task, enforcing BR-01, BR-02, BR-03.

    Only flushes: the caller owns the transaction so the order commits atomically with the
    conversation reset and the webhook event being marked processed. The caller must hold the
    customer's conversation row lock so concurrent orders cannot both pass the credit check.
    """
    if not priced_draft.priced_items:
        raise ValueError("Cannot finalize an order with zero verified items")
    if priced_draft.unmapped_items:
        raise ValueError("Cannot finalize an order containing unmapped catalog items")

    exposure = await calculate_effective_exposure(db, tenant_id=tenant.id, customer=customer)
    credit_limit = _money(Decimal(customer.credit_limit))
    order_total = _money(priced_draft.subtotal)
    stale = is_erp_snapshot_stale(tenant=tenant, customer=customer)

    # BR-02: Over credit limit -> pending_approval + credit_approval task + hold Tally write-back
    requires_approval = (exposure + order_total) > credit_limit

    order_reference = f"ORD-{uuid.uuid4().hex[:12].upper()}"
    order = Order(
        tenant_id=tenant.id,
        order_reference=order_reference,
        customer_id=customer.id,
        status=(
            OrderStatus.PENDING_APPROVAL.value
            if requires_approval
            else OrderStatus.CONFIRMED.value
        ),
        subtotal=order_total,
        tax_amount=Decimal("0.00"),  # TallyPrime computes GST on Sales Order / Invoice
        total_amount=order_total,
        credit_limit_snapshot=credit_limit,
        exposure_snapshot=exposure,
        is_stale_erp_snapshot=stale,
        erp_sync_status=(
            ErpSyncStatus.NOT_READY.value if requires_approval else ErpSyncStatus.QUEUED.value
        ),
        raw_input_media_urls=raw_input_media_urls or [],
    )
    db.add(order)
    await db.flush()

    for line in priced_draft.priced_items:
        db.add(
            OrderItem(
                tenant_id=tenant.id,
                order_id=order.id,
                catalog_item_id=line.catalog_item_id,
                item_name_snapshot=line.item_name,
                quantity=line.quantity,
                unit=line.unit,
                unit_price=line.unit_price,
                line_total=line.line_total,
            )
        )

    if requires_approval:
        task = Task(
            tenant_id=tenant.id,
            order_id=order.id,
            customer_id=customer.id,
            task_type=TaskType.CREDIT_APPROVAL.value,
            assigned_role=UserRole.MANAGER.value,
            status=TaskStatus.OPEN.value,
            notes=(
                f"Credit limit exceeded: exposure {exposure} + order {order_total} "
                f"> limit {credit_limit}"
            ),
        )
    else:
        task = Task(
            tenant_id=tenant.id,
            order_id=order.id,
            customer_id=customer.id,
            task_type=TaskType.DISPATCH.value,
            assigned_role=UserRole.SALES_REP.value,
            assigned_user_id=customer.assigned_sales_rep_id,
            status=TaskStatus.OPEN.value,
        )

    db.add(task)
    await db.flush()

    db.add(
        AuditLog(
            tenant_id=tenant.id,
            actor_type="customer_whatsapp",
            actor_id=str(customer.id),
            action="order.created",
            entity_type="order",
            entity_id=str(order.id),
            after_state={
                "order_reference": order.order_reference,
                "status": order.status,
                "erp_sync_status": order.erp_sync_status,
                "total_amount": str(order.total_amount),
                "is_stale_erp_snapshot": stale,
            },
        )
    )
    await db.flush()
    return FinalizedOrderResult(
        order=order,
        task=task,
        requires_credit_approval=requires_approval,
    )


async def approve_credit_task(
    db: AsyncSession,
    *,
    actor: User,
    task_id: uuid.UUID,
    notes: str | None = None,
) -> tuple[Task, Order, Task]:
    """Approve a BR-02 pending-approval task and release the order for TallyPrime write-back.

    Returns (approval task, order, new dispatch task)."""
    task_stmt = (
        select(Task)
        .where(
            Task.id == task_id,
            Task.tenant_id == actor.tenant_id,
            Task.task_type == TaskType.CREDIT_APPROVAL.value,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    task = (await db.execute(task_stmt)).scalar_one_or_none()
    if task is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Approval task not found"
        )
    if task.status != TaskStatus.OPEN.value:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Approval task is already {task.status}",
        )

    order = (
        await db.execute(
            select(Order).where(Order.id == task.order_id, Order.tenant_id == actor.tenant_id)
        )
    ).scalar_one()

    now = datetime.now(UTC)
    before_status = order.status

    task.status = TaskStatus.APPROVED.value
    task.acted_by = actor.id
    task.acted_at = now
    if notes:
        task.notes = notes

    order.status = OrderStatus.CONFIRMED.value
    order.erp_sync_status = ErpSyncStatus.QUEUED.value
    order.approved_by = actor.id
    order.approved_at = now

    customer = (
        await db.execute(select(Customer).where(Customer.id == order.customer_id))
    ).scalar_one()
    dispatch_task = Task(
        tenant_id=actor.tenant_id,
        order_id=order.id,
        customer_id=customer.id,
        task_type=TaskType.DISPATCH.value,
        assigned_role=UserRole.SALES_REP.value,
        assigned_user_id=customer.assigned_sales_rep_id,
        status=TaskStatus.OPEN.value,
    )
    db.add(dispatch_task)
    db.add(
        AuditLog(
            tenant_id=actor.tenant_id,
            actor_type="user",
            actor_id=str(actor.id),
            action="order.credit_approved",
            entity_type="order",
            entity_id=str(order.id),
            before_state={
                "status": before_status,
                "erp_sync_status": ErpSyncStatus.NOT_READY.value,
            },
            after_state={"status": order.status, "erp_sync_status": order.erp_sync_status},
        )
    )
    await db.commit()
    await db.refresh(task)
    await db.refresh(order)
    return task, order, dispatch_task


async def reject_credit_task(
    db: AsyncSession,
    *,
    actor: User,
    task_id: uuid.UUID,
    notes: str | None = None,
) -> tuple[Task, Order]:
    """Reject a BR-02 pending-approval task; order stays blocked from TallyPrime write-back."""
    task_stmt = (
        select(Task)
        .where(
            Task.id == task_id,
            Task.tenant_id == actor.tenant_id,
            Task.task_type == TaskType.CREDIT_APPROVAL.value,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    task = (await db.execute(task_stmt)).scalar_one_or_none()
    if task is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Approval task not found"
        )
    if task.status != TaskStatus.OPEN.value:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Approval task is already {task.status}",
        )

    order = (
        await db.execute(
            select(Order).where(Order.id == task.order_id, Order.tenant_id == actor.tenant_id)
        )
    ).scalar_one()

    now = datetime.now(UTC)
    before_status = order.status

    task.status = TaskStatus.REJECTED.value
    task.acted_by = actor.id
    task.acted_at = now
    if notes:
        task.notes = notes

    order.status = OrderStatus.REJECTED.value
    order.erp_sync_status = ErpSyncStatus.NOT_READY.value

    db.add(
        AuditLog(
            tenant_id=actor.tenant_id,
            actor_type="user",
            actor_id=str(actor.id),
            action="order.credit_rejected",
            entity_type="order",
            entity_id=str(order.id),
            before_state={"status": before_status},
            after_state={"status": order.status, "erp_sync_status": order.erp_sync_status},
        )
    )
    await db.commit()
    await db.refresh(task)
    await db.refresh(order)
    return task, order


# Orders staff can still cancel. Delivered goods are handled with a Tally credit note instead.
CANCELLABLE_STATUSES = frozenset(
    {
        OrderStatus.PENDING_APPROVAL.value,
        OrderStatus.CONFIRMED.value,
        OrderStatus.SYNCED_TO_TALLY.value,
        OrderStatus.PACKED.value,
        OrderStatus.DISPATCHED.value,
    }
)


async def cancel_order(
    db: AsyncSession,
    *,
    actor: User,
    order_id: uuid.UUID,
    reason: str,
) -> Order:
    """Cancel an order, close its open tasks and stop (or flag) its Tally write-back.

    An order not yet written to Tally leaves the agent's queue. One already in Tally is
    flagged ``tally_cancel_required`` so staff cancel the Sales Order there; a write that is
    in flight when this runs is caught when the agent acknowledges it.
    """
    order = (
        await db.execute(
            select(Order)
            .where(Order.id == order_id, Order.tenant_id == actor.tenant_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if order is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found")
    if order.status not in CANCELLABLE_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Orders in status {order.status} cannot be cancelled",
        )

    now = datetime.now(UTC)
    before = {"status": order.status, "erp_sync_status": order.erp_sync_status}
    order.status = OrderStatus.CANCELLED.value
    order.cancelled_at = now
    order.cancelled_by = actor.id
    order.cancel_reason = reason
    if order.erp_sync_status == ErpSyncStatus.SYNCED.value:
        order.tally_cancel_required = True
    else:
        order.erp_sync_status = ErpSyncStatus.NOT_READY.value

    open_tasks = (
        await db.execute(
            select(Task).where(
                Task.tenant_id == actor.tenant_id,
                Task.order_id == order.id,
                Task.status == TaskStatus.OPEN.value,
            )
        )
    ).scalars().all()
    for task in open_tasks:
        task.status = TaskStatus.COMPLETED.value
        task.acted_by = actor.id
        task.acted_at = now
        task.notes = f"Order cancelled: {reason}"

    db.add(
        AuditLog(
            tenant_id=actor.tenant_id,
            actor_type="user",
            actor_id=str(actor.id),
            action="order.cancelled",
            entity_type="order",
            entity_id=str(order.id),
            before_state=before,
            after_state={
                "status": order.status,
                "erp_sync_status": order.erp_sync_status,
                "tally_cancel_required": order.tally_cancel_required,
                "reason": reason,
            },
        )
    )
    await db.commit()
    await db.refresh(order)
    return order


async def mark_tally_cancel_done(db: AsyncSession, *, actor: User, order_id: uuid.UUID) -> Order:
    order = (
        await db.execute(
            select(Order)
            .where(Order.id == order_id, Order.tenant_id == actor.tenant_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if order is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found")
    if not order.tally_cancel_required:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This order has no pending Tally cancellation",
        )
    order.tally_cancel_required = False
    db.add(
        AuditLog(
            tenant_id=actor.tenant_id,
            actor_type="user",
            actor_id=str(actor.id),
            action="order.tally_cancel_confirmed",
            entity_type="order",
            entity_id=str(order.id),
            after_state={"tally_voucher_id": order.tally_voucher_id},
        )
    )
    await db.commit()
    await db.refresh(order)
    return order
