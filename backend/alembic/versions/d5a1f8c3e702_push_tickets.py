"""push_tickets: Expo tickets waiting for their receipts (dead device tokens)

Revision ID: d5a1f8c3e702
Revises: c9e4b7a2d318
Create Date: 2026-12-26 10:00:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "d5a1f8c3e702"
down_revision: str | None = "c9e4b7a2d318"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "push_tickets",
        sa.Column("ticket_id", sa.String(length=64), nullable=False),
        sa.Column("token", sa.String(length=512), nullable=False),
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("ticket_id"),
    )
    op.create_index(op.f("ix_push_tickets_tenant_id"), "push_tickets", ["tenant_id"])


def downgrade() -> None:
    op.drop_index(op.f("ix_push_tickets_tenant_id"), table_name="push_tickets")
    op.drop_table("push_tickets")
