"""add schedule telemetry and room unavailability

Revision ID: f8a9b0c1d2e3
Revises: c2d3e4f5a6b7
Create Date: 2026-12-25 16:15:00.000000

"""
from typing import Sequence, Union

from alembic import context, op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "f8a9b0c1d2e3"
down_revision: Union[str, Sequence[str], None] = "c2d3e4f5a6b7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _get_existing_columns() -> dict[str, set[str]]:
    if context.is_offline_mode():
        return {"ga_runs": set(), "rooms": set()}
    insp = sa.inspect(op.get_bind())
    return {
        tbl: {c["name"] for c in insp.get_columns(tbl)}
        for tbl in ("ga_runs", "rooms")
    }


def upgrade() -> None:
    existing_cols = _get_existing_columns()

    def _add_col_if_missing(table: str, column: sa.Column) -> None:
        if column.name not in existing_cols[table]:
            op.add_column(table, column)

    # 1. ga_runs: room utilization metrics, anytime convergence trace, solver telemetry
    _add_col_if_missing(
        "ga_runs",
        sa.Column("room_metrics", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    _add_col_if_missing(
        "ga_runs",
        sa.Column("convergence_trace", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    _add_col_if_missing(
        "ga_runs",
        sa.Column("solver_telemetry", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )

    # 2. rooms: unavailable slots for HC5 & evaluate_room_metrics
    _add_col_if_missing(
        "rooms",
        sa.Column(
            "unavailable_slots",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default="[]",
        ),
    )


def downgrade() -> None:
    if context.is_offline_mode():
        op.drop_column("rooms", "unavailable_slots")
        op.drop_column("ga_runs", "solver_telemetry")
        op.drop_column("ga_runs", "convergence_trace")
        op.drop_column("ga_runs", "room_metrics")
        return

    existing_cols = _get_existing_columns()

    def _drop_col_if_exists(table: str, column_name: str) -> None:
        if column_name in existing_cols[table]:
            op.drop_column(table, column_name)

    _drop_col_if_exists("rooms", "unavailable_slots")
    _drop_col_if_exists("ga_runs", "solver_telemetry")
    _drop_col_if_exists("ga_runs", "convergence_trace")
    _drop_col_if_exists("ga_runs", "room_metrics")
