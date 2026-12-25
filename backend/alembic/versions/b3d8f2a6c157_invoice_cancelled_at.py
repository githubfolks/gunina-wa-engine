"""invoices.cancelled_at: the voucher was cancelled or deleted in Tally

Revision ID: b3d8f2a6c157
Revises: a7c3e9f1d254
Create Date: 2026-12-25 20:00:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b3d8f2a6c157"
down_revision: str | None = "a7c3e9f1d254"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "invoices", sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("invoices", "cancelled_at")
