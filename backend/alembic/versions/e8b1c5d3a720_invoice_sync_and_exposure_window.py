"""invoice sync from Tally (voucher GUID, optional PDF, order link) and exposure window

Revision ID: e8b1c5d3a720
Revises: d2f7a9c4e816
Create Date: 2026-12-24 10:00:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e8b1c5d3a720"
down_revision: str | Sequence[str] | None = "d2f7a9c4e816"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Tally voucher numbers can repeat (numbering restarts each financial year), so an
    # invoice is identified by its voucher GUID; the number stays unique only for legacy
    # rows without one.
    op.add_column("invoices", sa.Column("tally_voucher_guid", sa.String(128), nullable=True))
    op.drop_constraint("uq_invoices_tenant_voucher_no", "invoices", type_="unique")
    op.create_unique_constraint(
        "uq_invoices_tenant_voucher_guid", "invoices", ["tenant_id", "tally_voucher_guid"]
    )
    op.create_index(
        "uq_invoices_tenant_voucher_no_legacy",
        "invoices",
        ["tenant_id", "tally_voucher_no"],
        unique=True,
        postgresql_where=sa.text("tally_voucher_guid IS NULL"),
    )
    # Invoice data syncs from Tally's XML interface, which cannot render PDFs.
    op.alter_column("invoices", "pdf_object_key", existing_type=sa.Text(), nullable=True)

    # When the order was first seen on a synced Tally invoice.
    op.add_column(
        "orders", sa.Column("invoiced_at", sa.DateTime(timezone=True), nullable=True)
    )
    # Orders already in Tally stop counting toward credit exposure after this many days
    # even if no invoice against them is seen (invoices raised without picking the order).
    op.add_column(
        "tenants",
        sa.Column("exposure_max_days", sa.Integer(), nullable=False, server_default="30"),
    )


def downgrade() -> None:
    op.drop_column("tenants", "exposure_max_days")
    op.drop_column("orders", "invoiced_at")
    op.execute("DELETE FROM invoices WHERE pdf_object_key IS NULL")
    op.alter_column("invoices", "pdf_object_key", existing_type=sa.Text(), nullable=False)
    op.drop_index("uq_invoices_tenant_voucher_no_legacy", table_name="invoices")
    op.drop_constraint("uq_invoices_tenant_voucher_guid", "invoices", type_="unique")
    op.execute(
        "DELETE FROM invoices a USING invoices b WHERE a.tenant_id = b.tenant_id "
        "AND a.tally_voucher_no = b.tally_voucher_no AND a.created_at < b.created_at"
    )
    op.create_unique_constraint(
        "uq_invoices_tenant_voucher_no", "invoices", ["tenant_id", "tally_voucher_no"]
    )
    op.drop_column("invoices", "tally_voucher_guid")
