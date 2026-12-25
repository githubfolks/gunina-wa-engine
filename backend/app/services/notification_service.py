"""Push notifications to staff for events that need someone to act."""

import logging
import uuid
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.tenant import PushTicket, SyncAgent, User, UserRole
from app.services.push_service import PushProvider, ReceiptProvider

logger = logging.getLogger(__name__)

# Expo keeps receipts for 24 hours and they are ready about 15 minutes after sending.
RECEIPT_READY_AFTER = timedelta(minutes=15)
RECEIPT_GIVE_UP_AFTER = timedelta(hours=24)
RECEIPT_BATCH = 3000

APPROVER_ROLES = (UserRole.ADMIN.value, UserRole.MANAGER.value)


async def notify_users(
    db: AsyncSession,
    provider: PushProvider | None,
    *,
    tenant_id: uuid.UUID,
    title: str,
    body: str,
    roles: Iterable[str] = (),
    user_ids: Iterable[uuid.UUID] = (),
    data: dict[str, str] | None = None,
) -> int:
    """Push to active users of a tenant matching any of ``roles`` or ``user_ids``.

    Never raises: a push failure must not break the business action that triggered it.
    Tokens Expo reports as unregistered are removed from their users. Returns pushes sent.
    """
    roles, user_ids = list(roles), list(user_ids)
    if provider is None or (not roles and not user_ids):
        return 0
    try:
        conditions = []
        if roles:
            conditions.append(User.role.in_(roles))
        if user_ids:
            conditions.append(User.id.in_(user_ids))
        users = (
            await db.execute(
                select(User).where(
                    User.tenant_id == tenant_id,
                    User.is_active.is_(True),
                    or_(*conditions),
                )
            )
        ).scalars().all()
        tokens = sorted({t for u in users for t in (u.fcm_tokens or [])})
        if not tokens:
            return 0

        result = await provider.send_notification(
            tokens=tokens, title=title, body=body, data=data
        )
        if result.invalid_tokens:
            _drop_tokens(users, set(result.invalid_tokens))
        for token, ticket_id in result.tickets:
            db.add(PushTicket(tenant_id=tenant_id, ticket_id=ticket_id, token=token))
        if result.invalid_tokens or result.tickets:
            await db.commit()
        return result.sent
    except Exception as exc:
        logger.warning(
            "Push notification failed",
            extra={"extra_data": {"tenant_id": str(tenant_id), "error": str(exc)}},
        )
        return 0


def _drop_tokens(users: Iterable[User], dead: set[str]) -> int:
    removed = 0
    for user in users:
        kept = [t for t in (user.fcm_tokens or []) if t not in dead]
        if len(kept) != len(user.fcm_tokens or []):
            removed += len(user.fcm_tokens or []) - len(kept)
            user.fcm_tokens = kept
    return removed


async def check_push_receipts(
    db: AsyncSession, provider: ReceiptProvider | None, *, now: datetime | None = None
) -> int:
    """Read Expo receipts for tickets older than 15 minutes and remove the device tokens
    they report as DeviceNotRegistered. Tickets with a receipt (or older than Expo keeps
    them) are deleted. Returns the number of tokens removed."""
    if provider is None:
        return 0
    now = now or datetime.now(UTC)
    await db.execute(
        delete(PushTicket).where(PushTicket.created_at < now - RECEIPT_GIVE_UP_AFTER)
    )
    tickets = (await db.execute(
        select(PushTicket)
        .where(PushTicket.created_at <= now - RECEIPT_READY_AFTER)
        .order_by(PushTicket.created_at)
        .limit(RECEIPT_BATCH)
    )).scalars().all()
    if not tickets:
        await db.commit()
        return 0
    receipts = await provider.get_receipts([t.ticket_id for t in tickets])
    if receipts is None:  # Expo unreachable: try again next run
        await db.commit()
        return 0

    dead: dict[uuid.UUID, set[str]] = {}
    done: list[uuid.UUID] = []
    for ticket in tickets:
        receipt = receipts.get(ticket.ticket_id)
        if receipt is None:
            continue  # not ready yet
        done.append(ticket.id)
        if receipt.get("status") == "error":
            error = (receipt.get("details") or {}).get("error")
            if error == "DeviceNotRegistered":
                dead.setdefault(ticket.tenant_id, set()).add(ticket.token)
            else:
                logger.warning("Push receipt error: %s %s", error, receipt.get("message"))

    removed = 0
    for tenant_id, tokens in dead.items():
        users = (await db.execute(
            select(User).where(User.tenant_id == tenant_id)
        )).scalars().all()
        removed += _drop_tokens(
            [u for u in users if set(u.fcm_tokens or []) & tokens], tokens
        )
    if done:
        await db.execute(delete(PushTicket).where(PushTicket.id.in_(done)))
    await db.commit()
    if removed:
        logger.info("Removed %s dead push tokens from receipts", removed)
    return removed


