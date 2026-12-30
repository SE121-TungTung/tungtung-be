from pydantic import BaseModel, UUID4
from typing import List, Optional, Any, Dict
from datetime import datetime
from app.models.test import SkillArea, DifficultyLevel

class QuestionResponse(BaseModel):
    id: UUID4
    title: Optional[str] = None
    question_text: Optional[str] = None
    question_type: str
    difficulty_level: Optional[str] = None
    skill_area: Optional[str] = None
    options: Optional[Any] = None
    image_url: Optional[str] = None
    audio_url: Optional[str] = None
    points: float
    tags: Optional[Any] = None
    # rename internal -> visible metadata for safety
    visible_metadata: Optional[Any] = None
    order_number: int 
    status: str

    model_config = {
        "from_attributes": True
    }

class QuestionGroupResponse(BaseModel):
    id: UUID4
    name: str
    order_number: int

    question_type: str
    instructions: Optional[str]

    image_url: Optional[str]
    metadata: Optional[Dict[str, Any]] = None

    questions: List[QuestionResponse]

    model_config = {"from_attributes": True}

class PartResponse(BaseModel):
    id: UUID4
    name: str
    order_number: int
    passage: Optional["PassageResponse"] = None
    min_questions: Optional[int] = None
    max_questions: Optional[int] = None
    image_url: Optional[str] = None
    audio_url: Optional[str] = None
    instructions: Optional[str] = None
    question_types: List[str] = []
    question_count: int = 0
    difficulty_level: Optional[str] = None
    target_band_min: Optional[float] = None
    target_band_max: Optional[float] = None
    question_groups: List[QuestionGroupResponse]

    model_config = {
        "from_attributes": True
    }


class SectionResponse(BaseModel):
    id: UUID4
    name: str
    order_number: int
    skill_area: Optional[str] = None
    time_limit_minutes: Optional[int] = None
    instructions: Optional[str] = None
    parts: List[PartResponse]

    model_config = {
        "from_attributes": True
    }


class TestDetailResponse(BaseModel):
    id: UUID4
    title: str
    description: Optional[str]
    instructions: Optional[str]
    test_type: str
    time_limit_minutes: Optional[int]
    sections: List[SectionResponse]

    total_points: float
    passing_score: float
    max_attempts: int 
    randomize_questions: bool
    show_results_immediately: bool

    start_time: Optional[datetime] = None
    end_time: Optional[datetime] = None

    status: str
    ai_grading_enabled: bool
    class_id: Optional[UUID4] = None
    visibility: Optional[str] = None
    difficulty_level: Optional[str] = None
    difficulty_override: bool = False
    target_band_min: Optional[float] = None
    target_band_max: Optional[float] = None

    model_config = {
        "from_attributes": True
    }

# ---------------------------
# Teacher/Admin schemas (extend base)
# ---------------------------

class TeacherQuestionResponse(QuestionResponse):
    # teacher-only fields
    correct_answer: Optional[Any] = None
    rubric: Optional[Any] = None
    explanation: Optional[str] = None

    # stats
    usage_count: Optional[int] = None
    success_rate: Optional[float] = None

    # internal metadata (full)
    internal_metadata: Optional[Any] = None

    model_config = {
        "from_attributes": True
    }

class TeacherQuestionGroupResponse(QuestionGroupResponse):
    questions: List[TeacherQuestionResponse]

class TeacherPartResponse(PartResponse):
    structure_part_id: Optional[UUID4] = None
    question_groups: List[TeacherQuestionGroupResponse]

    model_config = {
        "from_attributes": True
    }

class TeacherSectionResponse(SectionResponse):
    parts: List[TeacherPartResponse]
    # optional: original structure link
    structure_section_id: Optional[UUID4] = None

    model_config = {
        "from_attributes": True
    }

class TeacherTestDetailResponse(TestDetailResponse):
    sections: Optional[List[TeacherSectionResponse]] = None
    created_by: Optional[UUID4] = None
    updated_by: Optional[UUID4] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    exam_type_id: Optional[UUID4] = None
    structure_id: Optional[UUID4] = None

    course_id: Optional[UUID4] = None
    class_id: Optional[UUID4] = None

    reviewed_by: Optional[UUID4] = None
    reviewed_at: Optional[datetime] = None

    model_config = {
        "from_attributes": True
    }

# ---------------------------
# Schemas for listing tests
# ---------------------------

class TestListBase(BaseModel):
    id: UUID4
    title: str
    description: Optional[str] = None
    skill: SkillArea
    difficulty: DifficultyLevel
    target_band_min: Optional[float] = None
    target_band_max: Optional[float] = None
    test_type: Optional[str] = None
    
    duration_minutes: int 
    
    total_questions: int
    created_at: datetime
    status: str

    model_config = {
        "from_attributes": True
    }   

