"""Merge Alembic heads a1b2c3d4e5f7 and d4e5f6a7b8c0.

Revision ID: e5f6a7b8c9d0
Revises: a1b2c3d4e5f7, d4e5f6a7b8c0
Create Date: 2026-12-20 16:15:00.000000
"""

from typing import Sequence, Union

# revision identifiers, used by Alembic.
revision: str = "e5f6a7b8c9d0"
down_revision: Union[str, Sequence[str], None] = ("a1b2c3d4e5f7", "d4e5f6a7b8c0")
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
