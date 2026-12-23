import uuid
from collections.abc import Callable
from dataclasses import dataclass

import jwt
from fastapi import Depends, Header, HTTPException, Query, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.security import decode_token, hash_device_token
from app.models.tenant import SyncAgent, Tenant, User, UserRole

bearer_scheme = HTTPBearer(auto_error=False)


async def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: AsyncSession = Depends(get_db),
) -> User:
    if credentials is None or not credentials.credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication credentials were not provided",
        )

    try:
        payload = decode_token(credentials.credentials)
    except jwt.PyJWTError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
        ) from exc

    if payload.get("type") != "access":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token type",
        )
    return await load_active_user_from_claims(db, payload)


async def load_active_user_from_claims(db: AsyncSession, payload: dict[str, object]) -> User:
    """Resolve a decoded token's subject to an active user in an active tenant."""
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
    return user


def require_roles(*allowed_roles: UserRole) -> Callable[..., User]:
    allowed = {role.value for role in allowed_roles}

    async def _guard(current_user: User = Depends(get_current_user)) -> User:
        if current_user.role not in allowed:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Insufficient permissions for this operation",
            )
        return current_user

    return _guard


get_current_admin = require_roles(UserRole.ADMIN)
get_current_approver = require_roles(UserRole.ADMIN, UserRole.MANAGER)


async def get_current_sync_agent(
    x_sync_agent_token: str | None = Header(default=None, alias="X-Sync-Agent-Token"),
    db: AsyncSession = Depends(get_db),
) -> SyncAgent:
    if not x_sync_agent_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing sync agent device token",
        )

    token_digest = hash_device_token(x_sync_agent_token)
    stmt = (
        select(SyncAgent)
        .join(Tenant, Tenant.id == SyncAgent.tenant_id)
        .where(
            SyncAgent.token_hash == token_digest,
            SyncAgent.is_revoked.is_(False),
            Tenant.is_active.is_(True),
        )
    )
    agent = (await db.execute(stmt)).scalar_one_or_none()
    if agent is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or revoked sync agent token",
        )
    return agent


DEFAULT_PAGE_SIZE = 100
MAX_PAGE_SIZE = 500


@dataclass(frozen=True)
class Page:
    limit: int
    offset: int

    def apply(self, stmt: Select, tiebreaker: object) -> Select:
        """Add a unique tiebreaker so rows never repeat or vanish across pages, then slice."""
        return stmt.order_by(tiebreaker).limit(self.limit).offset(self.offset)


def get_page(
    limit: int = Query(default=DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
    offset: int = Query(default=0, ge=0),
) -> Page:
    return Page(limit=limit, offset=offset)
