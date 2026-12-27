"""add class session duration override and teacher unavailability time ranges

Revision ID: 7c8d9e0f1a2b
Revises: c3d4e5f6a7b9
Create Date: 2026-12-27

Adds:
- classes.session_duration_minutes (nullable INTEGER, inherits course.session_duration_minutes when NULL)
- teacher_unavailability.start_time, teacher_unavailability.end_time (nullable TIME for free-form ranges)
"""
from alembic import op


# revision identifiers, used by Alembic.
revision = "7c8d9e0f1a2b"
down_revision = "c3d4e5f6a7b9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE classes
            ADD COLUMN IF NOT EXISTS session_duration_minutes INTEGER NULL;
        """
    )
    op.execute(
        """
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = 'classes_session_duration_minutes_check'
            ) THEN
                ALTER TABLE classes
                    ADD CONSTRAINT classes_session_duration_minutes_check
                    CHECK (
                        session_duration_minutes IS NULL
                        OR (
                            session_duration_minutes >= 15
                            AND session_duration_minutes <= 360
                            AND session_duration_minutes % 15 = 0
                        )
                    );
            END IF;
        END $$;
        """
    )

    op.execute(
        """
        ALTER TABLE teacher_unavailability
            ADD COLUMN IF NOT EXISTS start_time TIME NULL,
            ADD COLUMN IF NOT EXISTS end_time TIME NULL;
        """
    )
    op.execute(
        """
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = 'teacher_unavailability_time_range_check'
            ) THEN
                ALTER TABLE teacher_unavailability
                    ADD CONSTRAINT teacher_unavailability_time_range_check
                    CHECK (
                        (start_time IS NULL AND end_time IS NULL)
                        OR (
                            start_time IS NOT NULL
                            AND end_time IS NOT NULL
                            AND start_time < end_time
                        )
                    );
            END IF;
        END $$;
        """
    )


def downgrade() -> None:
    op.execute(
        """
        ALTER TABLE teacher_unavailability
            DROP CONSTRAINT IF EXISTS teacher_unavailability_time_range_check,
            DROP COLUMN IF EXISTS end_time,
            DROP COLUMN IF EXISTS start_time;
        """
    )
    op.execute(
        """
        ALTER TABLE classes
            DROP CONSTRAINT IF EXISTS classes_session_duration_minutes_check,
            DROP COLUMN IF EXISTS session_duration_minutes;
        """
    )
