"""customers.is_active: deactivated when the ledger is no longer in Tally

Revision ID: a7c3e9f1d254
Revises: c4e8a1d7f259
Create Date: 2026-12-25 18:30:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a7c3e9f1d254"
down_revision: str | None = "c4e8a1d7f259"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "customers",
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default="true"),
    )


def downgrade() -> None:
    op.drop_column("customers", "is_active")
