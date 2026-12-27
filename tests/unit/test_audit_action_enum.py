from app.models.audit_log import AuditAction, AuditLog


def test_audit_action_enum_contains_full_db_and_app_union():
    expected = {
        "INSERT",
        "CREATE",
        "UPDATE",
        "DELETE",
        "PUBLISH",
        "UNPUBLISH",
        "SUBMIT",
        "GRADE",
        "APPROVE",
        "REJECT",
        "PAY",
        "LOGIN",
        "LOGOUT",
        "LOGIN_FAILED",
        "PASSWORD_CHANGE",
        "PERMISSION_CHANGE",
    }
    assert {a.value for a in AuditAction} == expected


def test_audit_log_action_column_uses_audit_action_enum_name():
    assert AuditLog.__table__.c.action.type.name == "audit_action"
