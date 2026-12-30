"""Repository layer for Curriculum-Centric DB Roadmaps (Cluster B Phase 4)."""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import List, Optional
from uuid import UUID

from sqlalchemy.orm import Session

from app.models.roadmap import (
    RoadmapEvent,
    RoadmapTemplate,
    RoadmapTemplateUnit,
    StudentRoadmap,
    StudentRoadmapUnit,
)


class RoadmapRepository:
    def list_active_templates(self, db: Session) -> List[RoadmapTemplate]:
        return (
            db.query(RoadmapTemplate)
            .filter(
                RoadmapTemplate.is_active.is_(True),
                RoadmapTemplate.deleted_at.is_(None),
            )
            .order_by(RoadmapTemplate.band_min.asc())
            .all()
        )

    def get_template_units(
        self, db: Session, template_id: UUID
    ) -> List[RoadmapTemplateUnit]:
        return (
            db.query(RoadmapTemplateUnit)
            .filter(
                RoadmapTemplateUnit.template_id == template_id,
                RoadmapTemplateUnit.deleted_at.is_(None),
            )
            .order_by(RoadmapTemplateUnit.unit_order.asc())
            .all()
        )

    def get_student_roadmap(
        self, db: Session, student_id: UUID
    ) -> Optional[StudentRoadmap]:
        return (
            db.query(StudentRoadmap)
            .filter(
                StudentRoadmap.student_id == student_id,
                StudentRoadmap.deleted_at.is_(None),
            )
            .first()
        )

    def create_student_roadmap(
        self, db: Session, roadmap: StudentRoadmap
    ) -> StudentRoadmap:
        db.add(roadmap)
        db.flush()
        return roadmap

    def get_roadmap_units(
        self, db: Session, roadmap_id: UUID
    ) -> List[StudentRoadmapUnit]:
        return (
            db.query(StudentRoadmapUnit)
            .filter(
                StudentRoadmapUnit.roadmap_id == roadmap_id,
                StudentRoadmapUnit.deleted_at.is_(None),
            )
            .order_by(StudentRoadmapUnit.unit_order.asc())
            .all()
        )

    def get_unit_by_id_and_roadmap(
        self, db: Session, unit_id: UUID, roadmap_id: UUID
    ) -> Optional[StudentRoadmapUnit]:
        return (
            db.query(StudentRoadmapUnit)
            .filter(
                StudentRoadmapUnit.id == unit_id,
                StudentRoadmapUnit.roadmap_id == roadmap_id,
                StudentRoadmapUnit.deleted_at.is_(None),
            )
            .first()
        )

    def soft_delete_units(self, db: Session, roadmap_id: UUID) -> None:
        now = datetime.now(timezone.utc)
        rows = self.get_roadmap_units(db, roadmap_id)
        for row in rows:
            row.deleted_at = now
        db.flush()

    def create_event(self, db: Session, event: RoadmapEvent) -> RoadmapEvent:
        db.add(event)
        db.flush()
        return event

    def list_recent_events(
        self, db: Session, roadmap_id: UUID, limit: int = 15
    ) -> List[RoadmapEvent]:
        return (
            db.query(RoadmapEvent)
            .filter(
                RoadmapEvent.roadmap_id == roadmap_id,
                RoadmapEvent.deleted_at.is_(None),
            )
            .order_by(RoadmapEvent.created_at.desc())
            .limit(limit)
            .all()
        )

    def list_stale_daily_roadmaps(
        self, db: Session, today_vn: date, limit: int = 200
    ) -> List[StudentRoadmap]:
        from sqlalchemy import or_

        return (
            db.query(StudentRoadmap)
            .filter(
                StudentRoadmap.deleted_at.is_(None),
                or_(
                    StudentRoadmap.today_session_date.is_(None),
                    StudentRoadmap.today_session_date < today_vn,
                ),
            )
            .limit(limit)
            .all()
        )


roadmap_repo = RoadmapRepository()
