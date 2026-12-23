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
    order_id: uuid.UUID
    task_type: str
    assigned_role: str
    assigned_user_id: uuid.UUID | None
    status: str
    notes: str | None
    acted_by: uuid.UUID | None
    acted_at: datetime | None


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


class TaskDecisionResponse(BaseModel):
    task: TaskRead
    order: OrderRead
