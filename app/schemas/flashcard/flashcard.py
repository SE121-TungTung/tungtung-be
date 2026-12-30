"""
Schemas: Flashcard
Covers: FlashcardDeck, Flashcard, FlashcardReview, Stats
"""
from typing import Optional, List, Dict, Any, Literal
from uuid import UUID
from datetime import datetime, date
from pydantic import BaseModel, Field, field_validator, model_validator

from app.models.flashcard import TopicTag, DeckLevel, WordType, ReviewState, Rating


# ---------------------------------------------------------------------------
# FlashcardDeck Schemas
# ---------------------------------------------------------------------------

class FlashcardDeckCreate(BaseModel):
    """POST /flashcard-decks"""
    title: str = Field(..., min_length=1, max_length=255, description="Tên deck thẻ")
    description: Optional[str] = Field(None, description="Mô tả deck")
    topic_tag: Optional[TopicTag] = Field(None, description="Chủ đề: ielts, toeic, general...")
    level: Optional[DeckLevel] = Field(None, description="Trình độ: beginner, intermediate, advanced, expert")
    is_public: bool = Field(False, description="Deck công khai hay riêng tư")
    cover_image_url: Optional[str] = Field(None, max_length=500, description="URL ảnh bìa")


class FlashcardDeckUpdate(BaseModel):
    """PUT /flashcard-decks/{id}"""
    title: Optional[str] = Field(None, min_length=1, max_length=255)
    description: Optional[str] = None
    topic_tag: Optional[TopicTag] = None
    level: Optional[DeckLevel] = None
    is_public: Optional[bool] = None
    cover_image_url: Optional[str] = Field(None, max_length=500)


class FlashcardDeckResponse(BaseModel):
    """Deck response trả về client"""
    id: UUID
    title: str
    description: Optional[str] = None
    topic_tag: Optional[str] = None
    level: Optional[str] = None
    is_public: bool
    card_count: int
    cover_image_url: Optional[str] = None
    created_by: Optional[UUID] = None
    created_at: datetime
    updated_at: Optional[datetime] = None
    # Computed field: số thẻ đến hạn hôm nay (được inject từ service)
    due_today_count: int = Field(0, description="Số thẻ cần ôn hôm nay trong deck này")

    model_config = {"from_attributes": True}


# ---------------------------------------------------------------------------
# Flashcard (Card) Schemas
# ---------------------------------------------------------------------------

class FlashcardCreate(BaseModel):
    """POST /flashcard-decks/{id}/cards"""
    word: str = Field(..., min_length=1, max_length=200, description="Từ vựng")
    ipa: Optional[str] = Field(None, max_length=200, description="Phiên âm IPA")
    word_type: Optional[WordType] = Field(None, description="Loại từ")
    definition_en: Optional[str] = Field(None, description="Định nghĩa tiếng Anh")
    definition_vi: Optional[str] = Field(None, description="Định nghĩa tiếng Việt")
    example_sentence: Optional[str] = Field(None, description="Câu ví dụ")
    audio_url: Optional[str] = Field(None, max_length=500, description="URL audio phát âm")
    source_vocabulary_id: Optional[UUID] = Field(None, description="ID từ vựng gốc trong user_vocabulary")


class FlashcardUpdate(BaseModel):
    """PUT /flashcard-decks/{id}/cards/{card_id}"""
    word: Optional[str] = Field(None, min_length=1, max_length=200)
    ipa: Optional[str] = Field(None, max_length=200)
    word_type: Optional[WordType] = None
    definition_en: Optional[str] = None
    definition_vi: Optional[str] = None
    example_sentence: Optional[str] = None
    audio_url: Optional[str] = Field(None, max_length=500)


