"""Pydantic schemas for Adaptive Quiz (CAT & IRT)."""

from datetime import datetime
from typing import Any, Dict, List, Optional
from uuid import UUID

from pydantic import BaseModel, Field, ConfigDict


class StartSessionRequest(BaseModel):
    skill_area: str = Field(
        ...,
        description="Skill area for test: reading, listening, grammar, vocabulary, or mixed",
    )
    max_items: Optional[int] = Field(20, ge=5, le=40, description="Max questions in session")
    purpose: Optional[str] = Field(
        "practice",
        description="Session purpose: practice | placement | progress_check | roadmap_checkpoint",
    )


class ThetaHistoryPoint(BaseModel):
    item_position: int
    theta: float
    se: float
    is_correct: Optional[bool] = None
    question_id: Optional[str] = None
    a: Optional[float] = None
    b: Optional[float] = None
    c: Optional[float] = None
    fisher_info: Optional[float] = None
    skill_area: Optional[str] = None
    question_type: Optional[str] = None


class InspectorInfo(BaseModel):
    irt_a: float
    irt_b: float
    irt_c: float
    fisher_info: float
    selection_reason: str
    skill_area: str
    question_type: str


class AdaptiveSessionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    user_id: UUID
    skill_area: str
    purpose: str = "practice"
    assignment_id: Optional[UUID] = None
    blueprint: Optional[Dict[str, float]] = None
    skill_breakdown: Optional[Dict[str, Any]] = None
    report: Optional[Dict[str, Any]] = None
    theta_initial: float
    theta_current: float
    theta_final: Optional[float] = None
    se_current: float
    se_final: Optional[float] = None
    items_administered: int
    max_items: int
    stop_reason: Optional[str] = None
    estimated_band: Optional[float] = None
    status: str
    started_at: datetime
    completed_at: Optional[datetime] = None
    theta_history: List[Dict[str, Any]] = []


class NextQuestionResponse(BaseModel):
    question_id: UUID
    item_position: int
    title: str
    question_text: str
    question_type: str
    skill_area: str
    passage_title: Optional[str] = None
    passage_text: Optional[str] = None
    instructions: Optional[str] = None
    options: Optional[Any] = None
    audio_url: Optional[str] = None
    image_url: Optional[str] = None
    current_theta: float
    current_se: float
    items_administered: int
    max_items: int
    inspector: Optional[InspectorInfo] = None


class SubmitResponseRequest(BaseModel):
    question_id: UUID
    response_data: Any = Field(..., description="Student response, e.g. option ID, text, etc.")
    time_spent_seconds: Optional[int] = Field(None, ge=0)


class SubmitResponseResponse(BaseModel):
    item_position: int
    is_correct: bool
    correct_answer: Optional[str] = None
    explanation: Optional[str] = None
    theta_before: float
    theta_after: float
    se_before: float
    se_after: float
    is_finished: bool
    stop_reason: Optional[str] = None
    estimated_band: Optional[float] = None


class FinishSessionResponse(BaseModel):
    id: UUID
    status: str
    purpose: str = "practice"
    theta_final: Optional[float] = None
    se_final: Optional[float] = None
    estimated_band: Optional[float] = None
    items_administered: int
    stop_reason: str
    started_at: datetime
    completed_at: datetime
    theta_history: List[Dict[str, Any]]
    skill_breakdown: Optional[Dict[str, Any]] = None
    report: Optional[Dict[str, Any]] = None


class QuestionIRTRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    title: str
    question_text: str
    question_type: str
    skill_area: str
    difficulty_level: Optional[str] = None
    options: Optional[Any] = None
    correct_answer: Optional[str] = None
    explanation: Optional[str] = None
    audio_url: Optional[str] = None
    passage_title: Optional[str] = None
    passage_text: Optional[str] = None
    extra_metadata: Optional[Dict[str, Any]] = None
    irt_discrimination: float
    irt_difficulty: float
    irt_guessing: float
    irt_calibrated: bool
    irt_calibrated_at: Optional[datetime] = None
    is_cat_eligible: bool
    usage_count: int
    created_at: Optional[datetime] = None


class CreateCATQuestionRequest(BaseModel):
    title: str = Field(..., min_length=2, max_length=255)
    question_text: str = Field(..., min_length=3)
    question_type: str = Field("multiple_choice")
    skill_area: str = Field(..., description="reading | listening | grammar | vocabulary")
    difficulty_level: Optional[str] = Field("medium")
    options: Optional[Any] = None
    correct_answer: str = Field(..., min_length=1)
    explanation: Optional[str] = None
    passage_title: Optional[str] = None
    passage_text: Optional[str] = None
    transcript: Optional[str] = None
    instructions: Optional[str] = None
    grammar_tip: Optional[str] = None
    audio_url: Optional[str] = None
    irt_discrimination: Optional[float] = Field(None, ge=0.1, le=4.0)
    irt_difficulty: Optional[float] = Field(None, ge=-4.0, le=4.0)
    irt_guessing: Optional[float] = Field(None, ge=0.0, le=0.5)
    irt_calibrated: Optional[bool] = False
    is_cat_eligible: Optional[bool] = True


