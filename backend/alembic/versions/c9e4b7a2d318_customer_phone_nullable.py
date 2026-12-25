"""customers.whatsapp_phone nullable: an inactive customer's mobile released to a new ledger

Revision ID: c9e4b7a2d318
Revises: b3d8f2a6c157
Create Date: 2026-12-25 22:00:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c9e4b7a2d318"
down_revision: str | None = "b3d8f2a6c157"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.alter_column(
        "customers", "whatsapp_phone", existing_type=sa.String(length=32), nullable=True
    )


def downgrade() -> None:
    # Customers whose mobile was released have none; give them a placeholder so the column
    # can be required again (unique per tenant, never a real WhatsApp number).
    op.execute(
        "UPDATE customers SET whatsapp_phone = 'released-' || left(id::text, 8) "
        "WHERE whatsapp_phone IS NULL"
    )
    op.alter_column(
        "customers", "whatsapp_phone", existing_type=sa.String(length=32), nullable=False
    )
