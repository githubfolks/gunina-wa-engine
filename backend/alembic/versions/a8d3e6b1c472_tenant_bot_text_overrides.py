"""tenants.bot_text_overrides: a tenant's own wording for bot replies

Revision ID: a8d3e6b1c472
Revises: f4c8d1a6b935
Create Date: 2026-12-26 13:00:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "a8d3e6b1c472"
down_revision: str | None = "f4c8d1a6b935"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "tenants",
        sa.Column(
            "bot_text_overrides", postgresql.JSONB(astext_type=sa.Text()),
            server_default="{}", nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("tenants", "bot_text_overrides")