class UpdateCATQuestionRequest(BaseModel):
    title: Optional[str] = Field(None, min_length=2, max_length=255)
    question_text: Optional[str] = Field(None, min_length=3)
    question_type: Optional[str] = None
    skill_area: Optional[str] = None
    difficulty_level: Optional[str] = None
    options: Optional[Any] = None
    correct_answer: Optional[str] = None
    explanation: Optional[str] = None
    passage_title: Optional[str] = None
    passage_text: Optional[str] = None
    transcript: Optional[str] = None
    instructions: Optional[str] = None
    grammar_tip: Optional[str] = None
    audio_url: Optional[str] = None
    irt_discrimination: Optional[float] = Field(None, ge=0.1, le=4.0)
    irt_difficulty: Optional[float] = Field(None, ge=-4.0, le=4.0)
    irt_guessing: Optional[float] = Field(None, ge=0.0, le=0.5)
    irt_calibrated: Optional[bool] = None
    is_cat_eligible: Optional[bool] = None


class GenerateAudioRequest(BaseModel):
    transcript: Optional[str] = None
    voice: Optional[str] = Field("en-GB-SoniaNeural")


class CatImportConfirmRequest(BaseModel):
    items: List[Dict[str, Any]] = Field(..., min_length=1)


class CatImportConfirmResponse(BaseModel):
    created: int
    skipped: int
    errors: List[str] = Field(default_factory=list)


class UpdateQuestionIRTRequest(BaseModel):
    irt_discrimination: float = Field(..., ge=0.1, le=4.0, description="Discrimination parameter a")
    irt_difficulty: float = Field(..., ge=-4.0, le=4.0, description="Difficulty parameter b")
    irt_guessing: float = Field(..., ge=0.0, le=0.5, description="Guessing parameter c")
    is_cat_eligible: Optional[bool] = True


class DifficultyBin(BaseModel):
    range_label: str
    lower: float
    upper: float
    count: int


class CalibrationStatsResponse(BaseModel):
    total_questions: int
    calibrated_count: int
    cat_eligible_count: int
    calibration_rate: float
    reading: Dict[str, int]
    listening: Dict[str, int]
    grammar: Dict[str, int] = Field(default_factory=lambda: {"total": 0, "calibrated": 0})
    vocabulary: Dict[str, int] = Field(default_factory=lambda: {"total": 0, "calibrated": 0})
    by_skill: Dict[str, Dict[str, int]] = Field(default_factory=dict)
    difficulty_bins: List[DifficultyBin] = Field(default_factory=list)
    avg_difficulty: float
    avg_discrimination: float


class TriggerCalibrateRequest(BaseModel):
    min_responses: Optional[int] = Field(50, ge=10, description="Minimum responses required to calibrate item")


class TriggerCalibrateResponse(BaseModel):
    calibrated_items_count: int
    message: str
    timestamp: datetime


class SessionResponseDetail(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    item_position: int
    question_id: UUID
    question_title: Optional[str] = None
    question_text: Optional[str] = None
    skill_area: Optional[str] = None
    correct_answer: Optional[str] = None
    student_answer: Optional[str] = None
    explanation: Optional[str] = None
    mistake_id: Optional[UUID] = None
    flashcard_id: Optional[UUID] = None
    irt_a_used: float
    irt_b_used: float
    irt_c_used: float
    is_correct: bool
    time_spent_seconds: Optional[int] = None


# ---------------------------------------------------------------------------
# Teacher-Assigned CAT Assessment Schemas
# ---------------------------------------------------------------------------
class CreateAssignmentRequest(BaseModel):
    class_id: UUID
    title: str = Field(..., min_length=2, max_length=200)
    skill_area: str = Field("mixed", description="reading | listening | grammar | vocabulary | mixed")
    max_items: int = Field(20, ge=5, le=40)
    due_at: Optional[datetime] = None
    note: Optional[str] = None


class AssignmentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    class_id: UUID
    class_name: Optional[str] = None
    title: str
    skill_area: str
    max_items: int
    due_at: Optional[datetime] = None
    status: str
    note: Optional[str] = None
    created_at: Optional[datetime] = None
    total_students: Optional[int] = None
    completed_count: Optional[int] = None


class MyAssignmentItem(BaseModel):
    id: UUID
    class_id: UUID
    class_name: str
    title: str
    skill_area: str
    max_items: int
    due_at: Optional[datetime] = None
    status: str
    note: Optional[str] = None
    created_at: Optional[datetime] = None
    my_session_id: Optional[UUID] = None
    my_session_status: str = "not_started"
    my_estimated_band: Optional[float] = None


class AssignmentStudentReportRow(BaseModel):
    student_id: UUID
    name: str
    status: str
    session_id: Optional[UUID] = None
    band: Optional[float] = None
    theta: Optional[float] = None
    se: Optional[float] = None
    prior_band: Optional[float] = None
    delta_theta: Optional[float] = None
    skill_breakdown: Optional[Dict[str, Any]] = None


class AssignmentBandBucket(BaseModel):
    band: str
    count: int


class AssignmentReportResponse(BaseModel):
    assignment_id: UUID
    class_id: UUID
    title: str
    skill_area: str
    status: str
    due_at: Optional[datetime] = None
    total_students: int
    completed_count: int
    completion_rate: float
    band_distribution: List[AssignmentBandBucket]
    students: List[AssignmentStudentReportRow]


class AssignPlacementRequest(BaseModel):
    assigned: bool = True
    note: Optional[str] = Field(None, max_length=300)


class AssignPlacementResponse(BaseModel):
    student_id: UUID
    student_email: str
    student_name: str
    placement_test_assigned: bool
    assigned_at: Optional[str] = None
    assigned_by: Optional[str] = None
    note: Optional[str] = None
