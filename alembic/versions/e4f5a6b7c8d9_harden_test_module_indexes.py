"""Harden indexes on tests, test_attempts, test_responses, question_bank and ensure test_type includes ielts_full.

Revision ID: e4f5a6b7c8d9
Revises: d3e4f5a6b7c8
Create Date: 2026-12-25 13:30:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "e4f5a6b7c8d9"
down_revision: Union[str, Sequence[str], None] = "d3e4f5a6b7c8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _get_indexes(inspector: sa.Inspector, table_name: str) -> set[str]:
    try:
        return {idx["name"] for idx in inspector.get_indexes(table_name) if idx.get("name")}
    except Exception:
        return set()


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    # Ensure 'ielts_full' exists in Postgres enum test_type
    if bind.dialect.name == "postgresql":
        op.execute(
            sa.text(
                """
                DO $$
                BEGIN
                    IF EXISTS (SELECT 1 FROM pg_type WHERE typname = 'test_type') THEN
                        ALTER TYPE test_type ADD VALUE IF NOT EXISTS 'ielts_full';
                    END IF;
                END
                $$;
                """
            )
        )

    tests_indexes = _get_indexes(inspector, "tests")
    if "idx_tests_status_class_active" not in tests_indexes:
        op.create_index(
            "idx_tests_status_class_active",
            "tests",
            ["status", "class_id"],
            postgresql_where=sa.text("deleted_at IS NULL"),
        )

    attempts_indexes = _get_indexes(inspector, "test_attempts")
    if "idx_test_attempts_test_student_status" not in attempts_indexes:
        op.create_index(
            "idx_test_attempts_test_student_status",
            "test_attempts",
            ["test_id", "student_id", "status"],
            postgresql_where=sa.text("deleted_at IS NULL"),
        )

    responses_indexes = _get_indexes(inspector, "test_responses")
    if "idx_test_responses_attempt_question" not in responses_indexes:
        op.create_index(
            "idx_test_responses_attempt_question",
            "test_responses",
            ["attempt_id", "question_id"],
        )

    qb_indexes = _get_indexes(inspector, "question_bank")
    if "idx_question_bank_tags_gin" not in qb_indexes:
        op.create_index(
            "idx_question_bank_tags_gin",
            "question_bank",
            ["tags"],
            postgresql_using="gin",
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if "idx_question_bank_tags_gin" in _get_indexes(inspector, "question_bank"):
        op.drop_index("idx_question_bank_tags_gin", table_name="question_bank")
    if "idx_test_responses_attempt_question" in _get_indexes(inspector, "test_responses"):
        op.drop_index("idx_test_responses_attempt_question", table_name="test_responses")
    if "idx_test_attempts_test_student_status" in _get_indexes(inspector, "test_attempts"):
        op.drop_index("idx_test_attempts_test_student_status", table_name="test_attempts")
    if "idx_tests_status_class_active" in _get_indexes(inspector, "tests"):
        op.drop_index("idx_tests_status_class_active", table_name="tests")
