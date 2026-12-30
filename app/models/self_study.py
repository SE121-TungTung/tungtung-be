"""
Models: Self-Study Ecosystem (SCRUM-72)
Covers: UserCustomDeck, StudentMistake, StudentDailyGoal
"""
from datetime import date as date_type
from sqlalchemy import (
    Column, String, Text, Integer, Boolean, Float, ForeignKey,
    Index, UniqueConstraint, Date, DateTime
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import relationship

from app.models.base import BaseModel


class UserCustomDeck(BaseModel):
    """Bộ thẻ Quizlet cá nhân do học viên tự tạo hoặc clone từ deck hệ thống."""
    __tablename__ = "user_custom_decks"

    user_id = Column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    title = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    cover_image_url = Column(String(500), nullable=True)
    card_count = Column(Integer, default=0, nullable=False)
    is_public = Column(Boolean, default=False, nullable=False)
    # Nguồn gốc nếu clone từ deck hệ thống
    source_deck_id = Column(
        PG_UUID(as_uuid=True),
        ForeignKey("flashcard_decks.id", ondelete="SET NULL"),
        nullable=True
    )

    __table_args__ = (
        Index("idx_custom_deck_user", "user_id"),
    )

    # relationships
    cards = relationship("UserCustomCard", back_populates="deck", cascade="all, delete-orphan")
    user = relationship("User", foreign_keys=[user_id])


class UserCustomCard(BaseModel):
    """Thẻ từ trong bộ thẻ cá nhân."""
    __tablename__ = "user_custom_cards"

    deck_id = Column(
        PG_UUID(as_uuid=True),
        ForeignKey("user_custom_decks.id", ondelete="CASCADE"),
        nullable=False
    )
    word = Column(String(200), nullable=False)
    definition_vi = Column(Text, nullable=True)
    definition_en = Column(Text, nullable=True)
    example_sentence = Column(Text, nullable=True)
    audio_url = Column(String(500), nullable=True)
    is_starred = Column(Boolean, default=False, nullable=False)

    __table_args__ = (
        Index("idx_custom_card_deck", "deck_id"),
    )

    deck = relationship("UserCustomDeck", back_populates="cards")


class StudentMistake(BaseModel):
    """Sổ tay lỗi sai – ghi nhận câu hỏi học viên làm sai trong Test/Quiz."""
    __tablename__ = "student_mistakes"

    user_id = Column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    # Liên kết tới câu hỏi gốc (nullable để linh hoạt)
    question_id = Column(PG_UUID(as_uuid=True), nullable=True)
    test_id = Column(PG_UUID(as_uuid=True), nullable=True)
    attempt_id = Column(PG_UUID(as_uuid=True), nullable=True)

    # Kỹ năng: Listening | Reading | Vocabulary | Grammar | Speaking | Writing
    skill = Column(String(50), nullable=False, default="reading")
    question_text = Column(Text, nullable=False)
    question_options = Column(JSONB, nullable=True)
    passage_text = Column(Text, nullable=True)
    selected_answer = Column(Text, nullable=True)
    correct_answer = Column(Text, nullable=False)
    explanation = Column(Text, nullable=True)
    grammar_tip = Column(Text, nullable=True)

    is_resolved = Column(Boolean, default=False, nullable=False)
    resolved_at = Column(DateTime(timezone=True), nullable=True)
    flashcard_id = Column(PG_UUID(as_uuid=True), ForeignKey("flashcards.id", ondelete="SET NULL"), nullable=True)

    __table_args__ = (
        # Idempotent guard: không tạo trùng cùng 1 lần sai
        UniqueConstraint("user_id", "question_id", "attempt_id", name="uq_mistake_user_question_attempt"),
        Index("idx_mistake_user_resolved", "user_id", "is_resolved"),
        Index("idx_mistake_user_skill", "user_id", "skill"),
        Index("idx_mistake_flashcard_id", "flashcard_id", postgresql_where=Column("flashcard_id").isnot(None)),
    )

    user = relationship("User", foreign_keys=[user_id])


class StudentDailyGoal(BaseModel):
    """Mục tiêu học tập hàng ngày và tiến độ của học viên."""
    __tablename__ = "student_daily_goals"

    user_id = Column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    goal_date = Column(Date, nullable=False)

    # Targets
    target_quizzes = Column(Integer, default=1, nullable=False)
    target_flashcards = Column(Integer, default=20, nullable=False)
    target_study_minutes = Column(Integer, default=30, nullable=False)

    # Progress
    completed_quizzes = Column(Integer, default=0, nullable=False)
    completed_flashcards = Column(Integer, default=0, nullable=False)
    completed_study_minutes = Column(Integer, default=0, nullable=False)

    is_achieved = Column(Boolean, default=False, nullable=False)
    streak_count = Column(Integer, default=0, nullable=False)

    __table_args__ = (
        UniqueConstraint("user_id", "goal_date", name="uq_daily_goal_user_date"),
        Index("idx_daily_goal_user_date", "user_id", "goal_date"),
    )

    user = relationship("User", foreign_keys=[user_id])
