import uuid

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_approver, get_current_user
from app.core.database import get_db
from app.models.order import Order, Task
from app.models.tenant import User
from app.schemas.order import OrderRead, TaskActionRequest, TaskDecisionResponse, TaskRead
from app.services.order_engine import approve_credit_task, reject_credit_task

router = APIRouter(tags=["orders-and-tasks"])


@router.get("/tasks", response_model=list[TaskRead])
async def list_tasks(
    task_type: str | None = Query(default=None),
    task_status: str | None = Query(default=None, alias="status"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[TaskRead]:
    stmt = select(Task).where(Task.tenant_id == current_user.tenant_id)
    if task_type:
        stmt = stmt.where(Task.task_type == task_type)
    if task_status:
        stmt = stmt.where(Task.status == task_status)
    stmt = stmt.order_by(Task.created_at.desc())
    tasks = (await db.execute(stmt)).scalars().all()
    return [TaskRead.model_validate(t) for t in tasks]


@router.post("/tasks/{task_id}/approve", response_model=TaskDecisionResponse)
async def approve_task(
    task_id: uuid.UUID,
    payload: TaskActionRequest | None = None,
    current_approver: User = Depends(get_current_approver),
    db: AsyncSession = Depends(get_db),
) -> TaskDecisionResponse:
    task, order = await approve_credit_task(
        db,
        actor=current_approver,
        task_id=task_id,
        notes=payload.notes if payload else None,
    )
    return TaskDecisionResponse(
        task=TaskRead.model_validate(task),
        order=OrderRead.model_validate(order),
    )


@router.post("/tasks/{task_id}/reject", response_model=TaskDecisionResponse)
async def reject_task(
    task_id: uuid.UUID,
    payload: TaskActionRequest | None = None,
    current_approver: User = Depends(get_current_approver),
    db: AsyncSession = Depends(get_db),
) -> TaskDecisionResponse:
    task, order = await reject_credit_task(
        db,
        actor=current_approver,
        task_id=task_id,
        notes=payload.notes if payload else None,
    )
    return TaskDecisionResponse(
        task=TaskRead.model_validate(task),
        order=OrderRead.model_validate(order),
    )


@router.get("/orders", response_model=list[OrderRead])
async def list_orders(
    order_status: str | None = Query(default=None, alias="status"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[OrderRead]:
    stmt = select(Order).where(Order.tenant_id == current_user.tenant_id)
    if order_status:
        stmt = stmt.where(Order.status == order_status)
    stmt = stmt.order_by(Order.created_at.desc())
    orders = (await db.execute(stmt)).scalars().all()
    return [OrderRead.model_validate(o) for o in orders]
