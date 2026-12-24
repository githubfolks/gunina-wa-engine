import re
import uuid
from datetime import UTC, datetime

import jwt
from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import String, literal, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    Page,
    bearer_scheme,
    get_current_user,
    get_page,
    load_active_user_from_claims,
    require_roles,
)
from app.core.config import get_settings
from app.core.database import get_db
from app.core.security import (
    INVOICE_DOWNLOAD_TOKEN_TTL,
    INVOICE_DOWNLOAD_TOKEN_TYPE,
    create_invoice_download_token,
    decode_token,
)
from app.models.audit import AuditLog
from app.models.catalog import Customer
from app.models.order import Invoice, Order, OrderStatus, Task, TaskStatus, TaskType
from app.models.tenant import Tenant, User, UserRole
from app.schemas.mobile import (
    CustomerLedgerRead,
    InvoiceDownloadLink,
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
    token = payload.fcm_token
    # A device belongs to whoever signed in last: stop pushing a previous user's
    # notifications (possibly another tenant's) to this phone.
    await db.execute(
        update(User)
        .where(User.id != current_user.id, User.fcm_tokens.contains([token]))
        .values(fcm_tokens=User.fcm_tokens.op("-")(literal(token, String)))
    )
    limit = get_settings().max_device_tokens_per_user
    tokens = [t for t in (current_user.fcm_tokens or []) if t != token] + [token]
    current_user.fcm_tokens = tokens[-limit:]  # keep the most recently registered devices
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/mobile/device-tokens/unregister", status_code=status.HTTP_204_NO_CONTENT)
async def unregister_device_token(
    payload: RegisterDeviceTokenRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Called on sign-out so the device stops receiving this user's notifications."""
    tokens = list(current_user.fcm_tokens or [])
    if payload.fcm_token in tokens:
        current_user.fcm_tokens = [t for t in tokens if t != payload.fcm_token]
        await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/customers", response_model=list[CustomerLedgerRead])
async def list_customers(
    current_user: User = Depends(get_ledger_viewer),
    db: AsyncSession = Depends(get_db),
    page: Page = Depends(get_page),
) -> list[CustomerLedgerRead]:
    stmt = page.apply(
        select(Customer)
        .where(Customer.tenant_id == current_user.tenant_id)
        .order_by(Customer.name.asc()),
        Customer.id,
    )
    customers = (await db.execute(stmt)).scalars().all()
    return [CustomerLedgerRead.model_validate(c) for c in customers]


@router.get("/invoices", response_model=list[InvoiceRead])
async def list_invoices(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    page: Page = Depends(get_page),
) -> list[InvoiceRead]:
    stmt = select(Invoice).where(Invoice.tenant_id == current_user.tenant_id)
    if is_dealer(current_user):
        matched_ids = await dealer_customer_ids(db, current_user)
        if not matched_ids:
            return []
        stmt = stmt.where(Invoice.customer_id.in_(matched_ids))
    stmt = page.apply(stmt.order_by(Invoice.invoice_date.desc()), Invoice.id)
    invoices = (await db.execute(stmt)).scalars().all()
    return [InvoiceRead.model_validate(inv) for inv in invoices]


async def _get_visible_invoice(db: AsyncSession, user: User, invoice_id: uuid.UUID) -> Invoice:
    """Invoice in the user's tenant that they may see (dealers: only their own)."""
    inv = (
        await db.execute(
            select(Invoice).where(
                Invoice.id == invoice_id,
                Invoice.tenant_id == user.tenant_id,
            )
        )
    ).scalar_one_or_none()
    if inv is None or (
        is_dealer(user) and inv.customer_id not in await dealer_customer_ids(db, user)
    ):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invoice not found")
    return inv


async def _get_invoice_downloader(
    invoice_id: uuid.UUID,
    token: str | None = Query(default=None),
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: AsyncSession = Depends(get_db),
) -> User:
    """Authenticate with a bearer access token, or with a signed download link token that is
    valid only for this invoice."""
    if credentials is not None and credentials.credentials:
        return await get_current_user(credentials, db)
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication credentials were not provided",
        )
    try:
        payload = decode_token(token)
    except jwt.PyJWTError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired download link"
        ) from exc
    if (
        payload.get("type") != INVOICE_DOWNLOAD_TOKEN_TYPE
        or payload.get("invoice_id") != str(invoice_id)
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired download link"
        )
    return await load_active_user_from_claims(db, payload)


@router.post("/invoices/{invoice_id}/download-link", response_model=InvoiceDownloadLink)
async def create_invoice_download_link(
    invoice_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> InvoiceDownloadLink:
    """Return a short-lived link the app can open in the system browser / PDF viewer."""
    await _get_visible_invoice(db, current_user, invoice_id)
    token = create_invoice_download_token(
        user_id=current_user.id,
        tenant_id=current_user.tenant_id,
        role=current_user.role,
        invoice_id=invoice_id,
    )
    return InvoiceDownloadLink(
        download_path=f"/invoices/{invoice_id}/download?token={token}",
        expires_in_seconds=int(INVOICE_DOWNLOAD_TOKEN_TTL.total_seconds()),
    )


@router.get("/invoices/{invoice_id}/download")
async def download_invoice_pdf(
    invoice_id: uuid.UUID,
    current_user: User = Depends(_get_invoice_downloader),
    db: AsyncSession = Depends(get_db),
    storage: MediaStorage = Depends(get_media_storage),
) -> Response:
    # Permissions are re-checked on every download, so a link stops working if the user is
    # deactivated or loses access to the invoice.
    inv = await _get_visible_invoice(db, current_user, invoice_id)
    try:
        pdf_bytes = await storage.get_bytes(inv.pdf_object_key)
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Invoice PDF file not available"
        ) from exc

    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", inv.tally_voucher_no) or "invoice"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{safe_name}.pdf"',
            "Cache-Control": "private, no-store",
            "Referrer-Policy": "no-referrer",
        },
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
