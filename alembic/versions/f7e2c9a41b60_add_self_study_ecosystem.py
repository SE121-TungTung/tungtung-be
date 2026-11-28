"""Add personal self-study tables and flashcard stars."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "f7e2c9a41b60"
down_revision = ("6a92e4baef0d", "e1f2a3b4c5d6")
branch_labels = None
depends_on = None


def _audit_columns():
    return [
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("updated_by", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=True),
    ]


def upgrade():
    op.add_column("flashcard_reviews", sa.Column("is_starred", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.create_table(
        "user_custom_decks", *_audit_columns(),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("title", sa.String(255), nullable=False), sa.Column("description", sa.Text()),
        sa.Column("cover_image_url", sa.String(500)), sa.Column("card_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("is_public", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("source_deck_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("flashcard_decks.id", ondelete="SET NULL")),
    )
    op.create_index("idx_custom_deck_user", "user_custom_decks", ["user_id"])
    op.create_table(
        "user_custom_cards", *_audit_columns(),
        sa.Column("deck_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("user_custom_decks.id", ondelete="CASCADE"), nullable=False),
        sa.Column("word", sa.String(200), nullable=False), sa.Column("definition_vi", sa.Text()), sa.Column("definition_en", sa.Text()),
        sa.Column("example_sentence", sa.Text()), sa.Column("audio_url", sa.String(500)),
        sa.Column("is_starred", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.create_index("idx_custom_card_deck", "user_custom_cards", ["deck_id"])
    op.create_table(
        "student_mistakes", *_audit_columns(),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("question_id", postgresql.UUID(as_uuid=True)), sa.Column("test_id", postgresql.UUID(as_uuid=True)),
        sa.Column("attempt_id", postgresql.UUID(as_uuid=True)), sa.Column("skill", sa.String(50), nullable=False, server_default="reading"),
        sa.Column("question_text", sa.Text(), nullable=False), sa.Column("question_options", postgresql.JSONB()), sa.Column("passage_text", sa.Text()),
        sa.Column("selected_answer", sa.Text()), sa.Column("correct_answer", sa.Text(), nullable=False),
        sa.Column("explanation", sa.Text()), sa.Column("grammar_tip", sa.Text()),
        sa.Column("is_resolved", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("resolved_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("user_id", "question_id", "attempt_id", name="uq_mistake_user_question_attempt"),
    )
    op.create_index("idx_mistake_user_resolved", "student_mistakes", ["user_id", "is_resolved"])
    op.create_index("idx_mistake_user_skill", "student_mistakes", ["user_id", "skill"])
    op.create_table(
        "student_daily_goals", *_audit_columns(),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("goal_date", sa.Date(), nullable=False),
        sa.Column("target_quizzes", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("target_flashcards", sa.Integer(), nullable=False, server_default="20"),
        sa.Column("target_study_minutes", sa.Integer(), nullable=False, server_default="30"),
        sa.Column("completed_quizzes", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("completed_flashcards", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("completed_study_minutes", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("is_achieved", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("streak_count", sa.Integer(), nullable=False, server_default="0"),
        sa.UniqueConstraint("user_id", "goal_date", name="uq_daily_goal_user_date"),
    )
    op.create_index("idx_daily_goal_user_date", "student_daily_goals", ["user_id", "goal_date"])


def downgrade():
    op.drop_index("idx_daily_goal_user_date", table_name="student_daily_goals")
    op.drop_table("student_daily_goals")
    op.drop_index("idx_mistake_user_skill", table_name="student_mistakes")
    op.drop_index("idx_mistake_user_resolved", table_name="student_mistakes")
    op.drop_table("student_mistakes")
    op.drop_index("idx_custom_card_deck", table_name="user_custom_cards")
    op.drop_table("user_custom_cards")
    op.drop_index("idx_custom_deck_user", table_name="user_custom_decks")
    op.drop_table("user_custom_decks")
    op.drop_column("flashcard_reviews", "is_starred")
