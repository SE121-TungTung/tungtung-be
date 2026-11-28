"""
Repository: Self-Study Ecosystem (SCRUM-72)
Covers: UserCustomDeck/Card CRUD, StudentMistake, StudentDailyGoal
"""
from typing import Optional, List, Tuple
from uuid import UUID
from datetime import date, datetime, timezone

from sqlalchemy.orm import Session
from sqlalchemy import and_, func
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.repositories.base import BaseRepository
from app.models.self_study import UserCustomDeck, UserCustomCard, StudentMistake, StudentDailyGoal
from app.models.flashcard import FlashcardReview


# ---------------------------------------------------------------------------
# UserCustomDeckRepository
# ---------------------------------------------------------------------------

class UserCustomDeckRepository(BaseRepository[UserCustomDeck]):
    def __init__(self):
        super().__init__(UserCustomDeck)

    def get_by_id_and_user(self, db: Session, deck_id: UUID, user_id: UUID) -> Optional[UserCustomDeck]:
        return (
            db.query(UserCustomDeck)
            .filter(
                UserCustomDeck.id == deck_id,
                UserCustomDeck.user_id == user_id,
                UserCustomDeck.deleted_at.is_(None),
            )
            .first()
        )

    def get_list_for_user(
        self,
        db: Session,
        user_id: UUID,
        page: int = 1,
        size: int = 20,
    ) -> Tuple[List[UserCustomDeck], int]:
        query = db.query(UserCustomDeck).filter(
            UserCustomDeck.user_id == user_id,
            UserCustomDeck.deleted_at.is_(None),
        )
        total = query.count()
        items = query.order_by(UserCustomDeck.created_at.desc()).offset((page - 1) * size).limit(size).all()
        return items, total

    def soft_delete(self, db: Session, deck: UserCustomDeck) -> None:
        deck.deleted_at = datetime.now(timezone.utc)
        db.commit()

    def update_card_count(self, db: Session, deck_id: UUID) -> None:
        """Recount cards and update card_count field."""
        count = (
            db.query(func.count(UserCustomCard.id))
            .filter(UserCustomCard.deck_id == deck_id, UserCustomCard.deleted_at.is_(None))
            .scalar()
        ) or 0
        db.query(UserCustomDeck).filter(UserCustomDeck.id == deck_id).update({"card_count": count})
        db.commit()


# ---------------------------------------------------------------------------
# UserCustomCardRepository
# ---------------------------------------------------------------------------

class UserCustomCardRepository(BaseRepository[UserCustomCard]):
    def __init__(self):
        super().__init__(UserCustomCard)

    def get_by_id_and_deck(self, db: Session, card_id: UUID, deck_id: UUID) -> Optional[UserCustomCard]:
        return (
            db.query(UserCustomCard)
            .filter(
                UserCustomCard.id == card_id,
                UserCustomCard.deck_id == deck_id,
                UserCustomCard.deleted_at.is_(None),
            )
            .first()
        )

    def get_by_id(self, db: Session, card_id: UUID) -> Optional[UserCustomCard]:
        return (
            db.query(UserCustomCard)
            .filter(UserCustomCard.id == card_id, UserCustomCard.deleted_at.is_(None))
            .first()
        )

    def get_cards_for_deck(self, db: Session, deck_id: UUID, starred_only: bool = False) -> List[UserCustomCard]:
        query = db.query(UserCustomCard).filter(
            UserCustomCard.deck_id == deck_id,
            UserCustomCard.deleted_at.is_(None),
        )
        if starred_only:
            query = query.filter(UserCustomCard.is_starred == True)
        return query.order_by(UserCustomCard.created_at.asc()).all()

    def toggle_star(self, db: Session, card: UserCustomCard) -> UserCustomCard:
        card.is_starred = not card.is_starred
        db.commit()
        db.refresh(card)
        return card


# ---------------------------------------------------------------------------
# FlashcardReview Star (for system decks)
# ---------------------------------------------------------------------------

class FlashcardReviewStarRepository:
    def toggle_star(self, db: Session, user_id: UUID, card_id: UUID) -> bool:
        """Toggle is_starred on FlashcardReview. Returns new is_starred value."""
        review = (
            db.query(FlashcardReview)
            .filter(
                FlashcardReview.user_id == user_id,
                FlashcardReview.card_id == card_id,
                FlashcardReview.deleted_at.is_(None),
            )
            .first()
        )
        if review is None:
            # Create a minimal review record just for starring
            review = FlashcardReview(
                user_id=user_id,
                card_id=card_id,
                is_starred=True,
            )
            db.add(review)
            db.commit()
            db.refresh(review)
            return True
        review.is_starred = not review.is_starred
        db.commit()
        return review.is_starred

    def get_star_state(self, db: Session, user_id: UUID, card_id: UUID) -> bool:
        review = (
            db.query(FlashcardReview)
            .filter(
                FlashcardReview.user_id == user_id,
                FlashcardReview.card_id == card_id,
                FlashcardReview.deleted_at.is_(None),
            )
            .first()
        )
        return review.is_starred if review else False


# ---------------------------------------------------------------------------
# StudentMistakeRepository
# ---------------------------------------------------------------------------

