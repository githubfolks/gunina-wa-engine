import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_admin, get_current_approver, get_current_sync_agent
from app.core.database import get_db
from app.core.security import encrypt_secret
from app.models.audit import AuditLog
from app.models.tenant import SyncAgent, Tenant, User
from app.schemas.auth import UserCreateRequest, UserRead
from app.schemas.tenant import (
    SyncAgentCreateRequest,
    SyncAgentProvisionedResponse,
    SyncAgentRead,
)
from app.schemas.whatsapp import TenantWhatsAppConfigRead, TenantWhatsAppConfigUpdate
from app.services.auth_service import (
    create_tenant_user,
    provision_sync_agent,
    revoke_sync_agent,
)

router = APIRouter(tags=["admin"])


@router.get("/admin/users", response_model=list[UserRead])
async def list_tenant_users(
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
) -> list[UserRead]:
    stmt = (
        select(User)
        .where(User.tenant_id == current_admin.tenant_id)
        .order_by(User.created_at.desc())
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


@router.post("/sync/heartbeat", response_model=SyncAgentRead)
async def sync_heartbeat(
    agent: SyncAgent = Depends(get_current_sync_agent),
    db: AsyncSession = Depends(get_db),
) -> SyncAgentRead:
    agent.last_heartbeat_at = datetime.now(UTC)
    await db.commit()
    await db.refresh(agent)
    return SyncAgentRead.model_validate(agent)


@router.get("/admin/whatsapp-config", response_model=TenantWhatsAppConfigRead)
async def get_whatsapp_config(
    current_admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
) -> TenantWhatsAppConfigRead:
    tenant = (
        await db.execute(select(Tenant).where(Tenant.id == current_admin.tenant_id))
    ).scalar_one()
    return TenantWhatsAppConfigRead(
        tenant_slug=tenant.slug,
        wa_phone_number_id=tenant.wa_phone_number_id,
        has_access_token=bool(tenant.wa_access_token_enc),
        has_app_secret=bool(tenant.wa_app_secret_enc),
        has_verify_token=bool(tenant.wa_verify_token_enc),
    )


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
    return TenantWhatsAppConfigRead(
        tenant_slug=tenant.slug,
        wa_phone_number_id=tenant.wa_phone_number_id,
        has_access_token=bool(tenant.wa_access_token_enc),
        has_app_secret=bool(tenant.wa_app_secret_enc),
        has_verify_token=bool(tenant.wa_verify_token_enc),
    )
