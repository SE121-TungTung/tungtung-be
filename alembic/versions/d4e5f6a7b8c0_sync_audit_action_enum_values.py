"""Sync PostgreSQL audit_action enum values with AuditAction model.

Revision ID: d4e5f6a7b8c0
Revises: b9d0e1f2a3c4
Create Date: 2026-12-20 16:05:00.000000
"""

from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d4e5f6a7b8c0"
down_revision: Union[str, Sequence[str], None] = "b9d0e1f2a3c4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        for val in ("CREATE", "PUBLISH", "UNPUBLISH", "SUBMIT", "GRADE"):
            op.execute(f"ALTER TYPE audit_action ADD VALUE IF NOT EXISTS '{val}'")


def downgrade() -> None:
    # PostgreSQL ENUM values cannot be safely removed in-place without recreating the type.
    pass
