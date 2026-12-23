"""escalation tasks, webhook event attempt counter, order-update WhatsApp template

Revision ID: d2f7a9c4e816
Revises: b5e8a3c1d9f2
Create Date: 2026-12-23 21:00:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "d2f7a9c4e816"
down_revision: str | Sequence[str] | None = "b5e8a3c1d9f2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Escalation tasks belong to a customer, not an order.
    op.alter_column("tasks", "order_id", existing_type=postgresql.UUID(as_uuid=True), nullable=True)
    op.add_column(
        "tasks",
        sa.Column(
            "customer_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("customers.id", ondelete="CASCADE"),
            nullable=True,
        ),
    )
    op.create_index("ix_tasks_customer_id", "tasks", ["customer_id"])
    op.execute(
        "UPDATE tasks SET customer_id = orders.customer_id "
        "FROM orders WHERE orders.id = tasks.order_id"
    )

    op.add_column(
        "webhook_events",
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
    )

    op.add_column(
        "tenants", sa.Column("wa_order_update_template", sa.String(512), nullable=True)
    )
    op.add_column(
        "tenants",
        sa.Column(
            "wa_template_language", sa.String(16), nullable=False, server_default="en"
        ),
    )


def downgrade() -> None:
    op.drop_column("tenants", "wa_template_language")
    op.drop_column("tenants", "wa_order_update_template")
    op.drop_column("webhook_events", "attempts")
    op.drop_index("ix_tasks_customer_id", table_name="tasks")
    op.drop_column("tasks", "customer_id")
    op.execute("DELETE FROM tasks WHERE order_id IS NULL")
    op.alter_column(
        "tasks", "order_id", existing_type=postgresql.UUID(as_uuid=True), nullable=False
    )
