"""
Schemas: Self-Study Ecosystem (SCRUM-72)
Covers: Custom Deck/Card, Mistakes, Retry Drill, Daily Goal, Pomodoro
"""
from typing import Optional, List
from uuid import UUID
from datetime import datetime, date

from pydantic import BaseModel, Field


# ---------------------------------------------------------------------------
# Custom Card Schemas (Quick Entry)
# ---------------------------------------------------------------------------

class CustomCardItemCreate(BaseModel):
    word: str = Field(..., min_length=1, max_length=200)
    definition_vi: Optional[str] = None
    definition_en: Optional[str] = None
    example_sentence: Optional[str] = None
    audio_url: Optional[str] = Field(None, max_length=500)


class CustomCardItemResponse(BaseModel):
    id: UUID
    deck_id: UUID
    word: str
    definition_vi: Optional[str] = None
    definition_en: Optional[str] = None
    example_sentence: Optional[str] = None
    audio_url: Optional[str] = None
    is_starred: bool = False
    created_at: datetime

    model_config = {"from_attributes": True}


# ---------------------------------------------------------------------------
# Custom Deck Schemas
# ---------------------------------------------------------------------------

class CustomDeckCreate(BaseModel):
    """POST /self-study/decks — tạo deck cá nhân kèm danh sách thẻ."""
    title: str = Field(..., min_length=1, max_length=255)
    description: Optional[str] = None
    cover_image_url: Optional[str] = Field(None, max_length=500)
    is_public: bool = False
    cards: List[CustomCardItemCreate] = Field(default_factory=list)


class CustomDeckUpdate(BaseModel):
    """PUT /self-study/decks/{id}"""
    title: Optional[str] = Field(None, min_length=1, max_length=255)
    description: Optional[str] = None
    cover_image_url: Optional[str] = Field(None, max_length=500)
    is_public: Optional[bool] = None


class CustomDeckResponse(BaseModel):
    id: UUID
    user_id: UUID
    title: str
    description: Optional[str] = None
    cover_image_url: Optional[str] = None
    card_count: int = 0
    is_public: bool = False
    source_deck_id: Optional[UUID] = None
    created_at: datetime
    updated_at: Optional[datetime] = None

    model_config = {"from_attributes": True}


class CustomDeckWithCardsResponse(CustomDeckResponse):
    cards: List[CustomCardItemResponse] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Star / Unstar Schemas
# ---------------------------------------------------------------------------

class StarCardResponse(BaseModel):
    card_id: UUID
    is_starred: bool
    message: str


# ---------------------------------------------------------------------------
# Student Mistake Schemas
# ---------------------------------------------------------------------------

class MistakeResponse(BaseModel):
    id: UUID
    user_id: UUID
    question_id: Optional[UUID] = None
    test_id: Optional[UUID] = None
    attempt_id: Optional[UUID] = None
    skill: str
    question_text: str
    passage_text: Optional[str] = None
    selected_answer: Optional[str] = None
    correct_answer: str
    explanation: Optional[str] = None
    grammar_tip: Optional[str] = None
    is_resolved: bool
    resolved_at: Optional[datetime] = None
    flashcard_id: Optional[UUID] = None
    created_at: datetime

    model_config = {"from_attributes": True}


class MistakeListResponse(BaseModel):
    items: List[MistakeResponse]
    total: int
    page: int
    size: int
    total_pages: int


class MistakeLogRequest(BaseModel):
    """Internal use: BackgroundTask gọi để ghi nhận câu sai."""
    user_id: UUID
    question_id: Optional[UUID] = None
    test_id: Optional[UUID] = None
    attempt_id: Optional[UUID] = None
    skill: str = "reading"
    question_text: str
    passage_text: Optional[str] = None
    selected_answer: Optional[str] = None
    correct_answer: str
    explanation: Optional[str] = None
    grammar_tip: Optional[str] = None


# ---------------------------------------------------------------------------
# Retry Drill Schemas
# ---------------------------------------------------------------------------

class RetryQuestion(BaseModel):
    mistake_id: UUID
    question_text: str
    passage_text: Optional[str] = None
    options: List[str]          # 4 options shuffled
    correct_index: int          # index of correct answer in options
    explanation: Optional[str] = None
    grammar_tip: Optional[str] = None


class RetrySessionResponse(BaseModel):
    session_id: str             # random UUID cho client track
    total_questions: int
    questions: List[RetryQuestion]


class ResolveRequest(BaseModel):
    """POST /self-study/mistakes/{id}/resolve"""
    pass   # no body needed; just the ID in path


# ---------------------------------------------------------------------------
# Daily Goal Schemas
# ---------------------------------------------------------------------------

class DailyGoalResponse(BaseModel):
    id: UUID
    user_id: UUID
    goal_date: date
    target_quizzes: int
    target_flashcards: int
    target_study_minutes: int
    completed_quizzes: int
    completed_flashcards: int
    completed_study_minutes: int
    is_achieved: bool
    streak_count: int
    # Computed percentages
    pct_quizzes: float = 0.0
    pct_flashcards: float = 0.0
    pct_study_minutes: float = 0.0

    model_config = {"from_attributes": True}


# ---------------------------------------------------------------------------
# Pomodoro Log Schemas
# ---------------------------------------------------------------------------

class PomodoroLogRequest(BaseModel):
    minutes: int = Field(..., ge=1, le=120, description="Số phút học vừa hoàn thành (1-120)")


class PomodoroLogResponse(BaseModel):
    logged_minutes: int
    total_completed_minutes: int
    is_achieved: bool
    message: str
