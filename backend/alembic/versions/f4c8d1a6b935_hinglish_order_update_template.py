"""tenants: optional Hinglish order-update template

Revision ID: f4c8d1a6b935
Revises: e2b7c4f9a813
Create Date: 2026-12-26 12:00:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "f4c8d1a6b935"
down_revision: str | None = "e2b7c4f9a813"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "tenants",
        sa.Column("wa_order_update_template_hi", sa.String(length=512), nullable=True),
    )
    op.add_column(
        "tenants",
        sa.Column(
            "wa_template_language_hi", sa.String(length=16), server_default="hi",
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("tenants", "wa_template_language_hi")
    op.drop_column("tenants", "wa_order_update_template_hi")