class FlashcardResponse(BaseModel):
    """Card response trả về client"""
    id: UUID
    deck_id: UUID
    word: str
    ipa: Optional[str] = None
    word_type: Optional[str] = None
    definition_en: Optional[str] = None
    definition_vi: Optional[str] = None
    example_sentence: Optional[str] = None
    audio_url: Optional[str] = None
    source_vocabulary_id: Optional[UUID] = None
    created_at: datetime
    updated_at: Optional[datetime] = None

    model_config = {"from_attributes": True}


class FlashcardWithReviewResponse(FlashcardResponse):
    """Card kèm FSRS state hiện tại của user (dùng cho /due endpoint)"""
    review_state: Optional[str] = Field(None, description="new | learning | review | relearning")
    due_date: Optional[datetime] = None
    stability: Optional[float] = None
    difficulty: Optional[float] = None
    is_starred: bool = False
    grading_source: Optional[str] = None
    short_term_requeue: bool = False
    retention_pct: Optional[int] = None
    status_label_vi: Optional[str] = None
    next_review_label_vi: Optional[str] = None
    is_difficult: bool = False


# ---------------------------------------------------------------------------
# Review (FSRS) Schemas
# ---------------------------------------------------------------------------

class ReviewSubmitRequest(BaseModel):
    """POST /flashcards/reviews"""
    card_id: UUID = Field(..., description="UUID của thẻ cần review")
    rating: int = Field(
        ..., ge=1, le=4,
        description="1=Again, 2=Hard, 3=Good, 4=Easy"
    )

    @field_validator("rating")
    @classmethod
    def validate_rating(cls, v):
        if v not in (1, 2, 3, 4):
            raise ValueError("Rating must be 1 (Again), 2 (Hard), 3 (Good), or 4 (Easy)")
        return v

    def to_rating_enum(self) -> Rating:
        mapping = {1: Rating.AGAIN, 2: Rating.HARD, 3: Rating.GOOD, 4: Rating.EASY}
        return mapping[self.rating]


class ReviewResponse(BaseModel):
    """Response sau khi submit review"""
    card_id: UUID
    state: str = Field(..., description="Trạng thái FSRS mới: new | learning | review | relearning")
    stability: float = Field(..., description="Độ bền vững trí nhớ (ngày)")
    difficulty: float = Field(..., description="Mức độ khó (1-10)")
    retrievability: Optional[float] = Field(None, description="Xác suất nhớ đúng hiện tại")
    repetition_count: int
    lapses: int
    interval_days: int = Field(..., description="Số ngày đến lần ôn tiếp theo")
    due_date: datetime = Field(..., description="Thời điểm ôn lại kế tiếp")
    last_rating: Optional[str] = Field(None, description="Rating vừa submit: again | hard | good | easy")
    grading_source: str = Field("quiz", description="quiz | inferred | manual_legacy")
    short_term_requeue: bool = False
    last_inferred_prob: Optional[float] = None
    retention_pct: Optional[int] = None
    status_label_vi: Optional[str] = None
    next_review_label_vi: Optional[str] = None
    is_difficult: bool = False

    model_config = {"from_attributes": True}


# ---------------------------------------------------------------------------
# Stats Schemas
# ---------------------------------------------------------------------------

class DailyActivity(BaseModel):
    date: date
    count: int = Field(..., description="Số thẻ đã ôn trong ngày")


class FlashcardStatsResponse(BaseModel):
    """GET /flashcards/stats"""
    total_reviews: int = Field(..., description="Tổng số lần review")
    total_mastered: int = Field(..., description="Tổng thẻ đã thuộc (state=review, reps >= 3)")
    streak_days: int = Field(..., description="Số ngày liên tiếp ôn bài")
    due_today: int = Field(..., description="Số thẻ cần ôn hôm nay")
    avg_stability: float = Field(0.0, description="Độ bền vững trí nhớ trung bình (ngày)")
    quiz_graded_count: int = Field(0, description="Số thẻ được chấm từ câu hỏi thực tế")
    inferred_count: int = Field(0, description="Số thẻ được suy luận từ hành vi phiên học")
    requeue_count: int = Field(0, description="Số thẻ cần ôn lại sớm")
    heatmap: List[DailyActivity] = Field(
        default_factory=list,
        description="Hoạt động 30 ngày gần nhất"
    )

    model_config = {"from_attributes": True}


