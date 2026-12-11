"""Add OAuth fields, lead user link, message audit actor, and Center Support seed."""
import uuid
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "b9d0e1f2a3c4"
down_revision = "a8c9d0e1f2b3"
branch_labels = None
depends_on = None

CENTER_SUPPORT_EMAIL = "support@tungtung.edu.vn"
DEFAULT_WELCOME_MESSAGE = (
    "Xin chào! Cảm ơn bạn đã liên hệ Trung tâm Anh ngữ TungTung. "
    "Bạn đang quan tâm đến khóa học hay lộ trình IELTS nào? "
    "Đội ngũ tư vấn sẽ phản hồi bạn trong thời gian sớm nhất."
)
SETTING_KEYS = (
    "messaging.center_support_user_id",
    "messaging.center_welcome_enabled",
    "messaging.center_welcome_message",
)


def _get_inspector(bind):
    try:
        return sa.inspect(bind)
    except sa.exc.NoInspectionAvailable:
        return None


def _table_columns(inspector, table_name: str) -> dict[str, dict]:
    if inspector is None:
        return {}
    return {col["name"]: col for col in inspector.get_columns(table_name)}


def _table_indexes(inspector, table_name: str) -> set[str]:
    if inspector is None:
        return set()
    return {idx["name"] for idx in inspector.get_indexes(table_name)}


def upgrade():
    bind = op.get_bind()
    inspector = _get_inspector(bind)

    # 1. users: nullable password_hash, supabase_uid + partial unique index, auth_provider
    user_cols = _table_columns(inspector, "users")
    user_indexes = _table_indexes(inspector, "users")

    if not user_cols or (
        "password_hash" in user_cols and not user_cols["password_hash"].get("nullable", True)
    ):
        op.alter_column(
            "users",
            "password_hash",
            existing_type=sa.String(255),
            nullable=True,
        )

    if "supabase_uid" not in user_cols:
        op.add_column("users", sa.Column("supabase_uid", sa.String(128), nullable=True))

    if "auth_provider" not in user_cols:
        op.add_column(
            "users",
            sa.Column(
                "auth_provider",
                sa.String(32),
                nullable=False,
                server_default="local",
            ),
        )

    if "uq_users_supabase_uid_not_deleted" not in user_indexes:
        op.create_index(
            "uq_users_supabase_uid_not_deleted",
            "users",
            ["supabase_uid"],
            unique=True,
            postgresql_where=sa.text("supabase_uid IS NOT NULL AND deleted_at IS NULL"),
        )

    # 2. lead_contacts: user_id FK + index + safe backfill by LOWER(email)
    lead_cols = _table_columns(inspector, "lead_contacts")
    lead_indexes = _table_indexes(inspector, "lead_contacts")

    if "user_id" not in lead_cols:
        op.add_column(
            "lead_contacts",
            sa.Column(
                "user_id",
                postgresql.UUID(as_uuid=True),
                sa.ForeignKey("users.id", ondelete="SET NULL"),
                nullable=True,
            ),
        )

    if "idx_lead_contacts_user_id" not in lead_indexes:
        op.create_index("idx_lead_contacts_user_id", "lead_contacts", ["user_id"])

    op.execute(
        sa.text(
            """
            UPDATE lead_contacts lc
            SET user_id = (
                SELECT u.id
                FROM users u
                WHERE LOWER(u.email) = LOWER(lc.email)
                  AND u.deleted_at IS NULL
                ORDER BY u.created_at ASC
                LIMIT 1
            )
            WHERE lc.user_id IS NULL
              AND lc.deleted_at IS NULL
              AND EXISTS (
                  SELECT 1
                  FROM users u
                  WHERE LOWER(u.email) = LOWER(lc.email)
                    AND u.deleted_at IS NULL
              )
            """
        )
    )

    # 3. messages: acted_by_user_id FK + index
    message_cols = _table_columns(inspector, "messages")
    message_indexes = _table_indexes(inspector, "messages")

    if "acted_by_user_id" not in message_cols:
        op.add_column(
            "messages",
            sa.Column(
                "acted_by_user_id",
                postgresql.UUID(as_uuid=True),
                sa.ForeignKey("users.id", ondelete="SET NULL"),
                nullable=True,
            ),
        )

    if "idx_messages_acted_by_user_id" not in message_indexes:
        op.create_index("idx_messages_acted_by_user_id", "messages", ["acted_by_user_id"])

    # 4. system_settings: widen setting_value to Text
    setting_cols = _table_columns(inspector, "system_settings")
    if not setting_cols or not isinstance(
        setting_cols.get("setting_value", {}).get("type"), sa.Text
    ):
        op.alter_column(
            "system_settings",
            "setting_value",
            existing_type=sa.String(255),
            type_=sa.Text(),
            nullable=False,
        )

    # 5. Seed Center Support system account + default messaging settings
    seed_user_id = str(uuid.uuid4())
    op.execute(
        sa.text(
            """
            INSERT INTO users (
                id,
                email,
                password_hash,
                role,
                status,
                first_name,
                last_name,
                auth_provider,
                is_first_login,
                must_change_password,
                failed_login_attempts,
                wallet_balance
            )
            SELECT
                CAST(:seed_id AS UUID),
                :email,
                NULL,
                'office_admin',
                'active',
                'Trung tâm Anh ngữ',
                'TungTung',
                'system',
                false,
                false,
                0,
                0.00
            WHERE NOT EXISTS (
                SELECT 1
                FROM users
                WHERE LOWER(email) = LOWER(:email)
                  AND deleted_at IS NULL
            )
            """
        ).bindparams(seed_id=seed_user_id, email=CENTER_SUPPORT_EMAIL)
    )

    op.execute(
        sa.text(
            """
            INSERT INTO system_settings (setting_key, setting_value, description)
            SELECT
                'messaging.center_support_user_id',
                CAST(id AS TEXT),
                'UUID tài khoản hỗ trợ chính thức của Trung tâm Anh ngữ TungTung'
            FROM users
            WHERE LOWER(email) = LOWER(:email)
              AND deleted_at IS NULL
            ORDER BY created_at ASC
            LIMIT 1
            ON CONFLICT (setting_key) DO NOTHING
            """
        ).bindparams(email=CENTER_SUPPORT_EMAIL)
    )

    op.execute(
        sa.text(
            """
            INSERT INTO system_settings (setting_key, setting_value, description)
            VALUES (
                'messaging.center_welcome_enabled',
                'true',
                'Bật/tắt tin nhắn chào mừng tự động khi học viên nhắn tin cho Trung tâm'
            )
            ON CONFLICT (setting_key) DO NOTHING
            """
        )
    )

    op.execute(
        sa.text(
            """
            INSERT INTO system_settings (setting_key, setting_value, description)
            VALUES (
                'messaging.center_welcome_message',
                :welcome_message,
                'Nội dung tin nhắn chào mừng tự động từ Trung tâm Anh ngữ TungTung'
            )
            ON CONFLICT (setting_key) DO NOTHING
            """
        ).bindparams(welcome_message=DEFAULT_WELCOME_MESSAGE)
    )


