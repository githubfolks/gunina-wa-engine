"""conversation uniqueness and customer phone normalization

Revision ID: 7c3e9d2a4b10
Revises: 23a0647767bc
Create Date: 2026-12-23 14:00:00.000000

"""
from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "7c3e9d2a4b10"
down_revision: str | Sequence[str] | None = "23a0647767bc"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 1. Concurrent first messages could create several conversations per customer, after which
    #    every lookup crashed. Keep the oldest conversation per (tenant, customer).
    op.execute(
        """
        DELETE FROM conversations c
        USING conversations keep
        WHERE c.tenant_id = keep.tenant_id
          AND c.customer_id = keep.customer_id
          AND (c.created_at, c.id) > (keep.created_at, keep.id)
        """
    )
    op.create_unique_constraint(
        "uq_conversations_tenant_customer", "conversations", ["tenant_id", "customer_id"]
    )

    # 2. Normalize customer phones to WhatsApp wire format (country code + number). Rows are
    #    only rewritten when no row with the normalized number already exists for the tenant.
    #    The default country code (91) matches Settings.default_phone_country_code.
    op.execute(
        """
        UPDATE customers c
        SET whatsapp_phone = '91' || regexp_replace(
            regexp_replace(c.whatsapp_phone, '\\D', '', 'g'), '^0', '')
        WHERE regexp_replace(c.whatsapp_phone, '\\D', '', 'g') ~ '^0?[0-9]{10}$'
          AND NOT EXISTS (
            SELECT 1 FROM customers o
            WHERE o.tenant_id = c.tenant_id
              AND o.whatsapp_phone = '91' || regexp_replace(
                  regexp_replace(c.whatsapp_phone, '\\D', '', 'g'), '^0', '')
          )
        """
    )
    op.execute(
        """
        UPDATE customers c
        SET whatsapp_phone = regexp_replace(c.whatsapp_phone, '\\D', '', 'g')
        WHERE c.whatsapp_phone ~ '\\D'
          AND NOT EXISTS (
            SELECT 1 FROM customers o
            WHERE o.tenant_id = c.tenant_id
              AND o.whatsapp_phone = regexp_replace(c.whatsapp_phone, '\\D', '', 'g')
          )
        """
    )


def downgrade() -> None:
    # Phone normalization is not reversible; only the constraint is dropped.
    op.drop_constraint("uq_conversations_tenant_customer", "conversations", type_="unique")
