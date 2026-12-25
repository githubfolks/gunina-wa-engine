import uuid
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TenantScopedMixin, TimestampMixin, UUIDPrimaryKeyMixin


class ConversationState(StrEnum):
    IDLE = "idle"
    COLLECTING = "collecting"
    AWAITING_CONFIRMATION = "awaiting_confirmation"
    ESCALATED = "escalated"


class OrderStatus(StrEnum):
    DRAFT = "draft"
    PENDING_APPROVAL = "pending_approval"
    CONFIRMED = "confirmed"
    REJECTED = "rejected"
    SYNCED_TO_TALLY = "synced_to_tally"
    PACKED = "packed"
    DISPATCHED = "dispatched"
    DELIVERED = "delivered"
    CANCELLED = "cancelled"


class ErpSyncStatus(StrEnum):
    NOT_READY = "not_ready"
    QUEUED = "queued"
    SYNCED = "synced"
    FAILED = "failed"


class TaskType(StrEnum):
    CREDIT_APPROVAL = "credit_approval"
    DISPATCH = "dispatch"
    DELIVERY = "delivery"
    ESCALATION = "escalation"
    REGISTRATION = "registration"  # an unknown WhatsApp number asked to become a customer


class TaskStatus(StrEnum):
    OPEN = "open"
    APPROVED = "approved"
    REJECTED = "rejected"
    COMPLETED = "completed"


class Conversation(UUIDPrimaryKeyMixin, TenantScopedMixin, TimestampMixin, Base):
    __tablename__ = "conversations"
    __table_args__ = (
        UniqueConstraint("tenant_id", "customer_id", name="uq_conversations_tenant_customer"),
    )

    customer_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("customers.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    wa_thread_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    state: Mapped[str] = mapped_column(
        String(32), nullable=False, default=ConversationState.IDLE.value
    )
    draft_payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    last_customer_msg_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class WebhookEvent(UUIDPrimaryKeyMixin, TenantScopedMixin, TimestampMixin, Base):
    __tablename__ = "webhook_events"

    meta_message_id: Mapped[str] = mapped_column(
        String(128), nullable=False, unique=True, index=True
    )
    sender_phone: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    message_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    text_body: Mapped[str | None] = mapped_column(Text, nullable=True)
    media_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    media_mime_type: Mapped[str | None] = mapped_column(String(128), nullable=True)
    media_object_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Id of the button or list row the customer tapped (message_type "interactive").
    interactive_reply_id: Mapped[str | None] = mapped_column(String(256), nullable=True)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    signature_valid: Mapped[bool] = mapped_column(Boolean, nullable=False)
    processing_status: Mapped[str] = mapped_column(String(32), nullable=False, default="received")
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Processing runs started (incremented before each run), to cap retries of bad events.
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")


class Order(UUIDPrimaryKeyMixin, TenantScopedMixin, TimestampMixin, Base):
    __tablename__ = "orders"

    order_reference: Mapped[str] = mapped_column(
        String(64), nullable=False, unique=True, index=True
    )
    customer_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("customers.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default=OrderStatus.DRAFT.value, index=True
    )
    subtotal: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), nullable=False, default=Decimal("0.00")
    )
    tax_amount: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), nullable=False, default=Decimal("0.00")
    )
    total_amount: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), nullable=False, default=Decimal("0.00")
    )
    credit_limit_snapshot: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), nullable=True)
    exposure_snapshot: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), nullable=True)
    is_stale_erp_snapshot: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    erp_sync_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default=ErpSyncStatus.NOT_READY.value, index=True
    )
    tally_voucher_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    raw_input_media_urls: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    approved_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # First time a synced Tally invoice referenced this order.
    invoiced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancelled_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    cancel_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    # Cancelled in Gunina but its Sales Order exists in Tally: staff must cancel it there.
    tally_cancel_required: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )


class OrderItem(UUIDPrimaryKeyMixin, TenantScopedMixin, TimestampMixin, Base):
    __tablename__ = "order_items"

    order_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("orders.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    catalog_item_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("catalog_items.id", ondelete="RESTRICT"),
        nullable=False,
    )
    item_name_snapshot: Mapped[str] = mapped_column(String(255), nullable=False)
    quantity: Mapped[Decimal] = mapped_column(Numeric(14, 3), nullable=False)
    unit: Mapped[str] = mapped_column(String(32), nullable=False)
    unit_price: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    line_total: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)


class Task(UUIDPrimaryKeyMixin, TenantScopedMixin, TimestampMixin, Base):
    __tablename__ = "tasks"

    # Null for escalation tasks, which are about a customer rather than an order.
    order_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("orders.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    customer_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("customers.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    task_type: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    assigned_role: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    assigned_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default=TaskStatus.OPEN.value, index=True
    )
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    proof_of_delivery_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    # For registration tasks: the request from the unknown number.
    registration_request_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("registration_requests.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    acted_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    acted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Invoice(UUIDPrimaryKeyMixin, TenantScopedMixin, TimestampMixin, Base):
    __tablename__ = "invoices"
    __table_args__ = (
        # Voucher numbers can repeat across financial years; the GUID identifies the voucher.
        UniqueConstraint(
            "tenant_id", "tally_voucher_guid", name="uq_invoices_tenant_voucher_guid"
        ),
        Index(
            "uq_invoices_tenant_voucher_no_legacy",
            "tenant_id",
            "tally_voucher_no",
            unique=True,
            postgresql_where=text("tally_voucher_guid IS NULL"),
        ),
    )

    customer_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("customers.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    order_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("orders.id", ondelete="SET NULL"),
        nullable=True,
    )
    tally_voucher_no: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    tally_voucher_guid: Mapped[str | None] = mapped_column(String(128), nullable=True)
    invoice_date: Mapped[date] = mapped_column(Date, nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    # Null until a PDF is supplied (Tally's XML interface syncs data, not PDFs).
    pdf_object_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Set when the voucher disappears from Tally's export (cancelled or deleted there); its
    # orders count toward credit exposure again. Cleared if the voucher comes back.
    cancelled_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # {"lines": [{name, quantity, rate, amount, order_reference}], "charges": [{name, amount}],
    #  "order_references": [...]} from Tally, for the bill copy and for credit exposure (what
    # each order has been billed). Null for invoices synced before lines were sent.
    # none_as_null: None must be SQL NULL so a re-sync without lines keeps the stored ones.
    details: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True), nullable=True
    )
