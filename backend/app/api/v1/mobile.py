import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, require_roles
from app.core.database import get_db
from app.models.audit import AuditLog
from app.models.catalog import Customer
from app.models.order import Invoice, Order, OrderStatus, Task, TaskStatus, TaskType
from app.models.tenant import Tenant, User, UserRole
from app.schemas.mobile import (
    CustomerLedgerRead,
    InvoiceRead,
    RegisterDeviceTokenRequest,
    TaskStatusUpdateRequest,
    TenantBrandingResponse,
)
from app.schemas.order import TaskRead
from app.services.dealer_scope import dealer_customer_ids, is_dealer
from app.services.media_storage import MediaStorage, get_media_storage

router = APIRouter(tags=["mobile-companion"])

get_staff_user = require_roles(
    UserRole.ADMIN, UserRole.MANAGER, UserRole.SALES_REP, UserRole.DELIVERY_RIDER
)
get_ledger_viewer = require_roles(UserRole.ADMIN, UserRole.MANAGER, UserRole.SALES_REP)

SUPERVISOR_ROLES = {UserRole.ADMIN.value, UserRole.MANAGER.value}

# Fulfilment moves forward only. TallyPrime write-back is tracked separately in
# erp_sync_status, so an order can be packed before (or after) it syncs to Tally.
FULFILMENT_RANK = {
    OrderStatus.CONFIRMED.value: 0,
    OrderStatus.SYNCED_TO_TALLY.value: 0,
    OrderStatus.PACKED.value: 1,
    OrderStatus.DISPATCHED.value: 2,
    OrderStatus.DELIVERED.value: 3,
}


@router.get("/mobile/branding/{tenant_slug}", response_model=TenantBrandingResponse)
async def get_tenant_branding(
    tenant_slug: str,
    db: AsyncSession = Depends(get_db),
) -> TenantBrandingResponse:
    tenant = (
        await db.execute(
            select(Tenant).where(Tenant.slug == tenant_slug, Tenant.is_active.is_(True))
        )
    ).scalar_one_or_none()
    if tenant is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tenant not found")
    return TenantBrandingResponse(
        tenant_slug=tenant.slug,
        tenant_name=tenant.name,
        branding=tenant.branding_config or {},
    )


@router.post("/mobile/device-tokens", status_code=status.HTTP_204_NO_CONTENT)
async def register_device_token(
    payload: RegisterDeviceTokenRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    tokens = list(current_user.fcm_tokens or [])
    if payload.fcm_token not in tokens:
        tokens.append(payload.fcm_token)
        current_user.fcm_tokens = tokens
        await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/customers", response_model=list[CustomerLedgerRead])
async def list_customers(
    current_user: User = Depends(get_ledger_viewer),
    db: AsyncSession = Depends(get_db),
) -> list[CustomerLedgerRead]:
    stmt = (
        select(Customer)
        .where(Customer.tenant_id == current_user.tenant_id)
        .order_by(Customer.name.asc())
    )
    customers = (await db.execute(stmt)).scalars().all()
    return [CustomerLedgerRead.model_validate(c) for c in customers]


@router.get("/invoices", response_model=list[InvoiceRead])
async def list_invoices(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[InvoiceRead]:
    stmt = select(Invoice).where(Invoice.tenant_id == current_user.tenant_id)
    if is_dealer(current_user):
        matched_ids = await dealer_customer_ids(db, current_user)
        if not matched_ids:
            return []
        stmt = stmt.where(Invoice.customer_id.in_(matched_ids))
    stmt = stmt.order_by(Invoice.invoice_date.desc())
    invoices = (await db.execute(stmt)).scalars().all()
    return [InvoiceRead.model_validate(inv) for inv in invoices]


@router.get("/invoices/{invoice_id}/download")
async def download_invoice_pdf(
    invoice_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    storage: MediaStorage = Depends(get_media_storage),
) -> Response:
    inv = (
        await db.execute(
            select(Invoice).where(
                Invoice.id == invoice_id,
                Invoice.tenant_id == current_user.tenant_id,
            )
        )
    ).scalar_one_or_none()
    if inv is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invoice not found")

    if is_dealer(current_user):
        if inv.customer_id not in await dealer_customer_ids(db, current_user):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invoice not found")

    try:
        pdf_bytes = await storage.get_bytes(inv.pdf_object_key)
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Invoice PDF file not available"
        ) from exc

    safe_name = inv.tally_voucher_no.replace("/", "_")
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{safe_name}.pdf"'},
    )


@router.patch("/tasks/{task_id}/status", response_model=TaskRead)
async def update_operational_task_status(
    task_id: uuid.UUID,
    payload: TaskStatusUpdateRequest,
    current_user: User = Depends(get_staff_user),
    db: AsyncSession = Depends(get_db),
) -> TaskRead:
    task = (
        await db.execute(
            select(Task)
            .where(
                Task.id == task_id,
                Task.tenant_id == current_user.tenant_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if task is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found")

    if task.task_type == TaskType.CREDIT_APPROVAL.value:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Use /approve or /reject for credit approval tasks",
        )

    if current_user.role not in SUPERVISOR_ROLES:
        assigned_elsewhere = (
            task.assigned_user_id is not None and task.assigned_user_id != current_user.id
        )
        if current_user.role != task.assigned_role or assigned_elsewhere:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="This task is not assigned to you",
            )

    if task.status != TaskStatus.OPEN.value:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Task is already {task.status}",
        )

    if payload.order_status:
        order = (
            await db.execute(
                select(Order)
                .where(
                    Order.id == task.order_id,
                    Order.tenant_id == current_user.tenant_id,
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one()
        current_rank = FULFILMENT_RANK.get(order.status)
        if current_rank is None or FULFILMENT_RANK[payload.order_status] <= current_rank:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Cannot move order from {order.status} to {payload.order_status}",
            )
        order.status = payload.order_status

    now = datetime.now(UTC)
    task.status = TaskStatus.COMPLETED.value
    task.acted_by = current_user.id
    task.acted_at = now
    if payload.proof_of_delivery_url:
        task.proof_of_delivery_url = payload.proof_of_delivery_url
    if payload.notes:
        task.notes = payload.notes

    db.add(
        AuditLog(
            tenant_id=current_user.tenant_id,
            actor_type="user",
            actor_id=str(current_user.id),
            action="task.completed",
            entity_type="task",
            entity_id=str(task.id),
            after_state={
                "status": task.status,
                "order_status": payload.order_status,
                "proof_of_delivery_url": payload.proof_of_delivery_url,
            },
        )
    )
    await db.commit()
    await db.refresh(task)
    return TaskRead.model_validate(task)