def downgrade():
    bind = op.get_bind()
    inspector = _get_inspector(bind)

    # 1. Remove seeded system_settings & Center Support user
    op.execute(
        sa.text(
            "DELETE FROM system_settings WHERE setting_key IN :keys"
        ).bindparams(sa.bindparam("keys", value=list(SETTING_KEYS), expanding=True))
    )
    op.execute(
        sa.text(
            "DELETE FROM users WHERE LOWER(email) = LOWER(:email) AND auth_provider = 'system'"
        ).bindparams(email=CENTER_SUPPORT_EMAIL)
    )

    # 2. Revert system_settings.setting_value to String(255)
    setting_cols = _table_columns(inspector, "system_settings")
    if not setting_cols or isinstance(
        setting_cols.get("setting_value", {}).get("type"), sa.Text
    ):
        op.alter_column(
            "system_settings",
            "setting_value",
            existing_type=sa.Text(),
            type_=sa.String(255),
            nullable=False,
            postgresql_using="LEFT(setting_value, 255)",
        )

    # 3. Drop messages.acted_by_user_id + index
    message_cols = _table_columns(inspector, "messages")
    message_indexes = _table_indexes(inspector, "messages")
    if not message_indexes or "idx_messages_acted_by_user_id" in message_indexes:
        op.drop_index("idx_messages_acted_by_user_id", table_name="messages")
    if not message_cols or "acted_by_user_id" in message_cols:
        op.drop_column("messages", "acted_by_user_id")

    # 4. Drop lead_contacts.user_id + index
    lead_cols = _table_columns(inspector, "lead_contacts")
    lead_indexes = _table_indexes(inspector, "lead_contacts")
    if not lead_indexes or "idx_lead_contacts_user_id" in lead_indexes:
        op.drop_index("idx_lead_contacts_user_id", table_name="lead_contacts")
    if not lead_cols or "user_id" in lead_cols:
        op.drop_column("lead_contacts", "user_id")

    # 5. Drop users OAuth index & columns
    user_cols = _table_columns(inspector, "users")
    user_indexes = _table_indexes(inspector, "users")
    if not user_indexes or "uq_users_supabase_uid_not_deleted" in user_indexes:
        op.drop_index("uq_users_supabase_uid_not_deleted", table_name="users")
    if not user_cols or "auth_provider" in user_cols:
        op.drop_column("users", "auth_provider")
    if not user_cols or "supabase_uid" in user_cols:
        op.drop_column("users", "supabase_uid")
    if not user_cols or (
        "password_hash" in user_cols and user_cols["password_hash"].get("nullable", True)
    ):
        op.alter_column(
            "users",
            "password_hash",
            existing_type=sa.String(255),
            nullable=False,
        )
