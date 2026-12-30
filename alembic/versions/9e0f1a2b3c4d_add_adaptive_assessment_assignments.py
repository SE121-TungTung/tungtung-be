"""add adaptive assessment assignments and session purpose fields

Revision ID: 9e0f1a2b3c4d
Revises: 8d9e0f1a2b3c
Create Date: 2026-12-29
"""
from alembic import op


# revision identifiers, used by Alembic.
revision = "9e0f1a2b3c4d"
down_revision = "8d9e0f1a2b3c"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS adaptive_assessment_assignments (
            id UUID PRIMARY KEY,
            class_id UUID NOT NULL REFERENCES classes(id) ON DELETE CASCADE,
            title VARCHAR(200) NOT NULL,
            skill_area VARCHAR(20) NOT NULL DEFAULT 'mixed',
            max_items INTEGER NOT NULL DEFAULT 20,
            due_at TIMESTAMPTZ NULL,
            status VARCHAR(20) NOT NULL DEFAULT 'active',
            note TEXT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            deleted_at TIMESTAMPTZ NULL,
            created_by UUID NULL REFERENCES users(id),
            updated_by UUID NULL REFERENCES users(id)
        );
        CREATE INDEX IF NOT EXISTS ix_adaptive_assessment_assignments_class_id
            ON adaptive_assessment_assignments (class_id);
        """
    )
    op.execute(
        """
        ALTER TABLE adaptive_quiz_sessions
            ADD COLUMN IF NOT EXISTS purpose VARCHAR(30) NOT NULL DEFAULT 'practice',
            ADD COLUMN IF NOT EXISTS assignment_id UUID NULL
                REFERENCES adaptive_assessment_assignments(id) ON DELETE SET NULL,
            ADD COLUMN IF NOT EXISTS blueprint JSONB NULL,
            ADD COLUMN IF NOT EXISTS skill_breakdown JSONB NULL,
            ADD COLUMN IF NOT EXISTS report JSONB NULL;
        CREATE INDEX IF NOT EXISTS ix_adaptive_quiz_sessions_assignment_id
            ON adaptive_quiz_sessions (assignment_id);
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DROP INDEX IF EXISTS ix_adaptive_quiz_sessions_assignment_id;
        ALTER TABLE adaptive_quiz_sessions
            DROP COLUMN IF EXISTS report,
            DROP COLUMN IF EXISTS skill_breakdown,
            DROP COLUMN IF EXISTS blueprint,
            DROP COLUMN IF EXISTS assignment_id,
            DROP COLUMN IF EXISTS purpose;
        """
    )
    op.execute(
        """
        DROP INDEX IF EXISTS ix_adaptive_assessment_assignments_class_id;
        DROP TABLE IF EXISTS adaptive_assessment_assignments;
        """
    )
