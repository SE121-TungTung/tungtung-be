"""Add shared practice resource fields to class_posts.

Revision ID: c2d3e4f5a6b7
Revises: e5f6a7b8c9d0
Create Date: 2026-12-20 15:40:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "c2d3e4f5a6b7"
down_revision: Union[str, Sequence[str], None] = "e5f6a7b8c9d0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    existing_cols = {col["name"] for col in inspector.get_columns("class_posts")}
    existing_indexes = {idx["name"] for idx in inspector.get_indexes("class_posts")}

    if "shared_resource_type" not in existing_cols:
        op.add_column(
            "class_posts",
            sa.Column("shared_resource_type", sa.String(length=40), nullable=True),
        )
    if "shared_resource_id" not in existing_cols:
        op.add_column(
            "class_posts",
            sa.Column("shared_resource_id", postgresql.UUID(as_uuid=True), nullable=True),
        )
    if "shared_resource_meta" not in existing_cols:
        op.add_column(
            "class_posts",
            sa.Column("shared_resource_meta", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        )
    if "due_date" not in existing_cols:
        op.add_column(
            "class_posts",
            sa.Column("due_date", sa.DateTime(timezone=True), nullable=True),
        )
    if "ix_class_posts_shared_resource_type" not in existing_indexes:
        op.create_index(
            "ix_class_posts_shared_resource_type",
            "class_posts",
            ["shared_resource_type"],
        )
    if "ix_class_posts_shared_resource_id" not in existing_indexes:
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
