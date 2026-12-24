import uuid
from datetime import UTC, datetime, timedelta

import jwt
from fastapi import HTTPException, status
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import (
    burn_password_check,
    create_access_token,
    create_refresh_token,
    decode_token,
    generate_device_token,
    hash_password,
    refresh_token_lifetime,
    verify_password,
)
from app.models.audit import AuditLog
from app.models.tenant import RefreshToken, SyncAgent, Tenant, User
from app.schemas.auth import LoginRequest, TokenResponse, UserCreateRequest
from app.schemas.tenant import SyncAgentCreateRequest

REFRESH_REUSE_GRACE = timedelta(seconds=30)


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=detail)


async def _issue_token_pair(db: AsyncSession, user: User) -> TokenResponse:
    """Create a refresh-token record and return a new access/refresh pair (caller commits)."""
    record = RefreshToken(
        id=uuid.uuid4(),
        tenant_id=user.tenant_id,
        user_id=user.id,
        expires_at=datetime.now(UTC) + refresh_token_lifetime(),
    )
    db.add(record)
    await db.flush()
    return TokenResponse(
        access_token=create_access_token(
            user_id=user.id, tenant_id=user.tenant_id, role=user.role
        ),
        refresh_token=create_refresh_token(
            user_id=user.id, tenant_id=user.tenant_id, role=user.role, jti=record.id
        ),
    )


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
    if user is None:
        burn_password_check(payload.password)
        raise _unauthorized("Invalid credentials")
    if not verify_password(payload.password, user.password_hash):
        raise _unauthorized("Invalid credentials")

    tokens = await _issue_token_pair(db, user)
    await db.commit()
    return tokens


def _refresh_token_id(refresh_token: str) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """Validate a refresh JWT and return (jti, user_id, tenant_id)."""
    try:
        payload = decode_token(refresh_token)
    except jwt.PyJWTError as exc:
        raise _unauthorized("Invalid or expired refresh token") from exc
    if payload.get("type") != "refresh":
        raise _unauthorized("Invalid token type")
    try:
        return (
            uuid.UUID(str(payload["jti"])),
            uuid.UUID(str(payload["sub"])),
            uuid.UUID(str(payload["tenant_id"])),
        )
    except (KeyError, ValueError) as exc:
        raise _unauthorized("Malformed token claims") from exc


async def _revoke_all_user_tokens(db: AsyncSession, user_id: uuid.UUID, now: datetime) -> None:
    await db.execute(
        update(RefreshToken)
        .where(RefreshToken.user_id == user_id, RefreshToken.revoked_at.is_(None))
        .values(revoked_at=now)
    )


async def refresh_tokens(db: AsyncSession, refresh_token: str) -> TokenResponse:
    """Rotate a refresh token: the presented token is revoked and a new pair issued."""
    jti, user_id, tenant_id = _refresh_token_id(refresh_token)
    now = datetime.now(UTC)

    record = (
        await db.execute(
            select(RefreshToken)
            .where(
                RefreshToken.id == jti,
                RefreshToken.user_id == user_id,
                RefreshToken.tenant_id == tenant_id,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if record is None or record.expires_at <= now:
        raise _unauthorized("Invalid or expired refresh token")

    if record.revoked_at is not None:
        if now - record.revoked_at > REFRESH_REUSE_GRACE:
            # A token that was already rotated away is being replayed: assume it leaked and
            # end every session of this user.
            await _revoke_all_user_tokens(db, user_id, now)
            db.add(
                AuditLog(
                    tenant_id=tenant_id,
                    actor_type="system",
                    actor_id="auth",
                    action="auth.refresh_token_reuse_detected",
                    entity_type="user",
                    entity_id=str(user_id),
                    after_state={"refresh_token_id": str(jti)},
                )
            )
            await db.commit()
        # Within the grace window (e.g. the client lost the rotation response) just refuse.
        raise _unauthorized("Refresh token has been revoked")

    user = (
        await db.execute(
            select(User)
            .join(Tenant, Tenant.id == User.tenant_id)
            .where(
                User.id == user_id,
                User.tenant_id == tenant_id,
                User.is_active.is_(True),
                Tenant.is_active.is_(True),
            )
        )
    ).scalar_one_or_none()
    if user is None:
        raise _unauthorized("User or tenant is inactive or not found")

    tokens = await _issue_token_pair(db, user)
    record.revoked_at = now
    record.replaced_by_id = uuid.UUID(str(decode_token(tokens.refresh_token)["jti"]))
    await db.commit()
    return tokens


async def revoke_refresh_token(db: AsyncSession, refresh_token: str) -> None:
    """Logout: revoke the presented refresh token. Silently ignores invalid tokens so the
    endpoint can't be used to probe token validity."""
    try:
        jti, user_id, _ = _refresh_token_id(refresh_token)
    except HTTPException:
        return
    await db.execute(
        update(RefreshToken)
        .where(
            RefreshToken.id == jti,
            RefreshToken.user_id == user_id,
            RefreshToken.revoked_at.is_(None),
        )
        .values(revoked_at=datetime.now(UTC))
    )
    await db.commit()


async def purge_expired_refresh_tokens(db: AsyncSession, *, older_than: timedelta) -> int:
    result = await db.execute(
        delete(RefreshToken).where(RefreshToken.expires_at < datetime.now(UTC) - older_than)
    )
    await db.commit()
    return int(result.rowcount or 0)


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
