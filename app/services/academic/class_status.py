"""Shared class status computation and DB synchronization helpers."""

from __future__ import annotations

from datetime import date
from typing import Any

from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from app.models.academic import Class, ClassStatus
from app.repositories.class_status_helpers import (
    NON_OPERATIONAL_STATUSES,
    OPERATIONAL_CLASS_STATUSES,
    active_class_on_date_filter,
    completed_class_on_date_filter,
    compute_effective_class_status,
    teacher_class_membership_filter,
    upcoming_class_on_date_filter,
)

__all__ = [
    "NON_OPERATIONAL_STATUSES",
    "OPERATIONAL_CLASS_STATUSES",
    "active_class_on_date_filter",
    "completed_class_on_date_filter",
    "compute_effective_class_status",
    "sync_class_statuses",
    "teacher_class_membership_filter",
    "upcoming_class_on_date_filter",
]


def sync_class_statuses(db: Session, today: date | None = None) -> dict[str, int]:
    """Bulk-update persisted class statuses based on start_date/end_date."""
    ref = today or date.today()

    completed_count = (
        db.query(Class)
        .filter(
            Class.deleted_at.is_(None),
            Class.status.in_(OPERATIONAL_CLASS_STATUSES),
            Class.end_date < ref,
        )
        .update({Class.status: ClassStatus.COMPLETED}, synchronize_session=False)
    )

    activated_count = (
        db.query(Class)
        .filter(
            Class.deleted_at.is_(None),
            Class.status == ClassStatus.SCHEDULED,
            Class.start_date <= ref,
            Class.end_date >= ref,
        )
        .update({Class.status: ClassStatus.ACTIVE}, synchronize_session=False)
    )

    return {
        "completed": int(completed_count or 0),
        "activated": int(activated_count or 0),
    }
