"""Sync P0 ERP enum values for audit_action and substitution_status.

Revision ID: 9c1d2e3f4a5b
Revises: f8a9b0c1d2e3
Create Date: 2026-12-26 18:00:00.000000
"""

from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "9c1d2e3f4a5b"
down_revision: Union[str, Sequence[str], None] = "f8a9b0c1d2e3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        for val in ("APPROVE", "REJECT", "PAY"):
            op.execute(f"ALTER TYPE audit_action ADD VALUE IF NOT EXISTS '{val}'")
        op.execute(
            "ALTER TYPE substitution_status ADD VALUE IF NOT EXISTS 'ADMIN_ASSIGNED'"
        )


def downgrade() -> None:
    # PostgreSQL ENUM values cannot be safely removed in-place without recreating the type.
    pass
