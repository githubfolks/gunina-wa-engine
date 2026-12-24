import uuid
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Page, get_current_admin, get_current_approver, get_page
from app.core.config import get_settings
from app.core.database import get_db
from app.core.security import encrypt_secret
from app.models.audit import AuditLog
from app.models.order import ErpSyncStatus, Order, OrderStatus, WebhookEvent
from app.models.tenant import SyncAgent, Tenant, User
from app.schemas.auth import (
    PasswordResetRequest,
    UserCreateRequest,
    UserRead,
    UserUpdateRequest,
)
from app.schemas.tenant import (
    SyncAgentCreateRequest,
    SyncAgentProvisionedResponse,
    SyncAgentRead,
)
from app.schemas.whatsapp import (
    TenantWhatsAppConfigRead,
    TenantWhatsAppConfigUpdate,
    TenantWhatsAppTemplatesUpdate,
)
from app.services.auth_service import (
    create_tenant_user,
    provision_sync_agent,
    reset_user_password,
    revoke_sync_agent,
    update_tenant_user,
)

router = APIRouter(tags=["admin"])


@router.get("/admin/users", response_model=list[UserRead])
async def list_tenant_users(
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
    page: Page = Depends(get_page),
) -> list[UserRead]:
    stmt = page.apply(
        select(User)
        .where(User.tenant_id == current_admin.tenant_id)
        .order_by(User.created_at.desc()),
        User.id,
    )
    users = (await db.execute(stmt)).scalars().all()
    return [UserRead.model_validate(u) for u in users]


@router.post("/admin/users", response_model=UserRead, status_code=status.HTTP_201_CREATED)
async def create_user(
    payload: UserCreateRequest,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
) -> UserRead:
    user = await create_tenant_user(db, actor=current_admin, payload=payload)
    return UserRead.model_validate(user)


@router.get("/admin/users/{user_id}", response_model=UserRead)
async def get_tenant_user(
    user_id: uuid.UUID,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
) -> UserRead:
    stmt = select(User).where(
        User.id == user_id,
        User.tenant_id == current_admin.tenant_id,
    )
    user = (await db.execute(stmt)).scalar_one_or_none()
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    return UserRead.model_validate(user)


@router.patch("/admin/users/{user_id}", response_model=UserRead)
async def update_user(
    user_id: uuid.UUID,
    payload: UserUpdateRequest,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
) -> UserRead:
    """Edit name, phone or role, or deactivate (``is_active: false``) when someone leaves:
    their sessions end immediately and their customers and open tasks return to the team."""
    user = await update_tenant_user(db, actor=current_admin, user_id=user_id, payload=payload)
    return UserRead.model_validate(user)


@router.post("/admin/users/{user_id}/reset-password", status_code=status.HTTP_204_NO_CONTENT)
async def reset_password(
    user_id: uuid.UUID,
    payload: PasswordResetRequest,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
) -> None:
    await reset_user_password(db, actor=current_admin, user_id=user_id, payload=payload)


