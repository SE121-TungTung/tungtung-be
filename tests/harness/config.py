"""Configuration, allowlists, and architectural ratchets for the BE Audit Harness."""

from __future__ import annotations

from pathlib import Path

BE_ROOT = Path(__file__).resolve().parents[2]

ALLOWED_ROOT_FILES = {
    ".coverage",
    ".coveragerc",
    ".dockerignore",
    ".env",
    ".env.example",
    ".env.production.example",
    ".gitignore",
    "Dockerfile",
    "README.md",
    "alembic.ini",
    "docker-compose.yml",
    "pytest.ini",
    "requirements.txt",
    "seed_data.py",
}

ALLOWED_ROOT_DIRS = {
    ".cache",
    ".git",
    ".github",
    ".pytest_cache",
    ".venv",
    "__pycache__",
    "alembic",
    "app",
    "artifacts",
    "crawled_data",
    "docs",
    "media",
    "scripts",
    "tests",
    "venv",
}

ALLOWED_APP_ITEMS = {
    "__init__.py",
    "__pycache__",
    "core",
    "dependencies.py",
    "main.py",
    "models",
    "repositories",
    "routers",
    "schemas",
    "services",
    "tasks",
    "templates",
}

ALLOWED_SCRIPT_ROOT_FILES = {
    "README.md",
    "harness.py",
}

ALLOWED_SCRIPT_SUBDIRS = {
    "__pycache__",
    "benchmarks",
    "data",
    "diagnostics",
    "maintenance",
    "ml",
    "seeds",
}

ALLOWED_TEST_SUBDIRS = {
    "__pycache__",
    "e2e",
    "experiments",
    "harness",
    "unit",
}

ALLOWED_SERVICES_ROOT_FILES = {
    "__init__.py",
    "base.py",
}

ALLOWED_SERVICES_SUBDIRS = {
    "__pycache__",
    "academic",
    "adaptive_quiz",
    "ai",
    "analytics",
    "class_post",
    "finance",
    "flashcard",
    "infra",
    "kpi",
    "message",
    "pronunciation",
    "schedule",
    "self_study",
    "streak",
    "system",
    "test",
    "vocabulary",
}

ALLOWED_SCHEMAS_ROOT_FILES = {
    "__init__.py",
    "base_schema.py",
    "generator.py",
}

ALLOWED_SCHEMAS_SUBDIRS = {
    "__pycache__",
    "academic",
    "adaptive_quiz",
    "ai",
    "class_post",
    "finance",
    "flashcard",
    "kpi",
    "message",
    "pronunciation",
    "schedule",
    "self_study",
    "streak",
    "system",
    "test",
    "vocabulary",
}

AUTH_DEPENDENCY_NAMES = {
    "get_current_user",
    "get_current_active_user",
    "get_current_admin_user",
    "get_current_teacher_or_admin",
    "get_current_teacher_ta_or_admin",
    "role_checker",
    "require_non_guest",
    "get_current_user_optional",
    "verify_internal_api_key",
    "_resolve_agent_student_user",
}

