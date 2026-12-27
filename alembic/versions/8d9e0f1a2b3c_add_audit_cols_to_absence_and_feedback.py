"""add audit columns created_by and updated_by to absence_requests and session_feedbacks

Revision ID: 8d9e0f1a2b3c
Revises: 7c8d9e0f1a2b
Create Date: 2026-12-27
"""
from alembic import op


# revision identifiers, used by Alembic.
revision = "8d9e0f1a2b3c"
down_revision = "7c8d9e0f1a2b"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE absence_requests
            ADD COLUMN IF NOT EXISTS created_by UUID,
            ADD COLUMN IF NOT EXISTS updated_by UUID;
        """
    )
    op.execute(
        """
        ALTER TABLE session_feedbacks
            ADD COLUMN IF NOT EXISTS created_by UUID,
            ADD COLUMN IF NOT EXISTS updated_by UUID;
        """
    )


def downgrade() -> None:
    op.execute(
        """
        ALTER TABLE session_feedbacks
            DROP COLUMN IF EXISTS updated_by,
            DROP COLUMN IF EXISTS created_by;
        """
    )
    op.execute(
        """
        ALTER TABLE absence_requests
            DROP COLUMN IF EXISTS updated_by,
            DROP COLUMN IF EXISTS created_by;
        """
    )
