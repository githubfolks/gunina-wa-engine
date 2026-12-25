import uuid
from datetime import datetime
from decimal import Decimal

from pgvector.sqlalchemy import Vector
from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Numeric, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import ARRAY, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TenantScopedMixin, TimestampMixin, UUIDPrimaryKeyMixin

EMBEDDING_DIM = 768


class Customer(UUIDPrimaryKeyMixin, TenantScopedMixin, TimestampMixin, Base):
    __tablename__ = "customers"
    __table_args__ = (
        UniqueConstraint("tenant_id", "whatsapp_phone", name="uq_customers_tenant_wa_phone"),
    )

    # Null once the ledger was deleted in Tally and a new ledger took over its mobile number
    # (the release is in the audit log).
    whatsapp_phone: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    tally_ledger_guid: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    tally_ledger_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    credit_limit: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), nullable=False, default=Decimal("0.00")
    )
    ledger_balance: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), nullable=False, default=Decimal("0.00")
    )
    assigned_sales_rep_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # False once the ledger is no longer in Tally's Sundry Debtors list (deleted, moved, or its
    # mobile removed); set again when it comes back. The bot treats inactive customers as
    # unregistered.
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    # Customer replied STOP: no proactive WhatsApp messages (order updates, templates).
    wa_opted_out_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Bot reply language: "en" or "hi" (Hinglish); null until detected (English meanwhile).
    reply_language: Mapped[str | None] = mapped_column(String(8), nullable=True)
    # Who set it: "auto" (detected; may change with later messages), "customer" or "staff"
    # (a choice; detection never overrides it).
    reply_language_source: Mapped[str | None] = mapped_column(String(16), nullable=True)


class CatalogItem(UUIDPrimaryKeyMixin, TenantScopedMixin, TimestampMixin, Base):
    __tablename__ = "catalog_items"
    __table_args__ = (
        UniqueConstraint("tenant_id", "sku", name="uq_catalog_items_tenant_sku"),
        Index(
            "ix_catalog_items_embedding_hnsw",
            "embedding",
            postgresql_using="hnsw",
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
    )

    sku: Mapped[str] = mapped_column(String(128), nullable=False)
    tally_item_guid: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    tally_item_name: Mapped[str] = mapped_column(String(255), nullable=False)
    aliases: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False, default=list)
    unit: Mapped[str] = mapped_column(String(32), nullable=False, default="PCS")
    base_price: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    gst_rate: Mapped[Decimal] = mapped_column(
        Numeric(5, 2), nullable=False, default=Decimal("0.00")
    )
    stock_qty: Mapped[Decimal] = mapped_column(
        Numeric(14, 3), nullable=False, default=Decimal("0.000")
    )
    embedding: Mapped[list[float] | None] = mapped_column(Vector(EMBEDDING_DIM), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class StorePolicy(UUIDPrimaryKeyMixin, TenantScopedMixin, TimestampMixin, Base):
    __tablename__ = "store_policies"
    __table_args__ = (
        Index(
            "ix_store_policies_embedding_hnsw",
            "embedding",
            postgresql_using="hnsw",
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
    )

    title: Mapped[str] = mapped_column(String(200), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    embedding: Mapped[list[float] | None] = mapped_column(Vector(EMBEDDING_DIM), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
