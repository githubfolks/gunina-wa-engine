"""customer bot reply language (English / Hinglish)

Revision ID: b9d2f4a6c381
Revises: a7c4e2f9b153
Create Date: 2026-12-24 14:00:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b9d2f4a6c381"
down_revision: str | None = "a7c4e2f9b153"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("customers", sa.Column("reply_language", sa.String(length=8), nullable=True))
    op.add_column(
        "customers", sa.Column("reply_language_source", sa.String(length=16), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("customers", "reply_language_source")
    op.drop_column("customers", "reply_language")
