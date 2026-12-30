"""Add unified content bank columns, section tags, test visibility, and difficulty calibration fields.

Revision ID: cb5f0a12d4ea
Revises: cb4f0a12d4e9
Create Date: 2026-12-30 10:55:00.000000
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID as PG_UUID


# revision identifiers, used by Alembic.
revision = "cb5f0a12d4ea"
down_revision = "cb4f0a12d4e9"
branch_labels = None
depends_on = None


def _add_constraint_if_missing(table_name: str, constraint_name: str, definition_sql: str) -> None:
    op.execute(
        f"""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = '{constraint_name}'
                  AND conrelid = '{table_name}'::regclass
            ) THEN
                ALTER TABLE {table_name}
                ADD CONSTRAINT {constraint_name} {definition_sql};
            END IF;
        END $$;
        """
    )


def upgrade() -> None:
    # ------------------------------------------------------------------
    # 1. question_bank: P2<->P3 parent link, passage link, IELTS vs CAT scope
    # ------------------------------------------------------------------
    op.execute(
        """
        ALTER TABLE question_bank
            ADD COLUMN IF NOT EXISTS parent_question_id UUID,
            ADD COLUMN IF NOT EXISTS passage_id UUID,
            ADD COLUMN IF NOT EXISTS content_scope VARCHAR(20) NOT NULL DEFAULT 'ielts';
        """
    )
    _add_constraint_if_missing(
        "question_bank",
        "fk_question_bank_parent_question_id",
        "FOREIGN KEY (parent_question_id) REFERENCES question_bank(id) ON DELETE SET NULL",
    )
    _add_constraint_if_missing(
        "question_bank",
        "fk_question_bank_passage_id",
        "FOREIGN KEY (passage_id) REFERENCES content_passages(id) ON DELETE SET NULL",
    )
    _add_constraint_if_missing(
        "question_bank",
        "ck_question_bank_content_scope",
        "CHECK (content_scope IN ('ielts', 'cat_only', 'shared'))",
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_qb_parent_question
            ON question_bank (parent_question_id)
            WHERE deleted_at IS NULL;
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_qb_passage_id
            ON question_bank (passage_id)
            WHERE deleted_at IS NULL;
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_qb_scope_skill_type
            ON question_bank (content_scope, skill_area, question_type)
            WHERE deleted_at IS NULL;
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_qb_tags_gin
            ON question_bank USING GIN (tags jsonb_path_ops);
        """
    )

    # ------------------------------------------------------------------
    # 2. content_passages: structured tags, bank visibility, target band
    # ------------------------------------------------------------------
    op.execute(
        """
        ALTER TABLE content_passages
            ADD COLUMN IF NOT EXISTS tags JSONB NOT NULL DEFAULT '{}'::jsonb,
            ADD COLUMN IF NOT EXISTS is_bank_item BOOLEAN NOT NULL DEFAULT TRUE,
            ADD COLUMN IF NOT EXISTS target_band_min NUMERIC(2, 1),
            ADD COLUMN IF NOT EXISTS target_band_max NUMERIC(2, 1);
        """
    )
    _add_constraint_if_missing(
        "content_passages",
        "ck_content_passages_target_band",
        """CHECK (
            (target_band_min IS NULL OR (target_band_min >= 0 AND target_band_min <= 9))
            AND (target_band_max IS NULL OR (target_band_max >= 0 AND target_band_max <= 9))
            AND (target_band_min IS NULL OR target_band_max IS NULL OR target_band_min <= target_band_max)
        )""",
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_cp_tags_gin
            ON content_passages USING GIN (tags jsonb_path_ops);
        """
    )

    # ------------------------------------------------------------------
    # 3. tests: visibility isolation + persisted difficulty & target band
    # ------------------------------------------------------------------
    op.execute(
        """
        ALTER TABLE tests
            ADD COLUMN IF NOT EXISTS visibility VARCHAR(24) NOT NULL DEFAULT 'public',
            ADD COLUMN IF NOT EXISTS owner_student_id UUID,
            ADD COLUMN IF NOT EXISTS difficulty_level VARCHAR(20),
            ADD COLUMN IF NOT EXISTS difficulty_override BOOLEAN NOT NULL DEFAULT FALSE,
            ADD COLUMN IF NOT EXISTS target_band_min NUMERIC(2, 1),
            ADD COLUMN IF NOT EXISTS target_band_max NUMERIC(2, 1);
        """
    )
    _add_constraint_if_missing(
        "tests",
        "fk_tests_owner_student_id",
        "FOREIGN KEY (owner_student_id) REFERENCES users(id) ON DELETE SET NULL",
    )
    _add_constraint_if_missing(
        "tests",
        "ck_tests_visibility",
        "CHECK (visibility IN ('public', 'class', 'personal_practice'))",
    )
    _add_constraint_if_missing(
        "tests",
        "ck_tests_target_band",
        """CHECK (
            (target_band_min IS NULL OR (target_band_min >= 0 AND target_band_min <= 9))
            AND (target_band_max IS NULL OR (target_band_max >= 0 AND target_band_max <= 9))
            AND (target_band_min IS NULL OR target_band_max IS NULL OR target_band_min <= target_band_max)
        )""",
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_tests_visibility_status
            ON tests (visibility, status)
            WHERE deleted_at IS NULL;
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_tests_owner_student
            ON tests (owner_student_id)
            WHERE visibility = 'personal_practice' AND deleted_at IS NULL;
        """
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_tests_owner_student;")
    op.execute("DROP INDEX IF EXISTS idx_tests_visibility_status;")
    op.execute("ALTER TABLE tests DROP CONSTRAINT IF EXISTS ck_tests_target_band;")
    op.execute("ALTER TABLE tests DROP CONSTRAINT IF EXISTS ck_tests_visibility;")
    op.execute("ALTER TABLE tests DROP CONSTRAINT IF EXISTS fk_tests_owner_student_id;")
    op.execute(
        """
        ALTER TABLE tests
            DROP COLUMN IF EXISTS target_band_max,
            DROP COLUMN IF EXISTS target_band_min,
            DROP COLUMN IF EXISTS difficulty_override,
            DROP COLUMN IF EXISTS difficulty_level,
            DROP COLUMN IF EXISTS owner_student_id,
            DROP COLUMN IF EXISTS visibility;
        """
    )

    op.execute("DROP INDEX IF EXISTS idx_cp_tags_gin;")
    op.execute("ALTER TABLE content_passages DROP CONSTRAINT IF EXISTS ck_content_passages_target_band;")
    op.execute(
        """
        ALTER TABLE content_passages
            DROP COLUMN IF EXISTS target_band_max,
            DROP COLUMN IF EXISTS target_band_min,
            DROP COLUMN IF EXISTS is_bank_item,
            DROP COLUMN IF EXISTS tags;
        """
    )

    op.execute("DROP INDEX IF EXISTS idx_qb_tags_gin;")
    op.execute("DROP INDEX IF EXISTS idx_qb_scope_skill_type;")
    op.execute("DROP INDEX IF EXISTS idx_qb_passage_id;")
    op.execute("DROP INDEX IF EXISTS idx_qb_parent_question;")
    op.execute("ALTER TABLE question_bank DROP CONSTRAINT IF EXISTS ck_question_bank_content_scope;")
    op.execute("ALTER TABLE question_bank DROP CONSTRAINT IF EXISTS fk_question_bank_passage_id;")
    op.execute("ALTER TABLE question_bank DROP CONSTRAINT IF EXISTS fk_question_bank_parent_question_id;")
    op.execute(
        """
        ALTER TABLE question_bank
            DROP COLUMN IF EXISTS content_scope,
            DROP COLUMN IF EXISTS passage_id,
            DROP COLUMN IF EXISTS parent_question_id;
        """
    )
