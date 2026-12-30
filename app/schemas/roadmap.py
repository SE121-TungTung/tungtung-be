"""Pydantic schemas for curriculum-centric DB Roadmap (Cluster B Phase 4)."""

from datetime import date, datetime
from typing import Any, Dict, List, Optional
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class DailySessionStepOut(BaseModel):
    id: str
    step_number: int
    activity_type: str
    title: str
    reason_vi: str
    signal_source: str
    duration_minutes: int
    action_url: str
    completed: bool = False


class RoadmapUnitOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    stage_number: int
    stage_title: str
    unit_order: int
    title: str
    description: Optional[str] = None
    skill: str
    activity_type: str
    estimated_minutes: int
    action_url: str
    resource_ref_id: Optional[UUID] = None
    is_checkpoint: bool = False
    status: str
    completed_at: Optional[datetime] = None


class RoadmapEventOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    event_type: str
    summary_vi: str
    delta_band: Optional[float] = None
    triggered_ai: bool = False
    created_at: Optional[datetime] = None


class StudentRoadmapResponse(BaseModel):
    id: UUID
    student_id: UUID
    template_id: Optional[UUID] = None
    current_band: float
    target_band: float
    weakest_skill: Optional[str] = None
    expected_exam_date: Optional[date] = None
    daily_study_minutes: int
    estimated_weeks: int
    current_stage: int
    completion_pct: float
    ai_narrative: Optional[str] = None
    ai_narrative_updated_at: Optional[datetime] = None
    today_session_date: Optional[date] = None
    today_session_steps: List[DailySessionStepOut] = Field(default_factory=list)
    signals_snapshot: Dict[str, Any] = Field(default_factory=dict)
    last_event_at: Optional[datetime] = None
    units: List[RoadmapUnitOut] = Field(default_factory=list)
    events: List[RoadmapEventOut] = Field(default_factory=list)


class RoadmapGoalUpdateRequest(BaseModel):
    target_band: Optional[float] = Field(None, ge=4.0, le=9.0)
    expected_exam_date: Optional[date] = None
    daily_study_minutes: Optional[int] = Field(None, ge=15, le=240)