EXPLICIT_PUBLIC_ROUTES = {
    ("GET", "/"),
    ("GET", "/health"),
    ("GET", "/api/v1/active"),
    ("GET", "/api/v1/by-level/{level}"),
    ("GET", "/api/v1/courses"),
    ("GET", "/api/v1/courses/{id}"),
    ("GET", "/api/v1/search"),
    ("POST", "/api/v1/auth/guest-login"),
    ("POST", "/api/v1/auth/login"),
    ("POST", "/api/v1/auth/login-json"),
    ("POST", "/api/v1/auth/logout"),
    ("POST", "/api/v1/auth/oauth/supabase"),
    ("POST", "/api/v1/auth/password-reset/confirm"),
    ("POST", "/api/v1/auth/password-reset/request"),
    ("POST", "/api/v1/auth/password-reset/validate-token"),
    ("POST", "/api/v1/auth/refresh"),
    ("POST", "/api/v1/auth/register"),
    ("POST", "/api/v1/auth/register/request-otp"),
    ("POST", "/api/v1/payments/webhooks/{gateway}"),
    ("POST", "/api/v1/wallet/topup/webhook"),
    ("GET", "/api/v1/pronunciation/drill-suggestions"),
    ("GET", "/api/v1/public/classes/open"),
    ("GET", "/api/v1/public/courses"),
    ("POST", "/api/v1/public/leads"),
    ("GET", "/api/v1/public/quota"),
    ("GET", "/api/v1/chatbot/agent-tools/public/courses"),
    ("GET", "/api/v1/chatbot/agent-tools/public/open-classes"),
    ("GET", "/api/v1/tests/public"),
    ("GET", "/api/v1/tests/public/{test_id}"),
    ("POST", "/api/v1/tests/{test_id}/guest-start"),
    ("GET", "/api/v1/tests/attempts/guest/active"),
    ("GET", "/api/v1/tests/attempts/guest/history"),
    ("GET", "/api/v1/tests/attempts/guest/{attempt_id}"),
    ("POST", "/api/v1/tests/attempts/guest/{attempt_id}/cancel"),
    ("POST", "/api/v1/tests/attempts/guest/{attempt_id}/submit"),
}

# Legacy direct db.query / db.execute ratchet per router (excluding generic_crud.py CRUDBase).
# New routers MUST stay at 0; existing routers must not exceed their ratcheted ceiling.
ROUTER_DIRECT_DB_RATCHET = {
    "analytics.py": 24,
    "attendance.py": 3,
    "chatbot.py": 30,
    "class_post_comments.py": 1,
    "class_posts.py": 1,
    "classes.py": 3,
    "enrollment.py": 7,
    "flashcard.py": 1,
    "generic_crud.py": 5,
    "lead.py": 2,
    "notification.py": 2,
    "public.py": 3,
    "recommendation.py": 4,
    "report.py": 1,
    "self_study.py": 3,
    "system_health.py": 7,
    "users.py": 3,
    "wallet.py": 1,
}

# Existing routers not yet declaring ResponseWrapperRoute; any new router must use ResponseWrapperRoute.
ROUTERS_WITHOUT_WRAPPER_ALLOWLIST = {
    "audit_log.py",
    "generic_crud.py",
    "invoice.py",
    "kpi.py",
    "lead.py",
    "payment.py",
    "public.py",
    "refund.py",
    "report.py",
    "wallet.py",
}

# Legacy cross-layer imports tolerated as existing debt; all new reverse imports fail immediately.
REVERSE_LAYER_IMPORT_ALLOWLIST = {
    ("app/repositories/class_session.py", "app.routers.generic_crud"),
    ("app/repositories/course.py", "app.routers.generic_crud"),
    ("app/repositories/message.py", "app.routers.generic_crud"),
    ("app/repositories/room.py", "app.routers.generic_crud"),
    ("app/services/academic/enrollment_service.py", "app.routers.generic_crud"),
    ("app/repositories/user.py", "app.services.academic.enrollment_service"),
}

# Log, junction, and config/snapshot tables documented without soft-delete column deleted_at.
MODELS_WITHOUT_SOFT_DELETE_ALLOWLIST = {
    "audit_logs",
    "chat_room_members",
    "class_post_downloads",
    "class_post_reactions",
    "class_post_views",
    "file_uploads",
    "kpi_approval_logs",
    "kpi_disputes",
    "kpi_metric_results",
    "kpi_periods",
    "kpi_records",
    "kpi_template_metrics",
    "kpi_templates",
    "message_recipients",
    "messages",
    "notifications",
    "payroll_runs",
    "salaries",
    "salary_adjustments",
    "support_calc_entries",
    "system_settings",
    "teacher_payroll_configs",
}

MODELS_WITHOUT_ID_PK_ALLOWLIST = {
    "teacher_payroll_configs",
}
