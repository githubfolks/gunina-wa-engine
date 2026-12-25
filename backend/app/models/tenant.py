import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TenantScopedMixin, TimestampMixin, UUIDPrimaryKeyMixin


class UserRole(StrEnum):
    ADMIN = "admin"
    MANAGER = "manager"
    SALES_REP = "sales_rep"
    DELIVERY_RIDER = "delivery_rider"
    DEALER = "dealer"


class ErpType(StrEnum):
    TALLY_PRIME = "tally_prime"
    BUSY = "busy"
    MARG = "marg"


class Tenant(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "tenants"

    name: Mapped[str] = mapped_column(String(200), nullable=False)
    slug: Mapped[str] = mapped_column(String(100), nullable=False, unique=True, index=True)
    erp_type: Mapped[str] = mapped_column(
        String(32), nullable=False, default=ErpType.TALLY_PRIME.value
    )
    stale_sync_threshold_min: Mapped[int] = mapped_column(Integer, nullable=False, default=5)
    tax_mode: Mapped[str] = mapped_column(
        String(32), nullable=False, default="exclusive_tally_computed"
    )
    wa_phone_number_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    wa_access_token_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    wa_app_secret_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    wa_verify_token_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    branding_config: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    # The tenant's own wording for bot replies: {text key: {"en": ..., "hi": ...}}; keys and
    # languages not set use the defaults in bot_text.py.
    bot_text_overrides: Mapped[dict[str, dict[str, str]]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default="{}"
    )
    # Meta-approved template for order updates sent outside WhatsApp's 24h reply window.
    wa_order_update_template: Mapped[str | None] = mapped_column(String(512), nullable=True)
    wa_template_language: Mapped[str] = mapped_column(
        String(16), nullable=False, default="en", server_default="en"
    )
    # Optional second template in Hinglish, sent to customers who reply in Hinglish.
    wa_order_update_template_hi: Mapped[str | None] = mapped_column(String(512), nullable=True)
    wa_template_language_hi: Mapped[str] = mapped_column(
        String(16), nullable=False, default="hi", server_default="hi"
    )
    # Orders already written to Tally keep counting toward credit exposure until invoiced,
    # but at most this many days (covers invoices raised without picking the Sales Order).
    exposure_max_days: Mapped[int] = mapped_column(
        Integer, nullable=False, default=30, server_default="30"
    )
    # Printed on bill copies (Tally's XML export doesn't carry the company's own details).
    business_address: Mapped[str | None] = mapped_column(Text, nullable=True)
    business_gstin: Mapped[str | None] = mapped_column(String(15), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class User(UUIDPrimaryKeyMixin, TenantScopedMixin, TimestampMixin, Base):
    __tablename__ = "users"
    __table_args__ = (
        UniqueConstraint("tenant_id", "email", name="uq_users_tenant_email"),
        UniqueConstraint("tenant_id", "phone", name="uq_users_tenant_phone"),
    )

    email: Mapped[str] = mapped_column(String(255), nullable=False)
    phone: Mapped[str] = mapped_column(String(32), nullable=False)
    full_name: Mapped[str] = mapped_column(String(200), nullable=False)
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    role: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    fcm_tokens: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class PushTicket(UUIDPrimaryKeyMixin, TenantScopedMixin, TimestampMixin, Base):
    """An Expo push ticket waiting for its receipt. Expo reports most dead device tokens only
    in the receipt (about 15 minutes after sending), so the token is kept with the ticket."""

    __tablename__ = "push_tickets"

    ticket_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    token: Mapped[str] = mapped_column(String(512), nullable=False)


class SyncAgent(UUIDPrimaryKeyMixin, TenantScopedMixin, TimestampMixin, Base):
    __tablename__ = "sync_agents"

    device_name: Mapped[str] = mapped_column(String(200), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    agent_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    tally_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_heartbeat_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_inbound_sync_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_outbound_sync_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    is_revoked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Set when admins were alerted that this agent went stale; cleared on the next heartbeat
    # so each outage alerts exactly once.
    stale_alert_sent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class RefreshToken(TenantScopedMixin, TimestampMixin, Base):
    """Server-side record of an issued refresh token (id = the JWT's jti).

    Refreshing rotates the token (old row revoked, new row issued); presenting a token that
    was already rotated away means it leaked, so the user's whole token family is revoked.
    """

    __tablename__ = "refresh_tokens"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    replaced_by_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