@router.post(
    "/admin/sync-agents",
    response_model=SyncAgentProvisionedResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_sync_agent(
    payload: SyncAgentCreateRequest,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
) -> SyncAgentProvisionedResponse:
    agent, raw_token = await provision_sync_agent(db, actor=current_admin, payload=payload)
    return SyncAgentProvisionedResponse(
        agent=SyncAgentRead.model_validate(agent),
        device_token=raw_token,
    )


@router.get("/admin/sync-agents", response_model=list[SyncAgentRead])
async def list_sync_agents(
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
) -> list[SyncAgentRead]:
    agents = (
        await db.execute(
            select(SyncAgent)
            .where(SyncAgent.tenant_id == current_admin.tenant_id)
            .order_by(SyncAgent.is_revoked, SyncAgent.created_at.desc())
        )
    ).scalars().all()
    return [SyncAgentRead.model_validate(a) for a in agents]


@router.post("/admin/sync-agents/{agent_id}/revoke", response_model=SyncAgentRead)
async def revoke_agent(
    agent_id: uuid.UUID,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
) -> SyncAgentRead:
    agent = await revoke_sync_agent(db, actor=current_admin, agent_id=agent_id)
    return SyncAgentRead.model_validate(agent)


@router.get("/approvals/capabilities")
async def approver_capabilities(
    current_approver: User = Depends(get_current_approver),
) -> dict[str, str]:
    return {
        "user_id": str(current_approver.id),
        "tenant_id": str(current_approver.tenant_id),
        "role": current_approver.role,
        "can_approve_credit_limit": "true",
    }


@router.get("/admin/whatsapp-config", response_model=TenantWhatsAppConfigRead)
async def get_whatsapp_config(
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
) -> TenantWhatsAppConfigRead:
    tenant = (
        await db.execute(select(Tenant).where(Tenant.id == current_admin.tenant_id))
    ).scalar_one()
    return _whatsapp_config_read(tenant)


@router.put("/admin/whatsapp-config", response_model=TenantWhatsAppConfigRead)
async def update_whatsapp_config(
    payload: TenantWhatsAppConfigUpdate,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
) -> TenantWhatsAppConfigRead:
    tenant = (
        await db.execute(select(Tenant).where(Tenant.id == current_admin.tenant_id))
    ).scalar_one()
    tenant.wa_phone_number_id = payload.wa_phone_number_id.strip()
    tenant.wa_access_token_enc = encrypt_secret(payload.wa_access_token)
    tenant.wa_app_secret_enc = encrypt_secret(payload.wa_app_secret)
    tenant.wa_verify_token_enc = encrypt_secret(payload.wa_verify_token)
    db.add(
        AuditLog(
            tenant_id=tenant.id,
            actor_type="user",
            actor_id=str(current_admin.id),
            action="tenant.whatsapp_config_updated",
            entity_type="tenant",
            entity_id=str(tenant.id),
            after_state={"wa_phone_number_id": tenant.wa_phone_number_id},
        )
    )
    await db.commit()
    await db.refresh(tenant)
    return _whatsapp_config_read(tenant)


def _whatsapp_config_read(tenant: Tenant) -> TenantWhatsAppConfigRead:
    return TenantWhatsAppConfigRead(
        tenant_slug=tenant.slug,
        wa_phone_number_id=tenant.wa_phone_number_id,
        has_access_token=bool(tenant.wa_access_token_enc),
        has_app_secret=bool(tenant.wa_app_secret_enc),
        has_verify_token=bool(tenant.wa_verify_token_enc),
        order_update_template=tenant.wa_order_update_template,
        template_language=tenant.wa_template_language,
    )


@router.put("/admin/whatsapp-templates", response_model=TenantWhatsAppConfigRead)
async def update_whatsapp_templates(
    payload: TenantWhatsAppTemplatesUpdate,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
) -> TenantWhatsAppConfigRead:
    """Set the Meta-approved template for order updates outside the 24h window (or null)."""
    tenant = (
        await db.execute(select(Tenant).where(Tenant.id == current_admin.tenant_id))
    ).scalar_one()
    tenant.wa_order_update_template = payload.order_update_template
    tenant.wa_template_language = payload.template_language
    db.add(
        AuditLog(
            tenant_id=tenant.id,
            actor_type="user",
            actor_id=str(current_admin.id),
            action="tenant.whatsapp_templates_updated",
            entity_type="tenant",
            entity_id=str(tenant.id),
            after_state=payload.model_dump(),
        )
    )
    await db.commit()
    await db.refresh(tenant)
    return _whatsapp_config_read(tenant)


class CreditSettings(BaseModel):
    """Orders already written to Tally keep counting toward a customer's credit exposure
    until a Tally invoice against them is synced, or for at most this many days."""

    exposure_max_days: int = Field(..., ge=1, le=365)


@router.get("/admin/credit-settings", response_model=CreditSettings)
async def get_credit_settings(
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
) -> CreditSettings:
    tenant = (
        await db.execute(select(Tenant).where(Tenant.id == current_admin.tenant_id))
    ).scalar_one()
    return CreditSettings(exposure_max_days=tenant.exposure_max_days)


@router.put("/admin/credit-settings", response_model=CreditSettings)
async def update_credit_settings(
    payload: CreditSettings,
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
) -> CreditSettings:
    tenant = (
        await db.execute(select(Tenant).where(Tenant.id == current_admin.tenant_id))
    ).scalar_one()
    before = tenant.exposure_max_days
    tenant.exposure_max_days = payload.exposure_max_days
    db.add(
        AuditLog(
            tenant_id=tenant.id,
            actor_type="user",
            actor_id=str(current_admin.id),
            action="tenant.credit_settings_updated",
            entity_type="tenant",
            entity_id=str(tenant.id),
            before_state={"exposure_max_days": before},
            after_state=payload.model_dump(),
        )
    )
    await db.commit()
    return payload


class TenantHealthSummary(BaseModel):
    stale_agent_alert_minutes: int
    stale_sync_agents: list[SyncAgentRead]
    webhook_failures_24h: int
    pending_approval_orders: int
    failed_erp_writebacks: int
    # WhatsApp order updates that could not be sent (failed send, or skipped: no template /
    # not configured / customer opted out), last 24h. A wrong template name shows up here.
    customer_updates_failed_24h: int = 0
    customer_updates_skipped_24h: int = 0
    last_customer_update_problem: str | None = None
    tally_cancellations_pending: int = 0


@router.get("/admin/health-summary", response_model=TenantHealthSummary)
async def get_tenant_health_summary(
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
) -> TenantHealthSummary:
    settings = get_settings()
    now = datetime.now(UTC)
    stale_cutoff = now - timedelta(minutes=settings.stale_agent_alert_minutes)
    day_ago = now - timedelta(hours=24)

    stale_agents_stmt = select(SyncAgent).where(
        SyncAgent.tenant_id == current_admin.tenant_id,
        SyncAgent.is_revoked.is_(False),
        or_(
            SyncAgent.last_heartbeat_at.is_(None),
            SyncAgent.last_heartbeat_at < stale_cutoff,
        ),
    )
    stale_agents = (await db.execute(stale_agents_stmt)).scalars().all()

    wh_fail_stmt = select(func.count(WebhookEvent.id)).where(
        WebhookEvent.tenant_id == current_admin.tenant_id,
        WebhookEvent.processing_status.in_(["media_failed", "ai_failed", "failed"]),
        WebhookEvent.created_at >= day_ago,
    )
    webhook_failures_24h = int((await db.execute(wh_fail_stmt)).scalar_one())

    pending_stmt = select(func.count(Order.id)).where(
        Order.tenant_id == current_admin.tenant_id,
        Order.status == OrderStatus.PENDING_APPROVAL.value,
    )
    pending_approval_orders = int((await db.execute(pending_stmt)).scalar_one())

    erp_fail_stmt = select(func.count(Order.id)).where(
        Order.tenant_id == current_admin.tenant_id,
        Order.erp_sync_status == ErpSyncStatus.FAILED.value,
    )
    failed_erp_writebacks = int((await db.execute(erp_fail_stmt)).scalar_one())

    update_counts = dict(
        (
            await db.execute(
                select(AuditLog.action, func.count(AuditLog.id))
                .where(
                    AuditLog.tenant_id == current_admin.tenant_id,
                    AuditLog.action.in_(
                        ["customer.order_update_failed", "customer.order_update_skipped"]
                    ),
                    AuditLog.created_at >= day_ago,
                )
                .group_by(AuditLog.action)
            )
        ).all()
    )
    last_problem = (
        await db.execute(
            select(AuditLog.after_state)
            .where(
                AuditLog.tenant_id == current_admin.tenant_id,
                AuditLog.action.in_(
                    ["customer.order_update_failed", "customer.order_update_skipped"]
                ),
                AuditLog.created_at >= day_ago,
            )
            .order_by(AuditLog.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    tally_cancel_stmt = select(func.count(Order.id)).where(
        Order.tenant_id == current_admin.tenant_id,
        Order.tally_cancel_required.is_(True),
    )

    return TenantHealthSummary(
        stale_agent_alert_minutes=settings.stale_agent_alert_minutes,
        stale_sync_agents=[SyncAgentRead.model_validate(a) for a in stale_agents],
        webhook_failures_24h=webhook_failures_24h,
        pending_approval_orders=pending_approval_orders,
        failed_erp_writebacks=failed_erp_writebacks,
        customer_updates_failed_24h=int(update_counts.get("customer.order_update_failed", 0)),
        customer_updates_skipped_24h=int(update_counts.get("customer.order_update_skipped", 0)),
        last_customer_update_problem=(last_problem or {}).get("reason"),
        tally_cancellations_pending=int((await db.execute(tally_cancel_stmt)).scalar_one()),
    )
