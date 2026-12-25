import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, computed_field


class TenantBrandingResponse(BaseModel):
    tenant_slug: str
    tenant_name: str
    branding: dict[str, Any]


class RegisterDeviceTokenRequest(BaseModel):
    fcm_token: str = Field(..., min_length=10, max_length=512)


class CustomerLedgerRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    whatsapp_phone: str | None  # None: released to a new ledger after a Tally deletion
    name: str
    tally_ledger_name: str | None
    credit_limit: Decimal
    ledger_balance: Decimal
    last_synced_at: datetime | None
    assigned_sales_rep_id: uuid.UUID | None = None
    reply_language: str | None = None
    reply_language_source: str | None = None
    # False when the ledger is no longer in Tally.
    is_active: bool = True


class AssignSalesRepRequest(BaseModel):
    sales_rep_id: uuid.UUID | None  # None unassigns


class SetReplyLanguageRequest(BaseModel):
    # None goes back to automatic detection.
    reply_language: Literal["en", "hi"] | None


class InvoiceRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    customer_id: uuid.UUID
    order_id: uuid.UUID | None
    tally_voucher_no: str
    invoice_date: date
    amount: Decimal
    pdf_object_key: str | None = Field(default=None, exclude=True)
    details: dict[str, Any] | None = Field(default=None, exclude=True)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def has_pdf(self) -> bool:
        """An uploaded PDF, or Tally lines to generate a bill copy from."""
        return bool(self.pdf_object_key or self.details)


class InvoiceDownloadLink(BaseModel):
    download_path: str  # relative to the API base URL
    expires_in_seconds: int


class TaskStatusUpdateRequest(BaseModel):
    """Dispatch tasks: send ``order_status`` to move the order forward; the task completes
    when the order is delivered (``status`` is ignored). Escalation tasks: send
    ``status: completed`` (with notes)."""

    status: Literal["completed"] | None = None
    order_status: Literal["packed", "dispatched", "delivered"] | None = None
    proof_of_delivery_url: str | None = Field(default=None, max_length=512)
    notes: str | None = Field(default=None, max_length=500)
