"""inbound WhatsApp button / list reply id

Revision ID: a7c4e2f9b153
Revises: f3a6d2b8c914
Create Date: 2026-12-24 10:00:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a7c4e2f9b153"
down_revision: str | None = "f3a6d2b8c914"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "webhook_events",
        sa.Column("interactive_reply_id", sa.String(length=256), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("webhook_events", "interactive_reply_id")
