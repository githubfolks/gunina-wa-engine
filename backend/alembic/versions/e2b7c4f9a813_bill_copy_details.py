"""bill copy details: distributor address/GSTIN, customer GSTIN/address, item HSN

Revision ID: e2b7c4f9a813
Revises: d5a1f8c3e702
Create Date: 2026-12-26 11:00:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e2b7c4f9a813"
down_revision: str | None = "d5a1f8c3e702"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("tenants", sa.Column("business_address", sa.Text(), nullable=True))
    op.add_column("tenants", sa.Column("business_gstin", sa.String(length=15), nullable=True))
    op.add_column("customers", sa.Column("gstin", sa.String(length=15), nullable=True))
    op.add_column("customers", sa.Column("address", sa.Text(), nullable=True))
    op.add_column("catalog_items", sa.Column("hsn_code", sa.String(length=8), nullable=True))


def downgrade() -> None:
    op.drop_column("catalog_items", "hsn_code")
    op.drop_column("customers", "address")
    op.drop_column("customers", "gstin")
    op.drop_column("tenants", "business_gstin")
    op.drop_column("tenants", "business_address")
