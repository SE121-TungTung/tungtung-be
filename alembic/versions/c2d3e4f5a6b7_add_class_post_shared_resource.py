"""Add shared practice resource fields to class_posts and merge heads.

Revision ID: c2d3e4f5a6b7
Revises: a1b2c3d4e5f7, b9d0e1f2a3c4
Create Date: 2026-12-20 15:40:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "c2d3e4f5a6b7"
down_revision: Union[str, Sequence[str], None] = ("a1b2c3d4e5f7", "b9d0e1f2a3c4")
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "class_posts",
        sa.Column("shared_resource_type", sa.String(length=40), nullable=True),
    )
    op.add_column(
        "class_posts",
        sa.Column("shared_resource_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.add_column(
        "class_posts",
        sa.Column("shared_resource_meta", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.add_column(
        "class_posts",
        sa.Column("due_date", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_class_posts_shared_resource_type",
        "class_posts",
        ["shared_resource_type"],
    )
    op.create_index(
        "ix_class_posts_shared_resource_id",
        "class_posts",
        ["shared_resource_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_class_posts_shared_resource_id", table_name="class_posts")
    op.drop_index("ix_class_posts_shared_resource_type", table_name="class_posts")
    op.drop_column("class_posts", "due_date")
    op.drop_column("class_posts", "shared_resource_meta")
    op.drop_column("class_posts", "shared_resource_id")
    op.drop_column("class_posts", "shared_resource_type")
