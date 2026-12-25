"""registration_requests: unknown WhatsApp numbers asking to become customers

Revision ID: b6f2a9d4e851
Revises: a8d3e6b1c472
Create Date: 2026-12-26 14:00:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "b6f2a9d4e851"
down_revision: str | None = "a8d3e6b1c472"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

FK_TASK_REGISTRATION = "fk_tasks_registration_request_id"


def upgrade() -> None:
    op.create_table(
        "registration_requests",
        sa.Column("whatsapp_phone", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("shop_name", sa.String(length=255), nullable=True),
        sa.Column("city", sa.String(length=255), nullable=True),
        sa.Column("gstin", sa.String(length=15), nullable=True),
        sa.Column("details", sa.Text(), nullable=True),
        sa.Column("language", sa.String(length=8), nullable=True),
        sa.Column("last_message_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("customer_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("decided_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decline_reason", sa.Text(), nullable=True),
        sa.Column("announced_at", sa.DateTime(timezone=True), nullable=True),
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
        sa.ForeignKeyConstraint(["customer_id"], ["customers.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["decided_by"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("tenant_id", "whatsapp_phone", name="uq_registration_tenant_phone"),
    )
    op.create_index(
        op.f("ix_registration_requests_status"), "registration_requests", ["status"]
    )
    op.create_index(
        op.f("ix_registration_requests_tenant_id"), "registration_requests", ["tenant_id"]
    )
    op.add_column(
        "tasks",
        sa.Column("registration_request_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_index(
        op.f("ix_tasks_registration_request_id"), "tasks", ["registration_request_id"]
    )
    op.create_foreign_key(
        FK_TASK_REGISTRATION, "tasks", "registration_requests",
        ["registration_request_id"], ["id"], ondelete="CASCADE",
    )


def downgrade() -> None:
    op.drop_constraint(FK_TASK_REGISTRATION, "tasks", type_="foreignkey")
    op.drop_index(op.f("ix_tasks_registration_request_id"), table_name="tasks")
    op.drop_column("tasks", "registration_request_id")
    op.drop_index(op.f("ix_registration_requests_tenant_id"), table_name="registration_requests")
    op.drop_index(op.f("ix_registration_requests_status"), table_name="registration_requests")
    op.drop_table("registration_requests")
