import uuid

import jwt
from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import (
    create_access_token,
    create_refresh_token,
    decode_token,
    generate_device_token,
    hash_password,
    verify_password,
)
from app.models.audit import AuditLog
from app.models.tenant import SyncAgent, Tenant, User
from app.schemas.auth import LoginRequest, TokenResponse, UserCreateRequest
from app.schemas.tenant import SyncAgentCreateRequest


async def authenticate_user(db: AsyncSession, payload: LoginRequest) -> TokenResponse:
    stmt = (
        select(User)
        .join(Tenant, Tenant.id == User.tenant_id)
        .where(
            Tenant.slug == payload.tenant_slug,
            Tenant.is_active.is_(True),
            User.email == payload.email.lower(),
            User.is_active.is_(True),
        )
    )
    user = (await db.execute(stmt)).scalar_one_or_none()
    if user is None or not verify_password(payload.password, user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid credentials",
        )

    return TokenResponse(
        access_token=create_access_token(
            user_id=user.id, tenant_id=user.tenant_id, role=user.role
        ),
        refresh_token=create_refresh_token(
            user_id=user.id, tenant_id=user.tenant_id, role=user.role
        ),
    )


async def refresh_tokens(db: AsyncSession, refresh_token: str) -> TokenResponse:
    try:
        payload = decode_token(refresh_token)
    except jwt.PyJWTError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired refresh token",
        ) from exc

    if payload.get("type") != "refresh":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token type",
        )

    try:
        user_id = uuid.UUID(str(payload["sub"]))
        tenant_id = uuid.UUID(str(payload["tenant_id"]))
    except (KeyError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Malformed token claims",
        ) from exc

    stmt = (
        select(User)
        .join(Tenant, Tenant.id == User.tenant_id)
        .where(
            User.id == user_id,
            User.tenant_id == tenant_id,
            User.is_active.is_(True),
            Tenant.is_active.is_(True),
        )
    )
    user = (await db.execute(stmt)).scalar_one_or_none()
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User or tenant is inactive or not found",
        )

    return TokenResponse(
        access_token=create_access_token(
            user_id=user.id, tenant_id=user.tenant_id, role=user.role
        ),
        refresh_token=create_refresh_token(
            user_id=user.id, tenant_id=user.tenant_id, role=user.role
        ),
    )


async def create_tenant_user(
    db: AsyncSession,
    *,
    actor: User,
    payload: UserCreateRequest,
) -> User:
    user = User(
        tenant_id=actor.tenant_id,
        email=payload.email.lower(),
        phone=payload.phone.strip(),
        full_name=payload.full_name.strip(),
        password_hash=hash_password(payload.password),
        role=payload.role.value,
        is_active=True,
    )
    db.add(user)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="User with this email or phone already exists in this tenant",
        ) from exc

    db.add(
        AuditLog(
            tenant_id=actor.tenant_id,
            actor_type="user",
            actor_id=str(actor.id),
            action="user.created",
            entity_type="user",
            entity_id=str(user.id),
            after_state={"email": user.email, "role": user.role},
        )
    )
    await db.commit()
    await db.refresh(user)
    return user


async def provision_sync_agent(
    db: AsyncSession,
    *,
    actor: User,
    payload: SyncAgentCreateRequest,
) -> tuple[SyncAgent, str]:
    raw_token, token_hash = generate_device_token()
    agent = SyncAgent(
        tenant_id=actor.tenant_id,
        device_name=payload.device_name.strip(),
        token_hash=token_hash,
        agent_version=payload.agent_version,
        tally_version=payload.tally_version,
        is_revoked=False,
    )
    db.add(agent)
    await db.flush()
    db.add(
        AuditLog(
            tenant_id=actor.tenant_id,
            actor_type="user",
            actor_id=str(actor.id),
            action="sync_agent.provisioned",
            entity_type="sync_agent",
            entity_id=str(agent.id),
            after_state={"device_name": agent.device_name},
        )
    )
    await db.commit()
    await db.refresh(agent)
    return agent, raw_token


async def revoke_sync_agent(
    db: AsyncSession,
    *,
    actor: User,
    agent_id: uuid.UUID,
) -> SyncAgent:
    stmt = select(SyncAgent).where(
        SyncAgent.id == agent_id,
        SyncAgent.tenant_id == actor.tenant_id,
    )
    agent = (await db.execute(stmt)).scalar_one_or_none()
    if agent is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Sync agent not found",
        )
    agent.is_revoked = True
    db.add(
        AuditLog(
            tenant_id=actor.tenant_id,
            actor_type="user",
            actor_id=str(actor.id),
            action="sync_agent.revoked",
            entity_type="sync_agent",
            entity_id=str(agent.id),
            after_state={"is_revoked": True},
        )
    )
    await db.commit()
    await db.refresh(agent)
    return agent
