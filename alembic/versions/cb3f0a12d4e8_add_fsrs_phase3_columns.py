"""Add Phase 3 FSRS inference columns and mistake flashcard link.

Revision ID: cb3f0a12d4e8
Revises: 9e0f1a2b3c4d
Create Date: 2026-12-29 01:30:00.000000
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID as PG_UUID


# revision identifiers, used by Alembic.
revision = "cb3f0a12d4e8"
down_revision = "9e0f1a2b3c4d"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "flashcard_reviews",
        sa.Column("grading_source", sa.String(length=20), nullable=False, server_default="quiz"),
    )
    op.add_column(
        "flashcard_reviews",
        sa.Column("short_term_requeue", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.add_column(
        "flashcard_reviews",
        sa.Column("last_inferred_prob", sa.Float(), nullable=True),
    )
    op.add_column(
        "flashcard_reviews",
        sa.Column("last_exposure_dwell_ms", sa.Integer(), nullable=True),
    )
    op.add_column(
        "flashcard_reviews",
        sa.Column("last_exposure_replays", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "flashcard_reviews",
        sa.Column("last_exposure_hint_opened", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.add_column(
        "flashcard_reviews",
        sa.Column("last_exposure_went_back", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.create_index(
        "idx_review_user_requeue",
        "flashcard_reviews",
        ["user_id", "short_term_requeue"],
        postgresql_where=sa.text("deleted_at IS NULL"),
    )

    op.add_column(
        "student_mistakes",
        sa.Column("flashcard_id", PG_UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        "fk_student_mistakes_flashcard_id",
        "student_mistakes",
        "flashcards",
        ["flashcard_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        "idx_mistake_flashcard_id",
        "student_mistakes",
        ["flashcard_id"],
        postgresql_where=sa.text("flashcard_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("idx_mistake_flashcard_id", table_name="student_mistakes")
    op.drop_constraint("fk_student_mistakes_flashcard_id", "student_mistakes", type_="foreignkey")
    op.drop_column("student_mistakes", "flashcard_id")

    op.drop_index("idx_review_user_requeue", table_name="flashcard_reviews")
    op.drop_column("flashcard_reviews", "last_exposure_went_back")
    op.drop_column("flashcard_reviews", "last_exposure_hint_opened")
    op.drop_column("flashcard_reviews", "last_exposure_replays")
    op.drop_column("flashcard_reviews", "last_exposure_dwell_ms")
    op.drop_column("flashcard_reviews", "last_inferred_prob")
    op.drop_column("flashcard_reviews", "short_term_requeue")
    op.drop_column("flashcard_reviews", "grading_source")
