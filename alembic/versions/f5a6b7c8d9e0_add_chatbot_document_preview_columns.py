"""Add content_preview, file_size, mime_type to chatbot_documents

Revision ID: f5a6b7c8d9e0
Revises: e4f5a6b7c8d9
Create Date: 2026-12-25 17:10:00.000000
"""

from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "f5a6b7c8d9e0"
down_revision: Union[str, Sequence[str], None] = "e4f5a6b7c8d9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_cols = {col["name"] for col in inspector.get_columns("chatbot_documents")}

    if "content_preview" not in existing_cols:
        op.add_column(
            "chatbot_documents",
            sa.Column("content_preview", sa.Text(), nullable=True),
        )
    if "file_size" not in existing_cols:
        op.add_column(
            "chatbot_documents",
            sa.Column("file_size", sa.Integer(), nullable=True),
        )
    if "mime_type" not in existing_cols:
        op.add_column(
            "chatbot_documents",
            sa.Column("mime_type", sa.String(length=128), nullable=True),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_cols = {col["name"] for col in inspector.get_columns("chatbot_documents")}

    if "mime_type" in existing_cols:
        op.drop_column("chatbot_documents", "mime_type")
    if "file_size" in existing_cols:
        op.drop_column("chatbot_documents", "file_size")
    if "content_preview" in existing_cols:
        op.drop_column("chatbot_documents", "content_preview")