class StudentMistakeRepository(BaseRepository[StudentMistake]):
    def __init__(self):
        super().__init__(StudentMistake)

    def upsert_mistake(self, db: Session, data: dict) -> Optional[StudentMistake]:
        """
        Idempotent insert: if same (user_id, question_id, attempt_id) exists, skip.
        Returns the existing or newly created record.
        """
        user_id = data.get("user_id")
        question_id = data.get("question_id")
        attempt_id = data.get("attempt_id")

        existing = (
            db.query(StudentMistake)
            .filter(
                StudentMistake.user_id == user_id,
                StudentMistake.question_id == question_id,
                StudentMistake.attempt_id == attempt_id,
                StudentMistake.deleted_at.is_(None),
            )
            .first()
        )
        if existing:
            return existing

        mistake = StudentMistake(**data)
        db.add(mistake)
        db.commit()
        db.refresh(mistake)
        return mistake

    def get_list(
        self,
        db: Session,
        user_id: UUID,
        skill: Optional[str] = None,
        is_resolved: Optional[bool] = None,
        page: int = 1,
        size: int = 20,
    ) -> Tuple[List[StudentMistake], int]:
        query = db.query(StudentMistake).filter(
            StudentMistake.user_id == user_id,
            StudentMistake.deleted_at.is_(None),
        )
        if skill is not None:
            query = query.filter(StudentMistake.skill == skill)
        if is_resolved is not None:
            query = query.filter(StudentMistake.is_resolved == is_resolved)
        total = query.count()
        items = query.order_by(StudentMistake.created_at.desc()).offset((page - 1) * size).limit(size).all()
        return items, total

    def get_unresolved_for_retry(self, db: Session, user_id: UUID, limit: int = 20) -> List[StudentMistake]:
        return (
            db.query(StudentMistake)
            .filter(
                StudentMistake.user_id == user_id,
                StudentMistake.is_resolved == False,
                StudentMistake.deleted_at.is_(None),
            )
            .order_by(StudentMistake.created_at.asc())
            .limit(limit)
            .all()
        )

    def get_by_id_and_user(self, db: Session, mistake_id: UUID, user_id: UUID) -> Optional[StudentMistake]:
        return (
            db.query(StudentMistake)
            .filter(
                StudentMistake.id == mistake_id,
                StudentMistake.user_id == user_id,
                StudentMistake.deleted_at.is_(None),
            )
            .first()
        )

    def mark_resolved(self, db: Session, mistake: StudentMistake) -> StudentMistake:
        mistake.is_resolved = True
        mistake.resolved_at = datetime.now(timezone.utc)
        db.commit()
        db.refresh(mistake)
        return mistake


# ---------------------------------------------------------------------------
# StudentDailyGoalRepository
# ---------------------------------------------------------------------------

class StudentDailyGoalRepository(BaseRepository[StudentDailyGoal]):
    def __init__(self):
        super().__init__(StudentDailyGoal)

    def get_or_create_today(self, db: Session, user_id: UUID) -> StudentDailyGoal:
        today = date.today()
        goal = (
            db.query(StudentDailyGoal)
            .filter(
                StudentDailyGoal.user_id == user_id,
                StudentDailyGoal.goal_date == today,
                StudentDailyGoal.deleted_at.is_(None),
            )
            .first()
        )
        if goal is None:
            # Calculate streak
            streak = self._calculate_streak(db, user_id)
            goal = StudentDailyGoal(
                user_id=user_id,
                goal_date=today,
                streak_count=streak,
            )
            db.add(goal)
            db.commit()
            db.refresh(goal)
        return goal

    def _calculate_streak(self, db: Session, user_id: UUID) -> int:
        from datetime import timedelta
        streak = 0
        check_date = date.today()
        while True:
            check_date -= timedelta(days=1)
            yesterday_goal = (
                db.query(StudentDailyGoal)
                .filter(
                    StudentDailyGoal.user_id == user_id,
                    StudentDailyGoal.goal_date == check_date,
                    StudentDailyGoal.is_achieved == True,
                    StudentDailyGoal.deleted_at.is_(None),
                )
                .first()
            )
            if yesterday_goal:
                streak += 1
            else:
                break
        return streak

    def add_study_minutes(self, db: Session, user_id: UUID, minutes: int) -> StudentDailyGoal:
        goal = self.get_or_create_today(db, user_id)
        goal.completed_study_minutes += minutes
        self._check_achievement(goal)
        db.commit()
        db.refresh(goal)
        return goal

    def increment_quizzes(self, db: Session, user_id: UUID) -> None:
        goal = self.get_or_create_today(db, user_id)
        goal.completed_quizzes += 1
        self._check_achievement(goal)
        db.commit()

    def increment_flashcards(self, db: Session, user_id: UUID, count: int = 1) -> None:
        goal = self.get_or_create_today(db, user_id)
        goal.completed_flashcards += count
        self._check_achievement(goal)
        db.commit()

    def _check_achievement(self, goal: StudentDailyGoal) -> None:
        if (
            goal.completed_quizzes >= goal.target_quizzes
            and goal.completed_flashcards >= goal.target_flashcards
            and goal.completed_study_minutes >= goal.target_study_minutes
        ):
            if not goal.is_achieved:
                goal.is_achieved = True
                goal.streak_count += 1


# Singleton instances
custom_deck_repo = UserCustomDeckRepository()
custom_card_repo = UserCustomCardRepository()
flashcard_star_repo = FlashcardReviewStarRepository()
mistake_repo = StudentMistakeRepository()
daily_goal_repo = StudentDailyGoalRepository()