class TeacherTestListResponse(TestListBase):
    """Schema dành cho API get list của Teacher/Admin"""
    pending_attempts_count: int = 0
    total_attempts_count: int = 0
    class_id: Optional[UUID4] = None
    class_name: Optional[str] = None
    created_by_id: Optional[UUID4] = None
    created_by_name: Optional[str] = None
    updated_at: Optional[datetime] = None
    start_time: Optional[datetime] = None
    end_time: Optional[datetime] = None
    total_points: float = 0.0
    graded_attempts_count: int = 0
    in_progress_attempts_count: int = 0
    unique_students_count: int = 0
    avg_percentage: Optional[float] = None
    pass_rate: Optional[float] = None
    last_attempt_at: Optional[datetime] = None
    skills: List[str] = []
    can_manage: bool = True


class StudentTestListResponse(TestListBase):
    """Schema dành cho API get list của Student"""
    total_points: float = 0.0
    passing_score: float = 0.0
    attempts_count: int = 0
    max_attempts: int = 1
    can_attempt: bool = True

# ---------------------------
#  Schema for Attempt Detail
#---------------------------

class ParaphrasePairSchema(BaseModel):
    in_question: str
    in_passage: str
    note: Optional[str] = None


class DetailedQuestionExplanationResponse(BaseModel):
    question_id: Optional[UUID4] = None
    summary: str
    evidence_quote: Optional[str] = None
    evidence_location: Optional[str] = None
    evidence_translation: Optional[str] = None
    paraphrase_pairs: List[ParaphrasePairSchema] = []
    why_correct: str
    why_wrong: Optional[str] = None
    exam_tip: Optional[str] = None
    cached: bool = False


class QuestionResultResponse(BaseModel):
    question_id: UUID4
    question_text: Optional[str] = None
    question_type: str
    order_number: Optional[int] = None
    skill_area: Optional[str] = None
    section_name: Optional[str] = None
    part_name: Optional[str] = None
    part_order: Optional[int] = None
    group_name: Optional[str] = None
    group_instructions: Optional[str] = None

    options: Optional[Any] = None
    correct_answer: Optional[str] = None
    explanation: Optional[str] = None
    structured_explanation: Optional[DetailedQuestionExplanationResponse] = None
    image_url: Optional[str] = None
    audio_url: Optional[str] = None
    passage_title: Optional[str] = None
    passage_content: Optional[str] = None
    passage_audio_url: Optional[str] = None

    user_answer: Optional[str]
    response_data: Optional[Any] = None
    audio_response_url: Optional[str] = None
    
    # Auto-grading (Reading/Listening)
    is_correct: Optional[bool] = None
    auto_graded: bool
    
    # Final scores
    points_earned: float
    max_points: float
    band_score: Optional[float] = None
    
    # Rubric details
    rubric_scores: Optional[dict] = None
    
    # AI grading (đổi tên cho đúng)
    ai_points_earned: Optional[float] = None
    ai_band_score: Optional[float] = None
    ai_rubric_scores: Optional[dict] = None
    ai_feedback: Optional[str] = None
    
    # Teacher override (đổi tên cho đúng)
    teacher_points_earned: Optional[float] = None
    teacher_band_score: Optional[float] = None
    teacher_rubric_scores: Optional[dict] = None
    teacher_feedback: Optional[str] = None
    
    # Metadata
    time_spent_seconds: Optional[int] = None 
    flagged_for_review: bool = False
    

class TestAttemptDetailResponse(BaseModel):
    id: UUID4
    test_id: UUID4
    test_title: Optional[str] = None
    test_type: Optional[str] = None
    passing_score: Optional[float] = None
    show_results_immediately: Optional[bool] = None
    primary_skill: Optional[str] = None
    skills: List[str] = []

    student_id: Optional[UUID4] = None
    student_name: Optional[str] = None

    attempt_number: int
    started_at: datetime
    submitted_at: Optional[datetime] = None
    time_taken_seconds: Optional[int] = None

    total_score: Optional[float] = None
    percentage_score: Optional[float] = None
    band_score: Optional[float] = None
    ai_band_score: Optional[float] = None
    teacher_band_score: Optional[float] = None
    skill_bands: Optional[Dict[str, Optional[float]]] = None
    passed: Optional[bool] = None

    status: str
    ai_grading_status: str = "none"
    ai_grading_error: Optional[str] = None
    ai_grading_progress: Optional[Dict[str, Any]] = None

    graded_by: Optional[UUID4] = None
    graded_at: Optional[datetime] = None
    
    # Feedback
    ai_feedback: Optional[dict] = None
    teacher_feedback: Optional[str] = None

    # Danh sách kết quả từng câu
    details: List[QuestionResultResponse] 

    class Config:
        from_attributes = True

class PassageResponse(BaseModel):
    id: UUID4
    title: str
    text_content: Optional[str] = None
    audio_url: Optional[str] = None
    image_url: Optional[str] = None
    duration_seconds: Optional[int] = None
    difficulty_level: Optional[str] = None
    target_band_min: Optional[float] = None
    target_band_max: Optional[float] = None
    tags: Optional[Dict[str, Any]] = None
    
    model_config = {"from_attributes": True}
