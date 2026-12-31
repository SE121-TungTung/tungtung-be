"""Add pending_approval and rejected values to enrollment_status enum.

Revision ID: d4e8a1c3f902
Revises: cb6f0a12d4eb
Create Date: 2026-12-31
"""

from alembic import op

# revision identifiers, used by Alembic.
revision = "d4e8a1c3f902"
down_revision = "cb6f0a12d4eb"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE enrollment_status ADD VALUE IF NOT EXISTS 'pending_approval'")
        op.execute("ALTER TYPE enrollment_status ADD VALUE IF NOT EXISTS 'rejected'")


def downgrade() -> None:
    # Postgres ENUM values cannot be removed safely without recreating the type.
    pass