async def notify_credit_approval_needed(
    db: AsyncSession,
    provider: PushProvider | None,
    *,
    tenant_id: uuid.UUID,
    order_reference: str,
    total_amount: Decimal,
    task_id: uuid.UUID,
) -> int:
    return await notify_users(
        db,
        provider,
        tenant_id=tenant_id,
        roles=APPROVER_ROLES,
        title="Credit approval needed",
        body=f"Order {order_reference} (Rs.{total_amount}) exceeds the customer's credit limit.",
        data={"type": "credit_approval", "task_id": str(task_id)},
    )


async def _rep_audience(
    db: AsyncSession, tenant_id: uuid.UUID, assigned_user_id: uuid.UUID | None
) -> tuple[list[uuid.UUID], tuple[str, ...]]:
    """The assigned rep if they are still active, otherwise every sales rep."""
    if assigned_user_id is not None:
        active = (
            await db.execute(
                select(User.id).where(
                    User.id == assigned_user_id,
                    User.tenant_id == tenant_id,
                    User.is_active.is_(True),
                )
            )
        ).scalar_one_or_none()
        if active is not None:
            return [assigned_user_id], ()
    return [], (UserRole.SALES_REP.value,)


async def notify_dispatch_task(
    db: AsyncSession,
    provider: PushProvider | None,
    *,
    tenant_id: uuid.UUID,
    order_reference: str,
    task_id: uuid.UUID,
    assigned_user_id: uuid.UUID | None,
) -> int:
    """The customer's sales rep if assigned, otherwise every sales rep."""
    if provider is None:
        return 0
    user_ids, roles = await _rep_audience(db, tenant_id, assigned_user_id)
    return await notify_users(
        db,
        provider,
        tenant_id=tenant_id,
        user_ids=user_ids,
        roles=roles,
        title="New order to dispatch",
        body=f"Order {order_reference} is confirmed and ready for dispatch.",
        data={"type": "dispatch", "task_id": str(task_id)},
    )


async def notify_escalation(
    db: AsyncSession,
    provider: PushProvider | None,
    *,
    tenant_id: uuid.UUID,
    customer_name: str,
    task_id: uuid.UUID,
    assigned_user_id: uuid.UUID | None,
) -> int:
    if provider is None:
        return 0
    user_ids, roles = await _rep_audience(db, tenant_id, assigned_user_id)
    return await notify_users(
        db,
        provider,
        tenant_id=tenant_id,
        user_ids=user_ids,
        roles=roles,
        title="Customer needs help",
        body=f"{customer_name} sent a WhatsApp message the bot couldn't handle.",
        data={"type": "escalation", "task_id": str(task_id)},
    )


async def alert_stale_sync_agents(
    db: AsyncSession,
    provider: PushProvider | None,
    *,
    stale_after: timedelta,
) -> int:
    """Alert tenant admins once per outage for sync agents that stopped heartbeating.

    ``stale_alert_sent_at`` is cleared by the next heartbeat, re-arming the alert.
    Returns the number of agents alerted.
    """
    cutoff = datetime.now(UTC) - stale_after
    agents = (
        await db.execute(
            select(SyncAgent).where(
                SyncAgent.is_revoked.is_(False),
                SyncAgent.stale_alert_sent_at.is_(None),
                or_(
                    SyncAgent.last_heartbeat_at < cutoff,
                    # Provisioned but never connected.
                    SyncAgent.last_heartbeat_at.is_(None) & (SyncAgent.created_at < cutoff),
                ),
            )
        )
    ).scalars().all()
    now = datetime.now(UTC)
    for agent in agents:
        last_seen = (
            agent.last_heartbeat_at.strftime("%d %b %H:%M UTC")
            if agent.last_heartbeat_at
            else "never"
        )
        await notify_users(
            db,
            provider,
            tenant_id=agent.tenant_id,
            roles=(UserRole.ADMIN.value,),
            title="Tally sync agent offline",
            body=(
                f"'{agent.device_name}' has not checked in (last seen: {last_seen}). "
                "Orders are not reaching TallyPrime."
            ),
            data={"type": "sync_agent_stale", "agent_id": str(agent.id)},
        )
        agent.stale_alert_sent_at = now
    if agents:
        await db.commit()
    return len(agents)
