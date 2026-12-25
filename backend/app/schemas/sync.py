import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field, model_validator


class InboundCatalogItemPayload(BaseModel):
    sku: str = Field(..., min_length=1, max_length=128)
    tally_item_guid: str | None = Field(default=None, max_length=128)
    tally_item_name: str = Field(..., min_length=1, max_length=255)
    aliases: list[str] = Field(default_factory=list)
    unit: str = Field(default="PCS", max_length=32)
    base_price: Decimal = Field(..., ge=Decimal("0.00"))
    gst_rate: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0.00"))
    stock_qty: Decimal = Field(default=Decimal("0.000"))
    is_active: bool = True
    # HSN/SAC code from the stock item's GST details, printed on bill copies.
    hsn_code: str | None = Field(default=None, max_length=32)


class InboundCatalogBatchRequest(BaseModel):
    items: list[InboundCatalogItemPayload] = Field(..., min_length=1, max_length=1000)


class InboundCustomerPayload(BaseModel):
    whatsapp_phone: str = Field(..., min_length=8, max_length=32)
    name: str = Field(..., min_length=1, max_length=255)
    tally_ledger_guid: str | None = Field(default=None, max_length=128)
    tally_ledger_name: str | None = Field(default=None, max_length=255)
    credit_limit: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0.00"))
    ledger_balance: Decimal = Field(default=Decimal("0.00"))
    # From the ledger's GST and mailing details, printed on bill copies.
    gstin: str | None = Field(default=None, max_length=32)
    address: str | None = Field(default=None, max_length=1000)


class InboundCustomerBatchRequest(BaseModel):
    customers: list[InboundCustomerPayload] = Field(..., min_length=1, max_length=1000)


# Sent once per sync cycle after a complete export: everything Tally has now. Active rows
# that aren't listed are deactivated (with a guard against an incomplete list).
MAX_COMPLETE_LIST = 100_000


class InboundCatalogCompleteRequest(BaseModel):
    skus: list[str] = Field(..., min_length=1, max_length=MAX_COMPLETE_LIST)


class InboundCustomersCompleteRequest(BaseModel):
    # Ledgers are matched by GUID; customers saved without one are matched by phone.
    tally_ledger_guids: list[str] = Field(default_factory=list, max_length=MAX_COMPLETE_LIST)
    whatsapp_phones: list[str] = Field(..., min_length=1, max_length=MAX_COMPLETE_LIST)


class InboundInvoiceLine(BaseModel):
    """An item line as Tally shows it (quantity and rate are Tally's text, e.g. "2 TIN",
    "600.00/TIN")."""

    name: str = Field(..., min_length=1, max_length=255)
    quantity: str = Field(default="", max_length=64)
    rate: str = Field(default="", max_length=64)
    amount: Decimal
    # The Sales Order this line was billed against, when Tally records it per line.
    order_reference: str | None = Field(default=None, max_length=64)
    hsn: str | None = Field(default=None, max_length=32)


class InboundInvoiceCharge(BaseModel):
    """Any other ledger line (GST, freight, discount, round-off); negative reduces the bill."""

    name: str = Field(..., min_length=1, max_length=255)
    amount: Decimal


class InboundInvoicePayload(BaseModel):
    """A Tally sales invoice. The customer is matched by ledger name (or phone); the
    invoice is linked to every Gunina order whose reference it carries."""

    tally_voucher_no: str = Field(..., min_length=1, max_length=128)
    # Identifies the voucher across financial years (numbers can restart each year).
    tally_voucher_guid: str | None = Field(default=None, max_length=128)
    invoice_date: date
    amount: Decimal = Field(..., ge=Decimal("0.00"))
    tally_ledger_name: str | None = Field(default=None, min_length=1, max_length=255)
    customer_whatsapp_phone: str | None = Field(default=None, min_length=8, max_length=32)
    order_references: list[str] = Field(default_factory=list, max_length=50)
    order_reference: str | None = Field(default=None, max_length=64)  # legacy single ref
    # Item and charge lines, used to generate a bill copy PDF for customers.
    lines: list[InboundInvoiceLine] = Field(default_factory=list, max_length=500)
    charges: list[InboundInvoiceCharge] = Field(default_factory=list, max_length=50)
    # The GSTIN on the voucher (the customer's, as billed).
    party_gstin: str | None = Field(default=None, max_length=32)
    # Optional: Tally's XML interface cannot render PDFs. ~10 MB once decoded.
    pdf_base64: str | None = Field(default=None, min_length=10, max_length=14_000_000)

    @model_validator(mode="after")
    def _needs_customer_key(self) -> "InboundInvoicePayload":
        if not self.tally_ledger_name and not self.customer_whatsapp_phone:
            raise ValueError("tally_ledger_name or customer_whatsapp_phone is required")
        return self

    def all_order_references(self) -> list[str]:
        refs = [*self.order_references, *([self.order_reference] if self.order_reference else [])]
        return sorted({r.strip() for r in refs if r and r.strip()})


class InboundInvoiceVoucherKey(BaseModel):
    tally_voucher_no: str = Field(..., min_length=1, max_length=128)
    tally_voucher_guid: str | None = Field(default=None, max_length=128)


class InboundInvoicesCompleteRequest(BaseModel):
    """Every sales invoice Tally has dated from_date..to_date (the agent's export window).
    Stored invoices in that window that aren't listed were cancelled or deleted in Tally.
    May be empty: a window with no invoices is normal."""

    from_date: date
    to_date: date
    vouchers: list[InboundInvoiceVoucherKey] = Field(
        default_factory=list, max_length=MAX_COMPLETE_LIST
    )

    @model_validator(mode="after")
    def _window(self) -> "InboundInvoicesCompleteRequest":
        if not timedelta(0) <= self.to_date - self.from_date <= timedelta(days=366):
            raise ValueError("to_date must be on or after from_date, at most 366 days later")
        return self


class InboundInvoiceBatchRequest(BaseModel):
    # Small batches: each invoice may carry a PDF of up to ~10 MB.
    invoices: list[InboundInvoicePayload] = Field(..., min_length=1, max_length=100)


class InboundSyncSummary(BaseModel):
    processed: int
    failed: int
    errors: list[str] = Field(default_factory=list)


class OutboundOrderItemPayload(BaseModel):
    sku: str
    tally_item_name: str
    quantity: Decimal
    unit: str
    unit_price: Decimal
    line_total: Decimal


class OutboundOrderPayload(BaseModel):
    order_id: uuid.UUID
    order_reference: str
    order_date: datetime
    customer_name: str
    tally_ledger_name: str
    tally_ledger_guid: str | None
    total_amount: Decimal
    items: list[OutboundOrderItemPayload]


class OutboundOrderAckRequest(BaseModel):
    status: Literal["synced", "failed"]
    tally_voucher_id: str | None = Field(default=None, max_length=128)
    error_message: str | None = Field(default=None, max_length=1000)


class OutboundOrderAckResponse(BaseModel):
    order_reference: str
    order_status: str
    erp_sync_status: str
    tally_voucher_id: str | None
