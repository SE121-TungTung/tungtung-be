"""merge heads

Revision ID: 6a92e4baef0d
Revises: a9f5d301be5a, db547f644f42
Create Date: 2026-10-02 15:56:26.044509

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '6a92e4baef0d'
down_revision: Union[str, None] = ('a9f5d301be5a', 'db547f644f42')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
