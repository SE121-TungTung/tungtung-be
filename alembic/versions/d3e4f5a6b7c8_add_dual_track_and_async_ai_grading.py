"""Add dual-track band score and async AI grading fields to test_attempts.

Revision ID: d3e4f5a6b7c8
Revises: c2d3e4f5a6b7
Create Date: 2026-12-25 13:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "d3e4f5a6b7c8"
down_revision: Union[str, Sequence[str], None] = "c2d3e4f5a6b7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_cols = {col["name"] for col in inspector.get_columns("test_attempts")}
    existing_indexes = {idx["name"] for idx in inspector.get_indexes("test_attempts")}
    existing_checks = {ck["name"] for ck in inspector.get_check_constraints("test_attempts")}

    if "ai_band_score" not in existing_cols:
        op.add_column(
            "test_attempts",
            sa.Column("ai_band_score", sa.Numeric(precision=3, scale=1), nullable=True),
        )
    if "teacher_band_score" not in existing_cols:
        op.add_column(
            "test_attempts",
            sa.Column("teacher_band_score", sa.Numeric(precision=3, scale=1), nullable=True),
        )
    if "skill_bands" not in existing_cols:
        op.add_column(
            "test_attempts",
            sa.Column("skill_bands", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        )
    if "ai_grading_status" not in existing_cols:
        op.add_column(
            "test_attempts",
            sa.Column("ai_grading_status", sa.String(length=20), nullable=False, server_default="none"),
        )
    if "ai_grading_error" not in existing_cols:
        op.add_column(
            "test_attempts",
            sa.Column("ai_grading_error", sa.Text(), nullable=True),
        )
    if "ai_grading_progress" not in existing_cols:
        op.add_column(
            "test_attempts",
            sa.Column("ai_grading_progress", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        )

    if "chk_test_attempts_ai_band_score" not in existing_checks:
        op.create_check_constraint(
            "chk_test_attempts_ai_band_score",
            "test_attempts",
            "ai_band_score IS NULL OR (ai_band_score >= 0 AND ai_band_score <= 9)",
        )
    if "chk_test_attempts_teacher_band_score" not in existing_checks:
        op.create_check_constraint(
            "chk_test_attempts_teacher_band_score",
            "test_attempts",
            "teacher_band_score IS NULL OR (teacher_band_score >= 0 AND teacher_band_score <= 9)",
        )

    if "idx_test_attempts_calibration" not in existing_indexes:
        op.create_index(
            "idx_test_attempts_calibration",
            "test_attempts",
            ["test_id", "ai_band_score", "teacher_band_score"],
            postgresql_where=sa.text(
                "deleted_at IS NULL AND ai_band_score IS NOT NULL AND teacher_band_score IS NOT NULL"
            ),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_cols = {col["name"] for col in inspector.get_columns("test_attempts")}
    existing_indexes = {idx["name"] for idx in inspector.get_indexes("test_attempts")}
    existing_checks = {ck["name"] for ck in inspector.get_check_constraints("test_attempts")}

    if "idx_test_attempts_calibration" in existing_indexes:
        op.drop_index("idx_test_attempts_calibration", table_name="test_attempts")
    if "chk_test_attempts_teacher_band_score" in existing_checks:
        op.drop_constraint("chk_test_attempts_teacher_band_score", "test_attempts", type_="check")
    if "chk_test_attempts_ai_band_score" in existing_checks:
        op.drop_constraint("chk_test_attempts_ai_band_score", "test_attempts", type_="check")
    for col_name in (
        "ai_grading_progress",
        "ai_grading_error",
        "ai_grading_status",
        "skill_bands",
        "teacher_band_score",
        "ai_band_score",
    ):
        if col_name in existing_cols:
            op.drop_column("test_attempts", col_name)
