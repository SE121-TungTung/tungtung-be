"""Repository operations used by the atomic schedule proposal apply flow."""

from datetime import date
from typing import List, Optional, Sequence
from uuid import UUID

from sqlalchemy.orm import Session

from app.models.academic import Class, Room
from app.models.ga_schedule import GARun, GAScheduleProposal
from app.models.session_attendance import ClassSession
from app.models.user import User


class ScheduleApplyRepository:
    """Keep schedule apply queries out of the service's business logic."""

    def get_run_for_update(self, db: Session, run_id: UUID) -> Optional[GARun]:
        return (
            db.query(GARun)
            .filter(GARun.id == run_id, GARun.deleted_at.is_(None))
            .with_for_update()
            .first()
        )

    def get_proposals(self, db: Session, run_id: UUID) -> List[GAScheduleProposal]:
        return (
            db.query(GAScheduleProposal)
            .filter(
                GAScheduleProposal.ga_run_id == run_id,
                GAScheduleProposal.deleted_at.is_(None),
            )
            .order_by(GAScheduleProposal.session_date, GAScheduleProposal.start_time)
            .all()
        )

    def lock_resources(
        self,
        db: Session,
        teacher_ids: Sequence[UUID],
        room_ids: Sequence[UUID],
        class_ids: Sequence[UUID] = (),
    ) -> None:
        if teacher_ids:
            db.query(User.id).filter(User.id.in_(teacher_ids)).order_by(User.id).with_for_update().all()
        if room_ids:
            db.query(Room.id).filter(Room.id.in_(room_ids)).order_by(Room.id).with_for_update().all()
        if class_ids:
            db.query(Class.id).filter(Class.id.in_(class_ids)).order_by(Class.id).with_for_update().all()

    def get_capacity_map(
        self,
        db: Session,
        class_ids: Sequence[UUID],
        room_ids: Sequence[UUID],
    ) -> dict[tuple[UUID, UUID], tuple[int, int]]:
        if not class_ids or not room_ids:
            return {}
        classes = (
            db.query(Class)
            .filter(Class.id.in_(class_ids), Class.deleted_at.is_(None))
            .all()
        )
        rooms = (
            db.query(Room)
            .filter(Room.id.in_(room_ids), Room.deleted_at.is_(None))
            .all()
        )
        return {
            (class_record.id, room_record.id): (
                class_record.current_students
                if class_record.current_students > 0
                else class_record.max_students,
                room_record.capacity,
            )
            for class_record in classes
            for room_record in rooms
        }

    def get_class_names(
        self, db: Session, class_ids: Sequence[UUID]
    ) -> dict[UUID, str]:
        if not class_ids or not hasattr(db, "query"):
            return {}
        rows = (
            db.query(Class.id, Class.name)
            .filter(Class.id.in_(class_ids), Class.deleted_at.is_(None))
            .all()
        )
        return {row[0]: row[1] for row in rows}

    def get_sessions_for_dates(
        self, db: Session, session_dates: Sequence[date]
    ) -> List[ClassSession]:
        if not session_dates:
            return []
        return (
            db.query(ClassSession)
            .filter(
                ClassSession.session_date.in_(session_dates),
                ClassSession.deleted_at.is_(None),
            )
            .all()
        )

    def get_sessions_for_classes_in_range(
        self,
        db: Session,
        class_ids: Sequence[UUID],
        start_date: date,
        end_date: date,
    ) -> List[ClassSession]:
        if not class_ids or not hasattr(db, "query"):
            return []
        return (
            db.query(ClassSession)
            .filter(
                ClassSession.class_id.in_(class_ids),
                ClassSession.session_date >= start_date,
                ClassSession.session_date <= end_date,
                ClassSession.deleted_at.is_(None),
                ClassSession.status != "cancelled",
            )
            .all()
        )

    def get_room_buffers(
        self, db: Session, room_ids: Sequence[UUID]
    ) -> dict[UUID, int]:
        if not room_ids or not hasattr(db, "query"):
            return {}
        rooms = (
            db.query(Room)
            .filter(Room.id.in_(room_ids), Room.deleted_at.is_(None))
            .all()
        )
        result: dict[UUID, int] = {}
        for r in rooms:
            raw_buf = getattr(r, "changeover_buffer_minutes", 0)
            result[r.id] = (
                raw_buf
                if isinstance(raw_buf, int) and not isinstance(raw_buf, bool)
                else 0
            )
        return result


schedule_apply_repository = ScheduleApplyRepository()
