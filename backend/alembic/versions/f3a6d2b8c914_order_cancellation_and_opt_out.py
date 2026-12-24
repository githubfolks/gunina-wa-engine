"""order cancellation (incl. Tally follow-up flag) and WhatsApp opt-out

Revision ID: f3a6d2b8c914
Revises: e8b1c5d3a720
Create Date: 2026-12-23 12:00:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "f3a6d2b8c914"
down_revision: str | None = "e8b1c5d3a720"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("orders", sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("orders", sa.Column("cancelled_by", sa.UUID(), nullable=True))
    op.create_foreign_key(
        "fk_orders_cancelled_by_users", "orders", "users", ["cancelled_by"], ["id"],
        ondelete="SET NULL",
    )
    op.add_column("orders", sa.Column("cancel_reason", sa.String(length=500), nullable=True))
    op.add_column(
        "orders",
        sa.Column(
            "tally_cancel_required", sa.Boolean(), nullable=False, server_default="false"
        ),
    )
    op.add_column(
        "customers", sa.Column("wa_opted_out_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("customers", "wa_opted_out_at")
    op.drop_column("orders", "tally_cancel_required")
    op.drop_column("orders", "cancel_reason")
    op.drop_constraint("fk_orders_cancelled_by_users", "orders", type_="foreignkey")
    op.drop_column("orders", "cancelled_by")
    op.drop_column("orders", "cancelled_at")
