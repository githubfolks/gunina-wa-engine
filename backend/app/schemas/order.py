import uuid
from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field


class TaskActionRequest(BaseModel):
    notes: str | None = Field(default=None, max_length=500)


class TaskRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    tenant_id: uuid.UUID
    order_id: uuid.UUID | None  # None for escalation tasks
    customer_id: uuid.UUID | None
    task_type: str
    assigned_role: str
    assigned_user_id: uuid.UUID | None
    status: str
    notes: str | None
    acted_by: uuid.UUID | None
    acted_at: datetime | None
    created_at: datetime
    # Context for the task list (filled by /tasks; None elsewhere).
    order_reference: str | None = None
    order_status: str | None = None
    customer_name: str | None = None
    customer_phone: str | None = None


class OrderRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    tenant_id: uuid.UUID
    order_reference: str
    customer_id: uuid.UUID
    status: str
    subtotal: Decimal
    tax_amount: Decimal
    total_amount: Decimal
    credit_limit_snapshot: Decimal | None
    exposure_snapshot: Decimal | None
    is_stale_erp_snapshot: bool
    erp_sync_status: str
    tally_voucher_id: str | None
    approved_by: uuid.UUID | None
    approved_at: datetime | None
    created_at: datetime | None = None
    cancelled_at: datetime | None = None
    cancel_reason: str | None = None
    tally_cancel_required: bool = False
    customer_name: str | None = None


class OrderCancelRequest(BaseModel):
    reason: str = Field(..., min_length=3, max_length=500)


class TaskDecisionResponse(BaseModel):
    task: TaskRead
    order: OrderRead