# ---------------------------------------------------------------------------
# Import from vocabulary
# ---------------------------------------------------------------------------

class ImportFromVocabularyRequest(BaseModel):
    """POST /flashcards/import-from-vocabulary"""
    deck_id: UUID = Field(..., description="UUID của deck đích")
    vocabulary_ids: List[UUID] = Field(
        ..., min_length=1, max_length=100,
        description="Danh sách ID từ user_vocabulary cần import (tối đa 100 từ)"
    )


# ---------------------------------------------------------------------------
# AI generate + bulk add
# ---------------------------------------------------------------------------

class AIGenerateRequest(BaseModel):
    """POST /flashcard-decks/{id}/ai/generate"""
    mode: Literal["extract", "enrich"] = Field(
        ..., description="extract: trích từ vựng từ văn bản | enrich: sinh nghĩa/ví dụ cho danh sách từ"
    )
    text: Optional[str] = Field(None, max_length=8000, description="Văn bản nguồn (mode=extract)")
    words: Optional[List[str]] = Field(None, max_length=30, description="Danh sách từ (mode=enrich)")
    max_items: int = Field(15, ge=1, le=30, description="Số từ tối đa khi extract")
    level: Optional[str] = Field(None, max_length=30)
    topic: Optional[str] = Field(None, max_length=50)

    @model_validator(mode="after")
    def _check_input(self):
        if self.mode == "extract":
            if not self.text or len(self.text.strip()) < 20:
                raise ValueError("Văn bản quá ngắn để trích xuất từ vựng (tối thiểu 20 ký tự).")
        else:
            cleaned = [w.strip() for w in (self.words or []) if w and w.strip()]
            if not cleaned:
                raise ValueError("Vui lòng nhập ít nhất một từ.")
            self.words = cleaned
        return self


class AICardSuggestion(BaseModel):
    word: str
    ipa: Optional[str] = None
    word_type: Optional[str] = None
    definition_vi: Optional[str] = None
    definition_en: Optional[str] = None
    example_sentence: Optional[str] = None


class AIGenerateResponse(BaseModel):
    suggestions: List[AICardSuggestion]


class BulkCardCreateRequest(BaseModel):
    """POST /flashcard-decks/{id}/cards/bulk"""
    cards: List[FlashcardCreate] = Field(..., min_length=1, max_length=50)


class BulkCardCreateResponse(BaseModel):
    created: int
    skipped: int


class DeckHideRequest(BaseModel):
    """Kiểm duyệt: lý do ẩn deck đã publish (bắt buộc, sẽ gửi cho chủ deck)."""
    reason: str = Field(..., min_length=5, max_length=500)


# ---------------------------------------------------------------------------
# AI Study Quiz, Card Insight & Study Activity
# ---------------------------------------------------------------------------

class AIStudyQuizRequest(BaseModel):
    """POST /flashcard-decks/{id}/ai/study-quiz"""
    question_count: int = Field(8, ge=3, le=15)
    card_ids: Optional[List[UUID]] = Field(None, max_length=30)
    use_ai: bool = Field(True)


class AIStudyQuizItem(BaseModel):
    id: str
    card_id: UUID
    word: str
    question_type: Literal["contextual_mcq", "cloze_sentence", "definition_match", "synonym_usage"]
    prompt: str
    options: List[str] = Field(..., min_length=4, max_length=4)
    correct_index: int = Field(..., ge=0, le=3)
    explanation_vi: str
    memory_tip: Optional[str] = None


class AIStudyQuizResponse(BaseModel):
    source: Literal["ai", "smart_local"]
    questions: List[AIStudyQuizItem]


