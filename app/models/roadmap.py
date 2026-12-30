"""Curriculum-centric DB Roadmap models (Cluster B Phase 4).

5 tables (all inherit BaseModel with UUID PK + soft-delete deleted_at):
  - RoadmapTemplate       (4 band-range templates: 3.5->4.5, 4.5->5.5, 5.5->6.5, 6.5->7.5+)
  - RoadmapTemplateUnit   (10 units across 3 stages per template)
  - StudentRoadmap        (persisted personal roadmap + daily 4-step session + 6-signal snapshot)
  - StudentRoadmapUnit    (per-student instantiated units with locked/available/in_progress/completed)
  - RoadmapEvent          (immutable change log explaining every automatic roadmap update)
"""

from sqlalchemy import (
    Boolean,
    Column,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import relationship

from app.models.base import BaseModel


class RoadmapTemplate(BaseModel):
    __tablename__ = "roadmap_templates"

    code = Column(String(50), nullable=False, unique=True, index=True)
    title = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    band_min = Column(Float, nullable=False)
    band_max = Column(Float, nullable=False)
    target_band = Column(Float, nullable=False)
    estimated_weeks = Column(Integer, nullable=False, default=12)
    is_active = Column(Boolean, nullable=False, default=True)

    units = relationship(
        "RoadmapTemplateUnit",
        back_populates="template",
        cascade="all, delete-orphan",
        order_by="RoadmapTemplateUnit.unit_order",
    )


class RoadmapTemplateUnit(BaseModel):
    __tablename__ = "roadmap_template_units"
    __table_args__ = (
        Index("idx_roadmap_tpl_unit_template_order", "template_id", "unit_order"),
    )

    template_id = Column(
        PG_UUID(as_uuid=True),
        ForeignKey("roadmap_templates.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    stage_number = Column(Integer, nullable=False)
    stage_title = Column(String(200), nullable=False)
    unit_order = Column(Integer, nullable=False)
    title = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    skill = Column(String(50), nullable=False, default="general")
    activity_type = Column(String(50), nullable=False, default="practice_test")
    estimated_minutes = Column(Integer, nullable=False, default=20)
    target_action_url = Column(String(500), nullable=False, default="/student/assessments")
    resource_ref_id = Column(PG_UUID(as_uuid=True), nullable=True)
    is_checkpoint = Column(Boolean, nullable=False, default=False)
    unlock_criteria = Column(JSONB, nullable=True)

    template = relationship("RoadmapTemplate", back_populates="units")


class StudentRoadmap(BaseModel):
    __tablename__ = "student_roadmaps"
    __table_args__ = (
        Index(
            "uq_student_roadmap_active",
            "student_id",
            unique=True,
            postgresql_where=Column("deleted_at").is_(None),
        ),
    )

    student_id = Column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    template_id = Column(
        PG_UUID(as_uuid=True),
        ForeignKey("roadmap_templates.id", ondelete="SET NULL"),
        nullable=True,
    )
    current_band = Column(Float, nullable=False, default=4.5)
    target_band = Column(Float, nullable=False, default=6.5)
    weakest_skill = Column(String(50), nullable=True)
    expected_exam_date = Column(Date, nullable=True)
    daily_study_minutes = Column(Integer, nullable=False, default=45)
    estimated_weeks = Column(Integer, nullable=False, default=12)
    current_stage = Column(Integer, nullable=False, default=1)
    completion_pct = Column(Float, nullable=False, default=0.0)
    ai_narrative = Column(Text, nullable=True)
    ai_narrative_updated_at = Column(DateTime(timezone=True), nullable=True)
    today_session_date = Column(Date, nullable=True)
    today_session_steps = Column(JSONB, nullable=True)
    signals_snapshot = Column(JSONB, nullable=True)
    last_event_at = Column(DateTime(timezone=True), nullable=True)

    template = relationship("RoadmapTemplate")
    units = relationship(
        "StudentRoadmapUnit",
        back_populates="roadmap",
        cascade="all, delete-orphan",
        order_by="StudentRoadmapUnit.unit_order",
    )
    events = relationship(
        "RoadmapEvent",
        back_populates="roadmap",
        cascade="all, delete-orphan",
        order_by="desc(RoadmapEvent.created_at)",
    )


class StudentRoadmapUnit(BaseModel):
    __tablename__ = "student_roadmap_units"
    __table_args__ = (
        Index("idx_student_roadmap_unit_roadmap_order", "roadmap_id", "unit_order"),
    )

    roadmap_id = Column(
        PG_UUID(as_uuid=True),
        ForeignKey("student_roadmaps.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    template_unit_id = Column(
        PG_UUID(as_uuid=True),
        ForeignKey("roadmap_template_units.id", ondelete="SET NULL"),
        nullable=True,
    )
    stage_number = Column(Integer, nullable=False)
    stage_title = Column(String(200), nullable=False)
    unit_order = Column(Integer, nullable=False)
    title = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    skill = Column(String(50), nullable=False, default="general")
    activity_type = Column(String(50), nullable=False, default="practice_test")
    estimated_minutes = Column(Integer, nullable=False, default=20)
    action_url = Column(String(500), nullable=False, default="/student/assessments")
    resource_ref_id = Column(PG_UUID(as_uuid=True), nullable=True)
    is_checkpoint = Column(Boolean, nullable=False, default=False)
    status = Column(String(20), nullable=False, default="locked")
    completed_at = Column(DateTime(timezone=True), nullable=True)
    evidence = Column(JSONB, nullable=True)

    roadmap = relationship("StudentRoadmap", back_populates="units")


class RoadmapEvent(BaseModel):
    __tablename__ = "roadmap_events"
    __table_args__ = (
        Index("idx_roadmap_events_student_created", "student_id", "created_at"),
    )

    roadmap_id = Column(
        PG_UUID(as_uuid=True),
        ForeignKey("student_roadmaps.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    student_id = Column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    event_type = Column(String(50), nullable=False)
    summary_vi = Column(Text, nullable=False)
    delta_band = Column(Float, nullable=True)
    triggered_ai = Column(Boolean, nullable=False, default=False)
    payload = Column(JSONB, nullable=True)

    roadmap = relationship("StudentRoadmap", back_populates="events")
