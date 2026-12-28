"""Pure class status computation and membership predicate helpers (repository-safe)."""

from __future__ import annotations

from datetime import date
from typing import Any

from sqlalchemy import and_, or_

from app.models.academic import Class, ClassStatus

OPERATIONAL_CLASS_STATUSES = (
    ClassStatus.ACTIVE,
    ClassStatus.ONGOING,
    ClassStatus.OPEN,
    ClassStatus.SCHEDULED,
)

NON_OPERATIONAL_STATUSES = (
    ClassStatus.CANCELLED,
    ClassStatus.POSTPONED,
    ClassStatus.DRAFT,
    ClassStatus.COMPLETED,
)


def compute_effective_class_status(
    status: ClassStatus | str,
    start_date: date | None,
    end_date: date | None,
    today: date | None = None,
) -> str:
    """Compute effective class status taking start_date/end_date into account."""
    ref = today or date.today()
    raw = status.value if isinstance(status, ClassStatus) else str(status).lower()

    if raw in {s.value for s in NON_OPERATIONAL_STATUSES}:
        return raw

    if raw in {s.value for s in OPERATIONAL_CLASS_STATUSES}:
        if end_date is not None and end_date < ref:
            return ClassStatus.COMPLETED.value
        if start_date is not None and start_date > ref:
            return ClassStatus.SCHEDULED.value
        return ClassStatus.ACTIVE.value

    return raw


def teacher_class_membership_filter(user_id: Any):
    """Unified filter for classes belonging to a teacher (main, substitute, or TA)."""
    return or_(
        Class.teacher_id == user_id,
        Class.substitute_teacher_id == user_id,
        Class.ta_id == user_id,
    )


def active_class_on_date_filter(today: date):
    """SQL predicate matching classes whose effective status on `today` is 'active'."""
    return and_(
        Class.status.in_(OPERATIONAL_CLASS_STATUSES),
        Class.start_date <= today,
        Class.end_date >= today,
    )


def upcoming_class_on_date_filter(today: date):
    """SQL predicate matching classes whose effective status on `today` is 'scheduled'."""
    return and_(
        Class.status.in_(OPERATIONAL_CLASS_STATUSES),
        Class.start_date > today,
    )


def completed_class_on_date_filter(today: date):
    """SQL predicate matching classes whose effective status on `today` is 'completed'."""
    return or_(
        Class.status == ClassStatus.COMPLETED,
        and_(
            Class.status.in_(OPERATIONAL_CLASS_STATUSES),
            Class.end_date < today,
        ),
    )
