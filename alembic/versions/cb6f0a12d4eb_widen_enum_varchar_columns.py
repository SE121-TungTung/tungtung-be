"""Widen users.role and other short enum VARCHAR columns to VARCHAR(32).

Revision ID: cb6f0a12d4eb
Revises: cb5f0a12d4ea
Create Date: 2026-12-30 14:40:00.000000
"""

from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = "cb6f0a12d4eb"
down_revision: Union[str, None] = "cb5f0a12d4ea"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


STUDENT_PROGRESS_SUMMARY_VIEW_SQL = """
CREATE VIEW student_progress_summary AS
SELECT
    u.id,
    u.first_name || ' ' || u.last_name AS full_name,
    u.email,
    c.name AS class_name,
    co.name AS course_name,
    co.level AS course_level,
    ce.enrollment_date,
    ce.attendance_rate,
    ce.final_grade,
    AVG(ta.percentage_score) AS avg_test_score,
    COUNT(ar.id) FILTER (WHERE ar.status = 'present') AS classes_attended,
    COUNT(cs.id) AS total_classes,
    lp.current_progress AS learning_path_progress
FROM users u
JOIN class_enrollments ce ON u.id = ce.student_id
JOIN classes c ON ce.class_id = c.id
JOIN courses co ON c.course_id = co.id
LEFT JOIN test_attempts ta ON u.id = ta.student_id
LEFT JOIN attendance_records ar ON u.id = ar.student_id
LEFT JOIN class_sessions cs ON c.id = cs.class_id
LEFT JOIN learning_paths lp ON u.id = lp.student_id AND lp.active = true
WHERE u.role = 'student' AND u.status = 'active' AND ce.status = 'active'
GROUP BY u.id, u.first_name, u.last_name, u.email, c.name, co.name, co.level,
         ce.enrollment_date, ce.attendance_rate, ce.final_grade, lp.current_progress;
"""

TEACHER_PERFORMANCE_SUMMARY_VIEW_SQL = """
CREATE VIEW teacher_performance_summary AS
SELECT
    u.id,
    u.first_name || ' ' || u.last_name AS full_name,
    u.email,
    tk.period_start,
    tk.period_end,
    tk.performance_score,
    tk.salary_rank,
    tk.approved,
    COUNT(DISTINCT c.id) AS classes_taught,
    COUNT(DISTINCT cs.id) AS sessions_completed,
    AVG(te.overall_rating) AS avg_student_rating,
    COUNT(DISTINCT ce.student_id) AS total_students
FROM users u
LEFT JOIN teacher_kpis tk ON u.id = tk.teacher_id
LEFT JOIN classes c ON u.id = c.teacher_id
LEFT JOIN class_sessions cs ON c.id = cs.class_id AND cs.status = 'completed'
LEFT JOIN teacher_evaluations te ON u.id = te.teacher_id AND te.evaluation_type = 'student_evaluation'
LEFT JOIN class_enrollments ce ON c.id = ce.class_id AND ce.status = 'active'
WHERE u.role = 'teacher' AND u.status = 'active'
GROUP BY u.id, u.first_name, u.last_name, u.email, tk.period_start, tk.period_end,
         tk.performance_score, tk.salary_rank, tk.approved;
"""


def upgrade() -> None:
    # Drop views depending on users.role inside the same Alembic transaction.
    op.execute("DROP VIEW IF EXISTS student_progress_summary;")
    op.execute("DROP VIEW IF EXISTS teacher_performance_summary;")

    op.execute("ALTER TABLE users ALTER COLUMN role DROP DEFAULT;")
    op.execute("ALTER TABLE users ALTER COLUMN role TYPE VARCHAR(32) USING role::text;")
    op.execute("ALTER TABLE users ALTER COLUMN role SET DEFAULT 'student';")

    op.execute(STUDENT_PROGRESS_SUMMARY_VIEW_SQL)
    op.execute(TEACHER_PERFORMANCE_SUMMARY_VIEW_SQL)

    # Widen other non-native enum VARCHAR columns that are shorter than their Python enum values.
    op.execute("ALTER TABLE payments ALTER COLUMN gateway TYPE VARCHAR(32) USING gateway::text;")
    op.execute("ALTER TABLE class_posts ALTER COLUMN post_type TYPE VARCHAR(32) USING post_type::text;")
    op.execute(
        "ALTER TABLE pronunciation_practices "
        "ALTER COLUMN target_type TYPE VARCHAR(32) USING target_type::text;"
    )


def downgrade() -> None:
    op.execute(
        "ALTER TABLE pronunciation_practices "
        "ALTER COLUMN target_type TYPE VARCHAR(8) USING target_type::text;"
    )
    op.execute("ALTER TABLE class_posts ALTER COLUMN post_type TYPE VARCHAR(12) USING post_type::text;")
    op.execute("ALTER TABLE payments ALTER COLUMN gateway TYPE VARCHAR(13) USING gateway::text;")

    op.execute("DROP VIEW IF EXISTS student_progress_summary;")
    op.execute("DROP VIEW IF EXISTS teacher_performance_summary;")

    op.execute("ALTER TABLE users ALTER COLUMN role DROP DEFAULT;")
    op.execute("ALTER TABLE users ALTER COLUMN role TYPE VARCHAR(12) USING role::text;")
    op.execute("ALTER TABLE users ALTER COLUMN role SET DEFAULT 'student';")

    op.execute(STUDENT_PROGRESS_SUMMARY_VIEW_SQL)
    op.execute(TEACHER_PERFORMANCE_SUMMARY_VIEW_SQL)
