"""Merge Alembic heads and add P1 KPI auto-metric columns.

Revision ID: b2c3d4e5f6a8
Revises: f5a6b7c8d9e0, 9c1d2e3f4a5b
Create Date: 2026-12-26 18:10:00.000000
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

# revision identifiers, used by Alembic.
revision: str = "b2c3d4e5f6a8"
down_revision: Union[str, Sequence[str], None] = ("f5a6b7c8d9e0", "9c1d2e3f4a5b")
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _get_existing_columns(table: str) -> set[str]:
    if context.is_offline_mode():
        return set()
    insp = sa.inspect(op.get_bind())
    return {c["name"] for c in insp.get_columns(table)}


def upgrade() -> None:
    tm_cols = _get_existing_columns("kpi_template_metrics")
    if "auto_source" not in tm_cols:
        op.add_column(
            "kpi_template_metrics",
            sa.Column("auto_source", sa.String(length=50), nullable=True),
        )

    mr_cols = _get_existing_columns("kpi_metric_results")
    if "evidence" not in mr_cols:
        op.add_column(
            "kpi_metric_results",
            sa.Column("evidence", sa.JSON(), nullable=True),
        )
    if "override_reason" not in mr_cols:
        op.add_column(
            "kpi_metric_results",
            sa.Column("override_reason", sa.Text(), nullable=True),
        )


def downgrade() -> None:
    mr_cols = _get_existing_columns("kpi_metric_results")
    if "override_reason" in mr_cols:
        op.drop_column("kpi_metric_results", "override_reason")
    if "evidence" in mr_cols:
        op.drop_column("kpi_metric_results", "evidence")

    tm_cols = _get_existing_columns("kpi_template_metrics")
    if "auto_source" in tm_cols:
        op.drop_column("kpi_template_metrics", "auto_source")
