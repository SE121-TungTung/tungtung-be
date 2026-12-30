"""Pydantic v2 schemas for Unified IELTS Content Bank & Dynamic Practice APIs."""
from __future__ import annotations

from typing import Any, Dict, List, Optional
from uuid import UUID

from pydantic import BaseModel, Field

from app.models.test import DifficultyLevel, SkillArea


class FacetOption(BaseModel):
    value: str
    count: int


class BankFacetsResponse(BaseModel):
    skill: str
    topics: List[FacetOption] = []
    categories: List[FacetOption] = []
    sources: List[FacetOption] = []
    chart_types: List[FacetOption] = []
    essay_types: List[FacetOption] = []
    part_numbers: List[FacetOption] = []
    question_types: List[FacetOption] = []
    difficulties: List[FacetOption] = []


class SpeakingQuestionBankItem(BaseModel):
    id: UUID
    title: str
    question_text: str
    difficulty_level: Optional[str] = None
    tags: Optional[Dict[str, Any]] = None
    usage_count: int = 0


class SpeakingTopicBankItem(BaseModel):
    topic: str
    question_count: int
    sources: List[str] = []
    sample_questions: List[str] = []
    questions: List[SpeakingQuestionBankItem] = []


class SpeakingCueCardBankItem(BaseModel):
    id: UUID
    title: str
    category: str
    cue_card_title: str
    question_text: str
    difficulty_level: Optional[str] = None
    source: Optional[str] = None
    usage_count: int = 0
    part3_count: int = 0
    part3_questions: List[SpeakingQuestionBankItem] = []


class WritingBankItem(BaseModel):
    id: UUID
    title: str
    question_text: str
    question_type: str
    difficulty_level: Optional[str] = None
    image_url: Optional[str] = None
    topic: Optional[str] = None
    chart_type: Optional[str] = None
    essay_type: Optional[str] = None
    source: Optional[str] = None
    has_sample_essay: bool = False
    usage_count: int = 0
    tags: Optional[Dict[str, Any]] = None


class SectionBundleBankItem(BaseModel):
    passage_id: UUID
    title: str
    skill: str
    part_number: int = 1
    source: Optional[str] = None
    source_test_id: Optional[UUID] = None
    source_test_title: Optional[str] = None
    topic: Optional[str] = None
    question_types: List[str] = []
    question_count: int = 0
    difficulty_level: Optional[str] = None
    target_band_min: Optional[float] = None
    target_band_max: Optional[float] = None
    word_count: Optional[int] = None
    duration_seconds: Optional[int] = None
    audio_url: Optional[str] = None
    user_attempted: bool = False
    usage_count: int = 0


class SectionBundleGroupQuestion(BaseModel):
    id: UUID
    title: str
    question_text: str
    question_type: str
    skill_area: str
    difficulty_level: Optional[str] = None
    options: Optional[Any] = None
    correct_answer: Optional[str] = None
    explanation: Optional[str] = None
    image_url: Optional[str] = None
    audio_url: Optional[str] = None
    points: float = 1.0
    tags: Optional[Any] = None
    extra_metadata: Optional[Dict[str, Any]] = None
    order_number: int = 1


class SectionBundleGroupDetail(BaseModel):
    order_number: int
    name: str
    question_type: str
    instructions: Optional[str] = None
    image_url: Optional[str] = None
    questions: List[SectionBundleGroupQuestion] = []


class SectionBundleDetailResponse(SectionBundleBankItem):
    text_content: Optional[str] = None
    image_url: Optional[str] = None
    question_groups: List[SectionBundleGroupDetail] = []


class PracticeGenerateRequest(BaseModel):
    # Path A: Subset extraction from an existing full test (TestDetailPage)
    source_test_id: Optional[UUID] = None
    selected_part_ids: Optional[List[UUID]] = None
    custom_time_limit_minutes: Optional[int] = Field(
        default=None,
        ge=1,
        le=240,
        description="Leave null for unlimited time in subset mode",
    )

    # Path B: Dynamic generation from Unified Content Bank
    skill: Optional[SkillArea] = None
    mode: Optional[str] = Field(
        default=None,
        description=(
            "Speaking: only_part_1 | only_part_2 | only_part_3 | part_1_2 | part_2_3 | full_1_2_3; "
            "Writing: task_1 | task_2 | full_writing; "
            "Reading/Listening: single_part | full_mock"
        ),
    )
    topics: Optional[List[str]] = None
    part2_category: Optional[str] = None
    cue_card_ids: Optional[List[UUID]] = None
    writing_question_ids: Optional[List[UUID]] = None
    passage_ids: Optional[List[UUID]] = None
    part_number: Optional[int] = Field(default=None, ge=1, le=4)
    question_types: Optional[List[str]] = None
    chart_type: Optional[str] = None
    essay_type: Optional[str] = None
    source: Optional[str] = None
    difficulty: Optional[DifficultyLevel] = None
    unseen_only: bool = True
    focus_weak_phonemes: bool = False
    part1_topic_count: int = Field(default=2, ge=1, le=6)
    questions_per_p1_topic: int = Field(default=3, ge=1, le=5)
    part3_count: int = Field(default=4, ge=1, le=6)


class PracticeGenerateResponse(BaseModel):
    test_id: UUID
    attempt_id: UUID
    title: str
    skill: str
    mode: str
    total_questions: int
    time_limit_minutes: Optional[int] = None
    difficulty_level: Optional[str] = None
    target_band_min: Optional[float] = None
    target_band_max: Optional[float] = None
    redirect_url: str
