"""add scheduling csop columns

Revision ID: a1b2c3d4e5f7
Revises: f7e2c9a41b60
Create Date: 2026-11-29 16:05:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = 'a1b2c3d4e5f7'
down_revision: Union[str, Sequence[str], None] = 'f7e2c9a41b60'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1. Extend ga_run_status enum with 'no_feasible'
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE ga_run_status ADD VALUE IF NOT EXISTS 'no_feasible'")

    bind = op.get_bind()
    insp = sa.inspect(bind)
    existing_cols = {
        tbl: {c["name"] for c in insp.get_columns(tbl)}
        for tbl in ("users", "rooms", "courses", "classes", "ga_runs")
    }

    def _add_col_if_missing(table: str, column: sa.Column) -> None:
        if column.name not in existing_cols[table]:
            op.add_column(table, column)

    # 2. users: teacher scheduling attributes
    _add_col_if_missing('users', sa.Column('teacher_type', sa.String(length=20), nullable=True, server_default='local'))
    _add_col_if_missing('users', sa.Column('contract_type', sa.String(length=20), nullable=True, server_default='full_time'))
    _add_col_if_missing('users', sa.Column('scheduling_profile', postgresql.JSONB(astext_type=sa.Text()), nullable=True, server_default='{}'))

    # 3. rooms: changeover buffer (HC6)
    _add_col_if_missing('rooms', sa.Column('changeover_buffer_minutes', sa.Integer(), nullable=False, server_default='0'))

    # 4. courses: session duration, room type/equipment, teacher quota (HC2, HC7, HC9)
    _add_col_if_missing('courses', sa.Column('session_duration_minutes', sa.Integer(), nullable=False, server_default='120'))
    _add_col_if_missing('courses', sa.Column('required_room_type', sa.String(length=50), nullable=True))
    _add_col_if_missing('courses', sa.Column('required_equipment', postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default='[]'))
    _add_col_if_missing('courses', sa.Column('teacher_quota', postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default='{}'))

    # 5. classes: weekly pattern, uniform start time, eligible teachers, shared student group (HC2, HC3, HC4)
    _add_col_if_missing('classes', sa.Column('weekly_pattern', sa.String(length=32), nullable=True))
    _add_col_if_missing('classes', sa.Column('enforce_same_start_time', sa.Boolean(), nullable=False, server_default='false'))
    _add_col_if_missing('classes', sa.Column('eligible_teacher_ids', postgresql.ARRAY(postgresql.UUID(as_uuid=True)), nullable=True))
    _add_col_if_missing('classes', sa.Column('shared_student_group_id', sa.String(length=64), nullable=True))

    # 6. ga_runs: snapshot, algorithm, solver_status, penalty_breakdown, runtimes, optimality_gap
    _add_col_if_missing('ga_runs', sa.Column('input_snapshot', postgresql.JSONB(astext_type=sa.Text()), nullable=True))
    _add_col_if_missing('ga_runs', sa.Column('input_version', sa.String(length=64), nullable=True))
    _add_col_if_missing('ga_runs', sa.Column('algorithm', sa.String(length=32), nullable=True, server_default='GA'))
    _add_col_if_missing('ga_runs', sa.Column('solver_status', sa.String(length=32), nullable=True))
    _add_col_if_missing('ga_runs', sa.Column('penalty_breakdown', postgresql.JSONB(astext_type=sa.Text()), nullable=True))
    _add_col_if_missing('ga_runs', sa.Column('runtime_total', sa.Float(), nullable=True))
    _add_col_if_missing('ga_runs', sa.Column('runtime_ga', sa.Float(), nullable=True))
    _add_col_if_missing('ga_runs', sa.Column('runtime_cpsat', sa.Float(), nullable=True))
    _add_col_if_missing('ga_runs', sa.Column('time_to_first_feasible', sa.Float(), nullable=True))
    _add_col_if_missing('ga_runs', sa.Column('optimality_gap', sa.Float(), nullable=True))
    _add_col_if_missing('ga_runs', sa.Column('cpsat_call_count', sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column('ga_runs', 'cpsat_call_count')
    op.drop_column('ga_runs', 'optimality_gap')
    op.drop_column('ga_runs', 'time_to_first_feasible')
    op.drop_column('ga_runs', 'runtime_cpsat')
    op.drop_column('ga_runs', 'runtime_ga')
    op.drop_column('ga_runs', 'runtime_total')
    op.drop_column('ga_runs', 'penalty_breakdown')
    op.drop_column('ga_runs', 'solver_status')
    op.drop_column('ga_runs', 'algorithm')
    op.drop_column('ga_runs', 'input_version')
    op.drop_column('ga_runs', 'input_snapshot')

    op.drop_column('classes', 'shared_student_group_id')
    op.drop_column('classes', 'eligible_teacher_ids')
    op.drop_column('classes', 'enforce_same_start_time')
    op.drop_column('classes', 'weekly_pattern')

    op.drop_column('courses', 'teacher_quota')
    op.drop_column('courses', 'required_equipment')
    op.drop_column('courses', 'required_room_type')
    op.drop_column('courses', 'session_duration_minutes')

    op.drop_column('rooms', 'changeover_buffer_minutes')

    op.drop_column('users', 'scheduling_profile')
    op.drop_column('users', 'contract_type')
    op.drop_column('users', 'teacher_type')
