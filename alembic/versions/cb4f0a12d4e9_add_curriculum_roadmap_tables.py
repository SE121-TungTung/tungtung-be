"""Add curriculum-centric DB roadmap tables (Cluster B Phase 4).

Revision ID: cb4f0a12d4e9
Revises: cb3f0a12d4e8
Create Date: 2026-12-29 01:45:00.000000
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID


# revision identifiers, used by Alembic.
revision = "cb4f0a12d4e9"
down_revision = "cb3f0a12d4e8"
branch_labels = None
depends_on = None


def _base_columns():
    return [
        sa.Column("id", PG_UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by", PG_UUID(as_uuid=True), nullable=True),
        sa.Column("updated_by", PG_UUID(as_uuid=True), nullable=True),
    ]


def upgrade() -> None:
    op.create_table(
        "roadmap_templates",
        *_base_columns(),
        sa.Column("code", sa.String(length=50), nullable=False, unique=True),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("band_min", sa.Float(), nullable=False),
        sa.Column("band_max", sa.Float(), nullable=False),
        sa.Column("target_band", sa.Float(), nullable=False),
        sa.Column("estimated_weeks", sa.Integer(), nullable=False, server_default="12"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
    )
    op.create_index("ix_roadmap_templates_code", "roadmap_templates", ["code"], unique=True)

    op.create_table(
        "roadmap_template_units",
        *_base_columns(),
        sa.Column(
            "template_id",
            PG_UUID(as_uuid=True),
            sa.ForeignKey("roadmap_templates.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("stage_number", sa.Integer(), nullable=False),
        sa.Column("stage_title", sa.String(length=200), nullable=False),
        sa.Column("unit_order", sa.Integer(), nullable=False),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("skill", sa.String(length=50), nullable=False, server_default="general"),
        sa.Column("activity_type", sa.String(length=50), nullable=False, server_default="practice_test"),
        sa.Column("estimated_minutes", sa.Integer(), nullable=False, server_default="20"),
        sa.Column("target_action_url", sa.String(length=500), nullable=False, server_default="/student/assessments"),
        sa.Column("resource_ref_id", PG_UUID(as_uuid=True), nullable=True),
        sa.Column("is_checkpoint", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("unlock_criteria", JSONB, nullable=True),
    )
    op.create_index("ix_roadmap_template_units_template_id", "roadmap_template_units", ["template_id"])
    op.create_index(
        "idx_roadmap_tpl_unit_template_order",
        "roadmap_template_units",
        ["template_id", "unit_order"],
    )

    op.create_table(
        "student_roadmaps",
        *_base_columns(),
        sa.Column(
            "student_id",
            PG_UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "template_id",
            PG_UUID(as_uuid=True),
            sa.ForeignKey("roadmap_templates.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("current_band", sa.Float(), nullable=False, server_default="4.5"),
        sa.Column("target_band", sa.Float(), nullable=False, server_default="6.5"),
        sa.Column("weakest_skill", sa.String(length=50), nullable=True),
        sa.Column("expected_exam_date", sa.Date(), nullable=True),
        sa.Column("daily_study_minutes", sa.Integer(), nullable=False, server_default="45"),
        sa.Column("estimated_weeks", sa.Integer(), nullable=False, server_default="12"),
        sa.Column("current_stage", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("completion_pct", sa.Float(), nullable=False, server_default="0"),
        sa.Column("ai_narrative", sa.Text(), nullable=True),
        sa.Column("ai_narrative_updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("today_session_date", sa.Date(), nullable=True),
        sa.Column("today_session_steps", JSONB, nullable=True),
        sa.Column("signals_snapshot", JSONB, nullable=True),
        sa.Column("last_event_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_student_roadmaps_student_id", "student_roadmaps", ["student_id"])
    op.create_index(
        "uq_student_roadmap_active",
        "student_roadmaps",
        ["student_id"],
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL"),
    )

    op.create_table(
        "student_roadmap_units",
        *_base_columns(),
        sa.Column(
            "roadmap_id",
            PG_UUID(as_uuid=True),
            sa.ForeignKey("student_roadmaps.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "template_unit_id",
            PG_UUID(as_uuid=True),
            sa.ForeignKey("roadmap_template_units.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("stage_number", sa.Integer(), nullable=False),
        sa.Column("stage_title", sa.String(length=200), nullable=False),
        sa.Column("unit_order", sa.Integer(), nullable=False),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("skill", sa.String(length=50), nullable=False, server_default="general"),
        sa.Column("activity_type", sa.String(length=50), nullable=False, server_default="practice_test"),
        sa.Column("estimated_minutes", sa.Integer(), nullable=False, server_default="20"),
        sa.Column("action_url", sa.String(length=500), nullable=False, server_default="/student/assessments"),
        sa.Column("resource_ref_id", PG_UUID(as_uuid=True), nullable=True),
        sa.Column("is_checkpoint", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("status", sa.String(length=20), nullable=False, server_default="locked"),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("evidence", JSONB, nullable=True),
    )
    op.create_index("ix_student_roadmap_units_roadmap_id", "student_roadmap_units", ["roadmap_id"])
    op.create_index(
        "idx_student_roadmap_unit_roadmap_order",
        "student_roadmap_units",
        ["roadmap_id", "unit_order"],
    )

    op.create_table(
        "roadmap_events",
        *_base_columns(),
        sa.Column(
            "roadmap_id",
            PG_UUID(as_uuid=True),
            sa.ForeignKey("student_roadmaps.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "student_id",
            PG_UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("event_type", sa.String(length=50), nullable=False),
        sa.Column("summary_vi", sa.Text(), nullable=False),
        sa.Column("delta_band", sa.Float(), nullable=True),
        sa.Column("triggered_ai", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("payload", JSONB, nullable=True),
    )
    op.create_index("ix_roadmap_events_roadmap_id", "roadmap_events", ["roadmap_id"])
    op.create_index("ix_roadmap_events_student_id", "roadmap_events", ["student_id"])
    op.create_index(
        "idx_roadmap_events_student_created",
        "roadmap_events",
        ["student_id", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("idx_roadmap_events_student_created", table_name="roadmap_events")
    op.drop_index("ix_roadmap_events_student_id", table_name="roadmap_events")
    op.drop_index("ix_roadmap_events_roadmap_id", table_name="roadmap_events")
    op.drop_table("roadmap_events")

    op.drop_index("idx_student_roadmap_unit_roadmap_order", table_name="student_roadmap_units")
    op.drop_index("ix_student_roadmap_units_roadmap_id", table_name="student_roadmap_units")
    op.drop_table("student_roadmap_units")

    op.drop_index("uq_student_roadmap_active", table_name="student_roadmaps")
    op.drop_index("ix_student_roadmaps_student_id", table_name="student_roadmaps")
    op.drop_table("student_roadmaps")

    op.drop_index("idx_roadmap_tpl_unit_template_order", table_name="roadmap_template_units")
    op.drop_index("ix_roadmap_template_units_template_id", table_name="roadmap_template_units")
    op.drop_table("roadmap_template_units")

    op.drop_index("ix_roadmap_templates_code", table_name="roadmap_templates")
    op.drop_table("roadmap_templates")
