"""unique invoice voucher number per tenant

Revision ID: 9d41f0c6e2a7
Revises: 7c3e9d2a4b10
Create Date: 2026-12-23 16:00:00.000000

"""
from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "9d41f0c6e2a7"
down_revision: str | Sequence[str] | None = "7c3e9d2a4b10"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Agent retries re-inserted the same voucher. Keep the most recently synced row.
    op.execute(
        """
        DELETE FROM invoices i
        USING invoices newer
        WHERE i.tenant_id = newer.tenant_id
          AND i.tally_voucher_no = newer.tally_voucher_no
          AND (i.created_at, i.id) < (newer.created_at, newer.id)
        """
    )
    op.create_unique_constraint(
        "uq_invoices_tenant_voucher_no", "invoices", ["tenant_id", "tally_voucher_no"]
    )


def downgrade() -> None:
    op.drop_constraint("uq_invoices_tenant_voucher_no", "invoices", type_="unique")
