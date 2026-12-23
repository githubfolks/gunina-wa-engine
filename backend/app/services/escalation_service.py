"""Hand-offs from the WhatsApp bot to a person."""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.catalog import Customer
from app.models.order import Task, TaskStatus, TaskType
from app.models.tenant import UserRole

MAX_NOTES_CHARS = 4000


@dataclass
class EscalationResult:
    task: Task
    created: bool


async def open_escalation_task(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    customer: Customer,
    customer_message: str,
    bot_reply: str,
) -> EscalationResult:
    """Open a follow-up task for the customer's sales rep, or add to the one already open.

    One open escalation per customer: repeated messages the bot can't handle are appended
    to it instead of flooding staff with tasks. The caller must hold the customer's
    conversation row lock (the orchestrator does), which serializes this check-then-insert.
    Only flushes; the caller commits.
    """
    entry = (
        f"[{datetime.now(UTC):%d %b %H:%M} UTC] Customer: {customer_message.strip()[:500]}\n"
        f"Bot replied: {bot_reply.strip()[:500]}"
    )
    existing = (
        await db.execute(
            select(Task)
            .where(
                Task.tenant_id == tenant_id,
                Task.customer_id == customer.id,
                Task.task_type == TaskType.ESCALATION.value,
                Task.status == TaskStatus.OPEN.value,
            )
            .order_by(Task.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if existing is not None:
        existing.notes = f"{existing.notes or ''}\n\n{entry}".strip()[-MAX_NOTES_CHARS:]
        await db.flush()
        return EscalationResult(task=existing, created=False)

    task = Task(
        tenant_id=tenant_id,
        order_id=None,
        customer_id=customer.id,
        task_type=TaskType.ESCALATION.value,
        assigned_role=UserRole.SALES_REP.value,
        assigned_user_id=customer.assigned_sales_rep_id,
        status=TaskStatus.OPEN.value,
        notes=entry,
    )
    db.add(task)
    await db.flush()
    return EscalationResult(task=task, created=True)