class AICardInsightResponse(BaseModel):
    card_id: UUID
    word: str
    memory_tip_vi: str
    synonyms: List[str] = Field(default_factory=list)
    collocations: List[str] = Field(default_factory=list)
    source: Literal["ai", "smart_local"]


class StudyActivityCompleteRequest(BaseModel):
    """POST /flashcards/study-activity"""
    mode: Literal["quiz", "write", "match", "blitz"]
    cards_practiced: int = Field(..., ge=1, le=100)
    score_pct: Optional[int] = Field(None, ge=0, le=100)


# ---------------------------------------------------------------------------
# Phase 3: Exposure-only, Quick Check, Implicit Grading & Mistake->Flashcard
# ---------------------------------------------------------------------------

class ExposureSignalIn(BaseModel):
    card_id: UUID
    dwell_ms: int = Field(0, ge=0, le=300000)
    audio_replays: int = Field(0, ge=0, le=50)
    hint_opened: bool = False
    went_back: bool = False


class QuickCheckPrepareRequest(BaseModel):
    deck_id: UUID
    exposures: List[ExposureSignalIn] = Field(..., min_length=1, max_length=100)


class QuickCheckQuestionOut(BaseModel):
    card_id: UUID
    word: str
    ipa: Optional[str] = None
    audio_url: Optional[str] = None
    question_type: Literal["meaning_mcq", "audio_mcq"]
    prompt: str
    options: List[str] = Field(..., min_length=2, max_length=4)
    correct_index: int = Field(..., ge=0, le=3)


class QuickCheckPrepareResponse(BaseModel):
    deck_id: UUID
    total_exposed: int
    selected_count: int
    questions: List[QuickCheckQuestionOut]


class QuickCheckAnswerIn(BaseModel):
    card_id: UUID
    is_correct: bool
    response_ms: int = Field(0, ge=0, le=120000)
    hint_opened: bool = False


class QuickCheckCompleteRequest(BaseModel):
    deck_id: UUID
    exposures: List[ExposureSignalIn] = Field(..., min_length=1, max_length=100)
    answers: List[QuickCheckAnswerIn] = Field(default_factory=list)


class QuickCheckCardOutcomeOut(BaseModel):
    card_id: UUID
    word: str
    grading_source: Literal["quiz", "inferred"]
    rating: Optional[str] = None
    predicted_prob: Optional[float] = None
    short_term_requeue: bool = False
    state: str
    stability: float
    difficulty: float
    retrievability: Optional[float] = None
    interval_days: int
    due_date: Optional[datetime] = None
    retention_pct: Optional[int] = None
    status_label_vi: str
    next_review_label_vi: str
    is_difficult: bool = False


class QuickCheckCompleteResponse(BaseModel):
    deck_id: UUID
    session_offset: float
    asked_count: int
    inferred_count: int
    requeued_count: int
    avg_stability: float
    next_due_days: Optional[int] = None
    asked_results: List[QuickCheckCardOutcomeOut]
    inferred_results: List[QuickCheckCardOutcomeOut]


class ImplicitReviewRequest(BaseModel):
    card_id: UUID
    is_correct: bool
    response_ms: int = Field(2500, ge=0, le=120000)
    hint_opened: bool = False
    mode: Literal["review", "quiz", "write", "match", "blitz", "mistake_retry"] = "review"


class FromMistakeRequest(BaseModel):
    mistake_id: Optional[UUID] = None
    deck_id: Optional[UUID] = None
    question_id: Optional[UUID] = None
    skill: Optional[str] = Field(None, max_length=50)
    word: Optional[str] = Field(None, max_length=200)
    definition_vi: Optional[str] = None
    definition_en: Optional[str] = None
    example_sentence: Optional[str] = None


class FromMistakeResponse(BaseModel):
    card_id: UUID
    deck_id: UUID
    deck_title: str
    word: str
    already_existed: bool = False
    next_review_label_vi: str
    mistake_id: Optional[UUID] = None


