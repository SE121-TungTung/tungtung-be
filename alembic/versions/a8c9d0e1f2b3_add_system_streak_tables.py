"""Add system-wide learning streak tables and default tiers."""
import uuid
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "a8c9d0e1f2b3"
down_revision = "f7e2c9a41b60"
branch_labels = None
depends_on = None


def _audit_columns():
    return [
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("updated_by", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=True),
    ]


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    if "streak_tiers" not in existing_tables:
        op.create_table(
            "streak_tiers",
            *_audit_columns(),
            sa.Column("name", sa.String(100), nullable=False),
            sa.Column("min_days", sa.Integer(), nullable=False),
            sa.Column("badge_label", sa.String(100), nullable=False),
            sa.Column("badge_icon_key", sa.String(50), nullable=False, server_default="flame"),
            sa.Column("badge_image_url", sa.String(500), nullable=True),
            sa.Column("badge_color", sa.String(30), nullable=False, server_default="#d62839"),
            sa.Column("avatar_frame_style", sa.String(50), nullable=False, server_default="cyan_ring"),
            sa.Column("avatar_frame_color", sa.String(30), nullable=False, server_default="#4ba3c3"),
            sa.Column("avatar_frame_image_url", sa.String(500), nullable=True),
            sa.Column("description", sa.Text(), nullable=True),
            sa.Column("display_order", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.CheckConstraint("min_days >= 1", name="ck_streak_tiers_min_days_positive"),
        )
        op.create_index(
            "uq_streak_tiers_min_days_active",
            "streak_tiers",
            ["min_days"],
            unique=True,
            postgresql_where=sa.text("deleted_at IS NULL"),
        )
        op.create_index(
            "idx_streak_tiers_active_days",
            "streak_tiers",
            ["is_active", "min_days"],
            postgresql_where=sa.text("deleted_at IS NULL"),
        )

    if "user_daily_activities" not in existing_tables:
        op.create_table(
            "user_daily_activities",
            *_audit_columns(),
            sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("activity_date", sa.Date(), nullable=False),
            sa.Column("activity_type", sa.String(40), nullable=False),
            sa.Column("activity_count", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("qualifies_streak", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("xp_earned", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("source_refs", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
            sa.Column("first_activity_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("last_activity_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.CheckConstraint("activity_count >= 0", name="ck_user_daily_activity_count_non_neg"),
        )
        op.create_index(
            "uq_user_daily_activity_active",
            "user_daily_activities",
            ["user_id", "activity_date", "activity_type"],
            unique=True,
            postgresql_where=sa.text("deleted_at IS NULL"),
        )
        op.create_index(
            "idx_user_daily_activity_user_date",
            "user_daily_activities",
            ["user_id", "activity_date"],
            postgresql_where=sa.text("deleted_at IS NULL"),
        )
        op.create_index(
            "idx_user_daily_activity_date_type",
            "user_daily_activities",
            ["activity_date", "activity_type"],
            postgresql_where=sa.text("deleted_at IS NULL"),
        )

    if "user_streaks" not in existing_tables:
        op.create_table(
            "user_streaks",
            *_audit_columns(),
            sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, unique=True),
            sa.Column("current_streak", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("longest_streak", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("last_active_date", sa.Date(), nullable=True),
            sa.Column("streak_started_date", sa.Date(), nullable=True),
            sa.Column("total_active_days", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("current_tier_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("streak_tiers.id", ondelete="SET NULL"), nullable=True),
            sa.Column("last_reminded_date", sa.Date(), nullable=True),
            sa.Column("timezone", sa.String(50), nullable=False, server_default="Asia/Ho_Chi_Minh"),
            sa.CheckConstraint("current_streak >= 0", name="ck_user_streaks_current_non_neg"),
            sa.CheckConstraint("longest_streak >= 0", name="ck_user_streaks_longest_non_neg"),
        )
        op.create_index("idx_user_streaks_last_active", "user_streaks", ["last_active_date"])
        op.create_index("idx_user_streaks_tier_id", "user_streaks", ["current_tier_id"])

    # Seed 5 default tiers if streak_tiers is empty
    existing_count = bind.execute(sa.text("SELECT COUNT(*) FROM streak_tiers WHERE deleted_at IS NULL")).scalar()
    if not existing_count:
        default_tiers = [
            {
                "id": uuid.uuid4(),
                "name": "Khởi Bước",
                "min_days": 3,
                "badge_label": "Tia Lửa Nhỏ",
                "badge_icon_key": "spark",
                "badge_color": "#4ba3c3",
                "avatar_frame_style": "cyan_ring",
                "avatar_frame_color": "#4ba3c3",
                "description": "Duy trì thói quen học tập 3 ngày liên tiếp.",
                "display_order": 1,
                "is_active": True,
            },
            {
                "id": uuid.uuid4(),
                "name": "Kiên Trì",
                "min_days": 7,
                "badge_label": "Ngọn Lửa Bền",
                "badge_icon_key": "flame",
                "badge_color": "#d62839",
                "avatar_frame_style": "crimson_flame",
                "avatar_frame_color": "#d62839",
                "description": "Hoàn thành trọn vẹn 1 tuần học tập liên tục.",
                "display_order": 2,
                "is_active": True,
            },
            {
                "id": uuid.uuid4(),
                "name": "Bền Bỉ",
                "min_days": 14,
                "badge_label": "Khiên Chuyên Cần",
                "badge_icon_key": "shield",
                "badge_color": "#175676",
                "avatar_frame_style": "aurora_prism",
                "avatar_frame_color": "#2484b5",
                "description": "2 tuần không ngừng nghỉ trên mọi kỹ năng.",
                "display_order": 3,
                "is_active": True,
            },
            {
                "id": uuid.uuid4(),
                "name": "Chiến Binh",
                "min_days": 30,
                "badge_label": "Vương Miện 30 Ngày",
                "badge_icon_key": "crown",
                "badge_color": "#d97706",
                "avatar_frame_style": "gold_laurel",
                "avatar_frame_color": "#f59e0b",
                "description": "1 tháng bứt phá kỷ luật học tập mỗi ngày.",
                "display_order": 4,
                "is_active": True,
            },
            {
                "id": uuid.uuid4(),
                "name": "Huyền Thoại",
                "min_days": 100,
                "badge_label": "Phượng Hoàng 100",
                "badge_icon_key": "phoenix",
                "badge_color": "#ba324f",
                "avatar_frame_style": "royal_crest",
                "avatar_frame_color": "#d62839",
                "description": "Cột mốc 100 ngày liên tiếp đáng ngưỡng mộ.",
                "display_order": 5,
                "is_active": True,
            },
        ]
        streak_tiers_table = sa.table(
            "streak_tiers",
            sa.column("id", postgresql.UUID(as_uuid=True)),
            sa.column("name", sa.String),
            sa.column("min_days", sa.Integer),
            sa.column("badge_label", sa.String),
            sa.column("badge_icon_key", sa.String),
            sa.column("badge_color", sa.String),
            sa.column("avatar_frame_style", sa.String),
            sa.column("avatar_frame_color", sa.String),
            sa.column("description", sa.Text),
            sa.column("display_order", sa.Integer),
            sa.column("is_active", sa.Boolean),
        )
        op.bulk_insert(streak_tiers_table, default_tiers)


def downgrade():
    op.drop_index("idx_user_streaks_tier_id", table_name="user_streaks")
    op.drop_index("idx_user_streaks_last_active", table_name="user_streaks")
    op.drop_table("user_streaks")

    op.drop_index("idx_user_daily_activity_date_type", table_name="user_daily_activities")
    op.drop_index("idx_user_daily_activity_user_date", table_name="user_daily_activities")
    op.drop_index("uq_user_daily_activity_active", table_name="user_daily_activities")
    op.drop_table("user_daily_activities")

    op.drop_index("idx_streak_tiers_active_days", table_name="streak_tiers")
    op.drop_index("uq_streak_tiers_min_days_active", table_name="streak_tiers")
    op.drop_table("streak_tiers")
