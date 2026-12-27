"""p2 erp operations and locks

Revision ID: c3d4e5f6a7b9
Revises: b2c3d4e5f6a8
Create Date: 2026-12-27

Adds:
- class_sessions: lesson_summary, homework_assigned, makeup_for_session_id
- absence_request_status enum & absence_requests table
- session_feedbacks table
- salaries: teacher_confirmed_at
- kpi_disputes: salary_id, dispute_type
"""
from alembic import op


# revision identifiers, used by Alembic.
revision = "c3d4e5f6a7b9"
down_revision = "b2c3d4e5f6a8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_type WHERE typname = 'absence_request_status') THEN
                CREATE TYPE absence_request_status AS ENUM ('pending', 'approved', 'rejected');
            END IF;
        END $$;
        """
    )

    op.execute(
        """
        ALTER TABLE class_sessions
            ADD COLUMN IF NOT EXISTS lesson_summary TEXT,
            ADD COLUMN IF NOT EXISTS homework_assigned TEXT,
            ADD COLUMN IF NOT EXISTS makeup_for_session_id UUID REFERENCES class_sessions(id) ON DELETE SET NULL;
        """
    )

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS absence_requests (
            id UUID PRIMARY KEY,
            student_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            session_id UUID NOT NULL REFERENCES class_sessions(id) ON DELETE CASCADE,
            class_id UUID NOT NULL REFERENCES classes(id) ON DELETE CASCADE,
            reason TEXT NOT NULL,
            status absence_request_status NOT NULL DEFAULT 'pending',
            reviewed_by UUID REFERENCES users(id) ON DELETE SET NULL,
            reviewed_at TIMESTAMPTZ,
            review_note TEXT,
            created_at TIMESTAMPTZ DEFAULT NOW(),
            updated_at TIMESTAMPTZ DEFAULT NOW(),
            deleted_at TIMESTAMPTZ
        );
        CREATE INDEX IF NOT EXISTS ix_absence_requests_student_id ON absence_requests(student_id);
        CREATE INDEX IF NOT EXISTS ix_absence_requests_session_id ON absence_requests(session_id);
        CREATE INDEX IF NOT EXISTS ix_absence_requests_class_id ON absence_requests(class_id);
        """
    )

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS session_feedbacks (
            id UUID PRIMARY KEY,
            session_id UUID NOT NULL REFERENCES class_sessions(id) ON DELETE CASCADE,
            student_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            rating SMALLINT NOT NULL CHECK (rating >= 1 AND rating <= 5),
            comment TEXT,
            created_at TIMESTAMPTZ DEFAULT NOW(),
            updated_at TIMESTAMPTZ DEFAULT NOW(),
            deleted_at TIMESTAMPTZ,
            CONSTRAINT uix_session_feedback_student UNIQUE (session_id, student_id)
        );
        CREATE INDEX IF NOT EXISTS ix_session_feedbacks_session_id ON session_feedbacks(session_id);
        CREATE INDEX IF NOT EXISTS ix_session_feedbacks_student_id ON session_feedbacks(student_id);
        """
    )

    op.execute(
        """
        ALTER TABLE salaries
            ADD COLUMN IF NOT EXISTS teacher_confirmed_at TIMESTAMPTZ;
        """
    )

    op.execute(
        """
        ALTER TABLE kpi_disputes
            ADD COLUMN IF NOT EXISTS salary_id UUID REFERENCES salaries(id) ON DELETE CASCADE,
            ADD COLUMN IF NOT EXISTS dispute_type VARCHAR(20) NOT NULL DEFAULT 'KPI';
        """
    )


def downgrade() -> None:
    op.execute("ALTER TABLE kpi_disputes DROP COLUMN IF EXISTS dispute_type;")
    op.execute("ALTER TABLE kpi_disputes DROP COLUMN IF EXISTS salary_id;")
    op.execute("ALTER TABLE salaries DROP COLUMN IF EXISTS teacher_confirmed_at;")
    op.execute("DROP TABLE IF EXISTS session_feedbacks;")
    op.execute("DROP TABLE IF EXISTS absence_requests;")
    op.execute(
        """
        ALTER TABLE class_sessions
            DROP COLUMN IF EXISTS makeup_for_session_id,
            DROP COLUMN IF EXISTS homework_assigned,
            DROP COLUMN IF EXISTS lesson_summary;
        """
    )
    op.execute("DROP TYPE IF EXISTS absence_request_status;")
