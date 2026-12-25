import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Page, get_current_approver, get_current_user, get_page
from app.core.database import get_db
from app.integrations.whatsapp_client import MetaWhatsAppClient, get_whatsapp_client
from app.models.audit import AuditLog
from app.models.catalog import Customer, RegistrationRequest
from app.models.order import ErpSyncStatus, Order, Task
from app.models.tenant import User
from app.schemas.order import (
    OrderCancelRequest,
    OrderRead,
    TaskActionRequest,
    TaskDecisionResponse,
    TaskRead,
)
from app.services.customer_updates import send_order_update
from app.services.dealer_scope import dealer_customer_ids, is_dealer
from app.services.notification_service import notify_dispatch_task
from app.services.order_engine import (
    approve_credit_task,
    cancel_order,
    mark_tally_cancel_done,
    reject_credit_task,
)
from app.services.push_service import PushProvider, get_push_provider

router = APIRouter(tags=["orders-and-tasks"])


@router.get("/tasks", response_model=list[TaskRead])
async def list_tasks(
    task_type: str | None = Query(default=None),
    task_status: str | None = Query(default=None, alias="status"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    page: Page = Depends(get_page),
) -> list[TaskRead]:
    if is_dealer(current_user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Insufficient permissions for this operation",
        )
    stmt = (
        select(Task, Order, Customer, RegistrationRequest)
        .outerjoin(Order, Order.id == Task.order_id)
        .outerjoin(Customer, Customer.id == Task.customer_id)
        .outerjoin(RegistrationRequest, RegistrationRequest.id == Task.registration_request_id)
        .where(Task.tenant_id == current_user.tenant_id)
    )
    if task_type:
        stmt = stmt.where(Task.task_type == task_type)
    if task_status:
        stmt = stmt.where(Task.status == task_status)
    stmt = page.apply(stmt.order_by(Task.created_at.desc()), Task.id)
    rows = (await db.execute(stmt)).all()
    return [task_read(task, order, customer, reg) for task, order, customer, reg in rows]


def task_read(
    task: Task,
    order: Order | None,
    customer: Customer | None,
    registration: RegistrationRequest | None = None,
) -> TaskRead:
    read = TaskRead.model_validate(task)
    if order is not None:
        read.order_reference = order.order_reference
        read.order_status = order.status
    if customer is not None:
        read.customer_name = customer.name
        read.customer_phone = customer.whatsapp_phone
    elif registration is not None:  # a shop not in Tally yet
        read.customer_name = ", ".join(
            p for p in (registration.shop_name, registration.city) if p
        ) or None
        read.customer_phone = registration.whatsapp_phone
    return read


@router.post("/tasks/{task_id}/approve", response_model=TaskDecisionResponse)
async def approve_task(
    task_id: uuid.UUID,
    payload: TaskActionRequest | None = None,
    current_approver: User = Depends(get_current_approver),
    db: AsyncSession = Depends(get_db),
    push_provider: PushProvider | None = Depends(get_push_provider),
    wa_client: MetaWhatsAppClient = Depends(get_whatsapp_client),
) -> TaskDecisionResponse:
    task, order, dispatch_task = await approve_credit_task(
        db,
        actor=current_approver,
        task_id=task_id,
        notes=payload.notes if payload else None,
    )
    response = TaskDecisionResponse(
        task=TaskRead.model_validate(task),
        order=OrderRead.model_validate(order),
    )
    await notify_dispatch_task(
        db,
        push_provider,
        tenant_id=current_approver.tenant_id,
        order_reference=order.order_reference,
        task_id=dispatch_task.id,
        assigned_user_id=dispatch_task.assigned_user_id,
    )
    await send_order_update(
        db,
        wa_client,
        order=order,
        text_key="update_approved",
        template_status_key="template_status_approved",
    )
    return response


@router.post("/tasks/{task_id}/reject", response_model=TaskDecisionResponse)
async def reject_task(
    task_id: uuid.UUID,
    payload: TaskActionRequest | None = None,
    current_approver: User = Depends(get_current_approver),
    db: AsyncSession = Depends(get_db),
    wa_client: MetaWhatsAppClient = Depends(get_whatsapp_client),
) -> TaskDecisionResponse:
    task, order = await reject_credit_task(
        db,
        actor=current_approver,
        task_id=task_id,
        notes=payload.notes if payload else None,
    )
    response = TaskDecisionResponse(
        task=TaskRead.model_validate(task),
        order=OrderRead.model_validate(order),
    )
    await send_order_update(
        db,
        wa_client,
        order=order,
        text_key="update_rejected",
        template_status_key="template_status_rejected",
    )
    return response


@router.get("/orders", response_model=list[OrderRead])
async def list_orders(
    order_status: str | None = Query(default=None, alias="status"),
    tally_cancel_required: bool | None = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    page: Page = Depends(get_page),
) -> list[OrderRead]:
    stmt = (
        select(Order, Customer.name)
        .join(Customer, Customer.id == Order.customer_id)
        .where(Order.tenant_id == current_user.tenant_id)
    )
    if is_dealer(current_user):
        customer_ids = await dealer_customer_ids(db, current_user)
        if not customer_ids:
            return []
        stmt = stmt.where(Order.customer_id.in_(customer_ids))
    if order_status:
        stmt = stmt.where(Order.status == order_status)
    if tally_cancel_required is not None:
        stmt = stmt.where(Order.tally_cancel_required.is_(tally_cancel_required))
    stmt = page.apply(stmt.order_by(Order.created_at.desc()), Order.id)
    rows = (await db.execute(stmt)).all()
    return [
        OrderRead.model_validate(o).model_copy(update={"customer_name": name})
        for o, name in rows
    ]


@router.post("/orders/{order_id}/cancel", response_model=OrderRead)
async def cancel_order_endpoint(
    order_id: uuid.UUID,
    payload: OrderCancelRequest,
    current_approver: User = Depends(get_current_approver),
    db: AsyncSession = Depends(get_db),
    wa_client: MetaWhatsAppClient = Depends(get_whatsapp_client),
) -> OrderRead:
    """Cancel an order (admin or manager). The customer is told on WhatsApp."""
    order = await cancel_order(
        db, actor=current_approver, order_id=order_id, reason=payload.reason.strip()
    )
    response = OrderRead.model_validate(order)
    await send_order_update(
        db,
        wa_client,
        order=order,
        text_key="update_cancelled",
        template_status_key="template_status_cancelled",
    )
    return response


@router.post("/orders/{order_id}/tally-cancel-done", response_model=OrderRead)
async def confirm_tally_cancellation(
    order_id: uuid.UUID,
    current_approver: User = Depends(get_current_approver),
    db: AsyncSession = Depends(get_db),
) -> OrderRead:
    """Staff have cancelled the order's Sales Order in Tally."""
    order = await mark_tally_cancel_done(db, actor=current_approver, order_id=order_id)
    return OrderRead.model_validate(order)


@router.post("/orders/{order_id}/erp-requeue", response_model=OrderRead)
async def requeue_failed_erp_writeback(
    order_id: uuid.UUID,
    current_approver: User = Depends(get_current_approver),
    db: AsyncSession = Depends(get_db),
) -> OrderRead:
    """Send an order whose TallyPrime write-back failed back to the sync agent's queue."""
    order = (
        await db.execute(
            select(Order)
            .where(Order.id == order_id, Order.tenant_id == current_approver.tenant_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if order is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found")
    if order.erp_sync_status != ErpSyncStatus.FAILED.value:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Only failed write-backs can be requeued (current: {order.erp_sync_status})",
        )

    order.erp_sync_status = ErpSyncStatus.QUEUED.value
    db.add(
        AuditLog(
            tenant_id=current_approver.tenant_id,
            actor_type="user",
            actor_id=str(current_approver.id),
            action="order.erp_writeback_requeued",
            entity_type="order",
            entity_id=str(order.id),
            before_state={"erp_sync_status": ErpSyncStatus.FAILED.value},
            after_state={"erp_sync_status": order.erp_sync_status},
        )
    )
    await db.commit()
    await db.refresh(order)
    return OrderRead.model_validate(order)
