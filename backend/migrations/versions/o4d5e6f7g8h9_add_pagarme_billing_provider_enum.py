"""add pagarme value to billingprovider enum

Revision ID: o4d5e6f7g8h9
Revises: n3c4d5e6f7g8
Create Date: 2026-12-16

The BillingProvider Python enum gained the "pagarme" value in Sprint 0
(the Pagar.me billing provider). PostgreSQL enum types do not pick up
new values automatically, so production databases still reject
billing_provider='pagarme' until the type is extended.

SQLite stores enums as VARCHAR + CHECK and is managed by create_all in
tests, so this migration only acts on PostgreSQL (same dialect guard
pattern as j0e1f2g3h4i5, which created the type).
"""
from alembic import op
import sqlalchemy as sa


revision = "o4d5e6f7g8h9"
down_revision = "n3c4d5e6f7g8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        # ALTER TYPE ... ADD VALUE cannot run inside a transaction block
        # on PostgreSQL < 12, and a value added inside a transaction
        # cannot be used by that same transaction — run it in an
        # autocommit block (the migration itself writes nothing else).
        with op.get_context().autocommit_block():
            op.execute(
                "ALTER TYPE billingprovider ADD VALUE IF NOT EXISTS 'pagarme'"
            )


def downgrade() -> None:
    # PostgreSQL has no ALTER TYPE ... DROP VALUE: an enum value cannot
    # be removed once added. Downgrading is therefore a no-op — the
    # application simply stops writing 'pagarme' when the Pagar.me
    # billing provider is not selected.
    pass
