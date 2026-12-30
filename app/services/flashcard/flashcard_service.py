"""
Services: Flashcard
Covers:
  - FlashcardDeckService    (CRUD + author guard)
  - FlashcardReviewService  (FSRS engine integration)
  - FlashcardStatsService   (streak, heatmap, mastered count)
"""
import logging
from typing import Optional, List, Tuple
from uuid import UUID
from datetime import datetime, timezone, date, timedelta

from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError

from app.core.exceptions import APIException
from app.core.rate_limit import FLASHCARD_MAX_DECKS_BY_ROLE
from app.models.user import UserRole
from app.models.flashcard import (
    FlashcardDeck, Flashcard, FlashcardReview,
    ReviewState, Rating
)
from app.models.vocabulary import UserVocabulary
from app.repositories.flashcard import (
    flashcard_deck_repo, flashcard_card_repo, flashcard_review_repo
)
from app.schemas.flashcard.flashcard import (
    FlashcardDeckCreate, FlashcardDeckUpdate,
    FlashcardCreate, FlashcardUpdate,
    ReviewSubmitRequest,
    ImportFromVocabularyRequest,
    AIGenerateRequest,
)
from app.services.flashcard.flashcard_ai_service import flashcard_ai_service
from app.services.flashcard.fsrs_engine import FSRSEngine
from app.services.flashcard.fsrs_inference import (
    CardStateSnapshot,
    ExposureSignal,
    QuickCheckOutcome,
    compute_session_offset,
    format_student_memory_summary,
    grade_implicit_attempt,
    infer_unasked_cards,
    select_quick_check_cards,
)
from app.models.self_study import StudentMistake

_fsrs = FSRSEngine()
logger = logging.getLogger(__name__)

MODERATOR_ROLES = {"teacher", "ta", "center_admin", "system_admin"}


# ---------------------------------------------------------------------------
# FlashcardDeckService
# ---------------------------------------------------------------------------

class FlashcardDeckService:

    # ---- READ ----

    async def get_list(
        self,
        db: Session,
        user_id: UUID,
        topic_tag=None,
        level=None,
        is_public=None,
        page: int = 1,
        limit: int = 20,
    ) -> Tuple[List[FlashcardDeck], int]:
        return flashcard_deck_repo.get_list(
            db, user_id=user_id,
            topic_tag=topic_tag, level=level,
            is_public=is_public, page=page, limit=limit,
        )

    async def get_detail(self, db: Session, deck_id: UUID) -> FlashcardDeck:
        deck = flashcard_deck_repo.get_by_id(db, deck_id)
        if not deck:
            raise APIException(status_code=404, code="DECK_NOT_FOUND", message="Flashcard deck not found.")
        return deck

    # ---- CREATE ----

    async def create_deck(
        self,
        db: Session,
        user_id: UUID,
        payload: FlashcardDeckCreate,
        user_role: Optional[UserRole | str] = None,
    ) -> FlashcardDeck:
        role_key = user_role
        if isinstance(role_key, str):
            try:
                role_key = UserRole(role_key)
            except ValueError:
                role_key = None
        max_decks = FLASHCARD_MAX_DECKS_BY_ROLE.get(role_key, 50)
        existing_count = flashcard_deck_repo.count_by_user(db, user_id)
        if isinstance(existing_count, int) and existing_count >= max_decks:
            raise APIException(
                status_code=403,
                code="FLASHCARD_DECK_LIMIT_REACHED",
                message=f"Bạn đã đạt giới hạn tối đa {max_decks} bộ thẻ cho tài khoản hiện tại.",
            )

        data = payload.model_dump(exclude_none=False)
        # Convert enum to string value for DB
        if data.get("topic_tag") is not None:
            data["topic_tag"] = data["topic_tag"].value
        if data.get("level") is not None:
            data["level"] = data["level"].value
        data["created_by"] = user_id
        data["updated_by"] = user_id
        data["card_count"] = 0
        return flashcard_deck_repo.create(db, data)

    # ---- UPDATE ----

    async def update_deck(
        self, db: Session, deck_id: UUID, user_id: UUID, payload: FlashcardDeckUpdate, user_role: str = "student"
    ) -> FlashcardDeck:
        deck = await self.get_detail(db, deck_id)
        self._check_author(deck, user_id, user_role)

        update_data = payload.model_dump(exclude_unset=True)
        if "topic_tag" in update_data and update_data["topic_tag"] is not None:
            update_data["topic_tag"] = update_data["topic_tag"].value
        if "level" in update_data and update_data["level"] is not None:
            update_data["level"] = update_data["level"].value
        update_data["updated_by"] = user_id
        return flashcard_deck_repo.update(db, deck, update_data)

    # ---- DELETE ----

    async def soft_delete_deck(
        self, db: Session, deck_id: UUID, user_id: UUID, user_role: str = "student"
    ) -> None:
        deck = await self.get_detail(db, deck_id)
        self._check_author(deck, user_id, user_role)
        flashcard_deck_repo.soft_delete(db, deck)

    # ---- MODERATE ----

    async def hide_deck(
        self, db: Session, deck_id: UUID, user_id: UUID, user_role: str = "student", reason: str = ""
    ) -> FlashcardDeck:
        """Kiểm duyệt: teacher/TA/admin ẩn (unpublish) deck public của người khác.

        Deck chưa publish (private) của người khác không thuộc quyền kiểm duyệt.
        """
        deck = await self.get_detail(db, deck_id)
        if user_role not in MODERATOR_ROLES:
            raise APIException(
                status_code=403, code="DECK_FORBIDDEN",
                message="You do not have permission to moderate this deck.",
            )
        if not deck.is_public:
            raise APIException(
                status_code=403, code="DECK_NOT_PUBLISHED",
                message="Only published decks can be moderated.",
            )
        updated = flashcard_deck_repo.update(db, deck, {"is_public": False, "updated_by": user_id})

        # Thông báo cho chủ deck kèm lý do (không để lỗi thông báo làm hỏng thao tác ẩn)
        if deck.created_by and deck.created_by != user_id:
            try:
                from app.services.system.notification_service import notification_service
                await notification_service.broadcast_notification(
                    db=db,
                    user_ids=[deck.created_by],
                    title="Bộ thẻ của bạn đã bị ẩn",
                    content=f"Bộ thẻ \"{deck.title}\" đã bị chuyển về chế độ riêng tư. Lý do: {reason}",
                    priority="high",
                    action_url="/student/flashcards",
                    notification_type="system_alert",
                )
            except Exception:
                logger.exception("Failed to notify deck owner about moderation")
        return updated

    # ---- GUARD ----

    def _check_author(self, deck: FlashcardDeck, user_id: UUID, user_role: str = "student") -> None:
        """Chỉ người tạo deck mới được sửa/xóa (deck public của người khác là read-only)."""
        if deck.created_by != user_id:
            raise APIException(
                status_code=403,
                code="DECK_FORBIDDEN",
                message="You do not have permission to modify this deck.",
            )


# ---------------------------------------------------------------------------
# FlashcardCardService
# ---------------------------------------------------------------------------

class FlashcardCardService:

    async def get_cards(
        self, db: Session, deck_id: UUID, page: int = 1, limit: int = 50
    ) -> Tuple[List[Flashcard], int]:
        # Validate deck exists
        deck = flashcard_deck_repo.get_by_id(db, deck_id)
        if not deck:
            raise APIException(status_code=404, code="DECK_NOT_FOUND", message="Flashcard deck not found.")
        return flashcard_card_repo.get_by_deck(db, deck_id, page=page, limit=limit)

    def _check_card_permission(self, deck: FlashcardDeck, user_id: UUID, user_role: str = "student") -> None:
        # Chỉ chủ sở hữu deck mới được thêm/sửa/xóa thẻ; deck public của người khác là read-only.
        if deck.created_by != user_id:
            raise APIException(
                status_code=403,
                code="CARD_FORBIDDEN",
                message="You do not have permission to modify cards in this deck.",
            )

    async def create_card(
        self, db: Session, deck_id: UUID, user_id: UUID, payload: FlashcardCreate, user_role: str = "student"
    ) -> Flashcard:
        deck = flashcard_deck_repo.get_by_id(db, deck_id)
        if not deck:
            raise APIException(status_code=404, code="DECK_NOT_FOUND", message="Flashcard deck not found.")

        self._check_card_permission(deck, user_id, user_role)

        # Unique check
        if flashcard_card_repo.check_word_exists(db, deck_id, payload.word):
            raise APIException(
                status_code=409,
                code="CARD_DUPLICATE",
                message=f"Word '{payload.word}' already exists in this deck.",
            )

        data = payload.model_dump(exclude_none=False)
        if data.get("word_type") is not None:
            data["word_type"] = data["word_type"].value
        data["deck_id"] = deck_id
        data["created_by"] = user_id
        data["updated_by"] = user_id
        data["word"] = payload.word.strip()

        try:
            card = flashcard_card_repo.create(db, data)
        except IntegrityError:
            db.rollback()
            raise APIException(
                status_code=409,
                code="CARD_DUPLICATE",
                message=f"Word '{payload.word}' already exists in this deck.",
            )

        # Update card_count
        flashcard_deck_repo.increment_card_count(db, deck, delta=1)
        return card

    async def ai_suggest(
        self, db: Session, deck_id: UUID, user_id: UUID, payload: AIGenerateRequest
    ) -> List[dict]:
        """Gợi ý thẻ từ AI (không ghi DB). Chỉ chủ deck mới được dùng."""
        deck = flashcard_deck_repo.get_by_id(db, deck_id)
        if not deck:
            raise APIException(status_code=404, code="DECK_NOT_FOUND", message="Flashcard deck not found.")
        self._check_card_permission(deck, user_id)

        def _val(v):
            return v.value if hasattr(v, "value") else v

        return await flashcard_ai_service.generate(
            mode=payload.mode,
            text=payload.text,
            words=payload.words,
            max_items=payload.max_items,
            level=payload.level or _val(deck.level),
            topic=payload.topic or _val(deck.topic_tag),
        )

    async def bulk_create_cards(
        self, db: Session, deck_id: UUID, user_id: UUID, cards: List[FlashcardCreate]
    ) -> Tuple[int, int]:
        """Thêm nhiều thẻ một lượt (dùng cho AI). Bỏ qua từ trùng. Returns (created, skipped)."""
        deck = flashcard_deck_repo.get_by_id(db, deck_id)
        if not deck:
            raise APIException(status_code=404, code="DECK_NOT_FOUND", message="Flashcard deck not found.")
        self._check_card_permission(deck, user_id)

        to_create = []
        seen = set()
        skipped = 0
        for c in cards:
            word = c.word.strip()
            key = word.lower()
            if not word or key in seen or flashcard_card_repo.check_word_exists(db, deck_id, word):
                skipped += 1
                continue
            seen.add(key)
            data = c.model_dump(exclude_none=False)
            if data.get("word_type") is not None:
                data["word_type"] = data["word_type"].value
            data.update({"deck_id": deck_id, "word": word, "created_by": user_id, "updated_by": user_id})
            to_create.append(data)

        if to_create:
            flashcard_card_repo.bulk_create(db, to_create)
            flashcard_deck_repo.increment_card_count(db, deck, delta=len(to_create))
        return len(to_create), skipped

    async def update_card(
        self,
        db: Session,
        deck_id: UUID,
        card_id: UUID,
        user_id: UUID,
        payload: FlashcardUpdate,
        user_role: str = "student",
    ) -> Flashcard:
        deck = flashcard_deck_repo.get_by_id(db, deck_id)
        if not deck:
            raise APIException(status_code=404, code="DECK_NOT_FOUND", message="Flashcard deck not found.")

        self._check_card_permission(deck, user_id, user_role)

        card = flashcard_card_repo.get_by_id(db, card_id)
        if not card or card.deck_id != deck_id:
            raise APIException(status_code=404, code="CARD_NOT_FOUND", message="Flashcard not found in this deck.")

        update_data = payload.model_dump(exclude_unset=True)
        # Unique word check if word is changing
        if "word" in update_data:
            new_word = update_data["word"].strip()
            if flashcard_card_repo.check_word_exists(db, deck_id, new_word, exclude_id=card_id):
                raise APIException(
                    status_code=409,
                    code="CARD_DUPLICATE",
                    message=f"Word '{new_word}' already exists in this deck.",
                )
            update_data["word"] = new_word
        if "word_type" in update_data and update_data["word_type"] is not None:
            update_data["word_type"] = update_data["word_type"].value
        update_data["updated_by"] = user_id

        return flashcard_card_repo.update(db, card, update_data)

    async def soft_delete_card(
        self,
        db: Session,
        deck_id: UUID,
        card_id: UUID,
        user_id: UUID,
        user_role: str = "student",
    ) -> None:
        deck = flashcard_deck_repo.get_by_id(db, deck_id)
        if not deck:
            raise APIException(status_code=404, code="DECK_NOT_FOUND", message="Flashcard deck not found.")

        self._check_card_permission(deck, user_id, user_role)

        card = flashcard_card_repo.get_by_id(db, card_id)
        if not card or card.deck_id != deck_id:
            raise APIException(status_code=404, code="CARD_NOT_FOUND", message="Flashcard not found in this deck.")

        flashcard_card_repo.soft_delete(db, card)
        flashcard_deck_repo.increment_card_count(db, deck, delta=-1)

    async def import_from_vocabulary(
        self, db: Session, user_id: UUID, payload: ImportFromVocabularyRequest
    ) -> Tuple[int, int]:
        """
        Import từ user_vocabulary vào deck.
        Returns: (success_count, skipped_count)
        """
        deck = flashcard_deck_repo.get_by_id(db, payload.deck_id)
        if not deck:
            raise APIException(status_code=404, code="DECK_NOT_FOUND", message="Flashcard deck not found.")

        vocab_items = (
            db.query(UserVocabulary)
            .filter(
                UserVocabulary.id.in_(payload.vocabulary_ids),
                UserVocabulary.user_id == user_id,
            )
            .all()
        )

        cards_to_create = []
        skipped = 0
        for vocab in vocab_items:
            if flashcard_card_repo.check_word_exists(db, payload.deck_id, vocab.word):
                skipped += 1
                continue
            cards_to_create.append({
                "deck_id": payload.deck_id,
                "word": vocab.word,
                "ipa": vocab.ipa,
                "definition_vi": vocab.meaning_vi,
                "example_sentence": vocab.example,
                "word_type": vocab.word_type,
                "source_vocabulary_id": vocab.id,
                "created_by": user_id,
                "updated_by": user_id,
            })

        if cards_to_create:
            flashcard_card_repo.bulk_create(db, cards_to_create)
            flashcard_deck_repo.increment_card_count(db, deck, delta=len(cards_to_create))

        return len(cards_to_create), skipped


# ---------------------------------------------------------------------------
# FlashcardReviewService
# ---------------------------------------------------------------------------

class FlashcardReviewService:

    async def get_due_cards(
        self, db: Session, user_id: UUID, deck_id: Optional[UUID] = None, limit: int = 20
    ) -> List[dict]:
        """
        Lấy tối đa `limit` thẻ cần ôn hôm nay.
        Bao gồm: thẻ có review record (state=NEW or due_date<=now)
                 + thẻ chưa có review record nào (hoàn toàn mới).
        """
        # Bước 1: Thẻ có review record đến hạn
        review_records = flashcard_review_repo.get_due_cards(
            db, user_id=user_id, deck_id=deck_id, limit=limit
        )
        result = []
        seen_card_ids = set()

        for review in review_records:
            card = flashcard_card_repo.get_by_id(db, review.card_id)
            if card:
                result.append({"card": card, "review": review})
                seen_card_ids.add(review.card_id)

        # Bước 2: Nếu còn chỗ, thêm thẻ chưa từng học
        remaining = limit - len(result)
        if remaining > 0:
            if deck_id:
                new_cards = flashcard_review_repo.get_new_cards_for_deck(
                    db, user_id=user_id, deck_id=deck_id, limit=remaining
                )
                for card in new_cards:
                    if card.id not in seen_card_ids:
                        result.append({"card": card, "review": None})
            else:
                # Nếu không filter theo deck, lấy thẻ mới từ tất cả các deck public/sở hữu
                from app.repositories.flashcard import flashcard_deck_repo as _deck_repo
                decks, _ = _deck_repo.get_list(db, user_id=user_id, page=1, limit=100)
                for deck in decks:
                    if remaining <= 0:
                        break
                    new_cards = flashcard_review_repo.get_new_cards_for_deck(
                        db, user_id=user_id, deck_id=deck.id, limit=remaining
                    )
                    for card in new_cards:
                        if card.id not in seen_card_ids and remaining > 0:
                            result.append({"card": card, "review": None})
                            seen_card_ids.add(card.id)
                            remaining -= 1

        return result

    def _ensure_can_access_deck(
        self,
        deck: Optional[FlashcardDeck],
        user_id: UUID,
        user_role: Optional[str] = None,
    ) -> FlashcardDeck:
        if not deck:
            raise APIException(status_code=404, code="DECK_NOT_FOUND", message="Flashcard deck not found.")
        role_val = user_role.value if hasattr(user_role, "value") else str(user_role or "student")
        if not (deck.is_public or deck.created_by == user_id or role_val in MODERATOR_ROLES):
            raise APIException(
                status_code=403,
                code="DECK_FORBIDDEN",
                message="Bạn không có quyền truy cập bộ thẻ riêng tư này.",
            )
        return deck

    async def submit_review(
        self,
        db: Session,
        user_id: UUID,
        payload: ReviewSubmitRequest,
        user_role: Optional[str] = None,
    ) -> FlashcardReview:
        """Submit rating → FSRSEngine → upsert FlashcardReview."""
        card = flashcard_card_repo.get_by_id(db, payload.card_id)
        if not card:
            raise APIException(status_code=404, code="CARD_NOT_FOUND", message="Flashcard not found.")
        deck = flashcard_deck_repo.get_by_id(db, card.deck_id)
        self._ensure_can_access_deck(deck, user_id, user_role)

        existing = flashcard_review_repo.get_by_user_and_card(db, user_id, payload.card_id)
        now = datetime.now(timezone.utc)

        # Lấy state hiện tại
        if existing:
            current_state = ReviewState(existing.state)
            current_stability = existing.stability
            current_difficulty = existing.difficulty
            current_retrievability = existing.retrievability or 0.0
            current_lapses = existing.lapses
            current_reps = existing.repetition_count
            last_review = existing.last_review_date
        else:
            current_state = ReviewState.NEW
            current_stability = 0.0
            current_difficulty = 0.0
            current_retrievability = 0.0
            current_lapses = 0
            current_reps = 0
            last_review = None

        rating_enum = payload.to_rating_enum()

        # Chạy FSRSEngine
        new_state, new_s, new_d, new_r, new_lapses, new_reps, due_date = _fsrs.calculate_next_review(
            rating=rating_enum,
            state=current_state,
            stability=current_stability,
            difficulty=current_difficulty,
            retrievability=current_retrievability,
            lapses=current_lapses,
            reps=current_reps,
            last_review_date=last_review,
            now=now,
        )

        update_data = {
            "state": new_state,
            "stability": new_s,
            "difficulty": new_d,
            "retrievability": new_r,
            "repetition_count": new_reps,
            "lapses": new_lapses,
            "last_review_date": now,
            "due_date": due_date,
            "last_rating": rating_enum,
            "grading_source": "manual_legacy",
            "short_term_requeue": False,
        }

        return flashcard_review_repo.upsert(db, user_id=user_id, card_id=payload.card_id, update_data=update_data)

    def _snapshot_from_review(self, existing: Optional[FlashcardReview]) -> CardStateSnapshot:
        if not existing:
            return CardStateSnapshot()
        raw_state = existing.state.value if hasattr(existing.state, "value") else str(existing.state)
        state_enum = ReviewState(raw_state) if raw_state in {e.value for e in ReviewState} else ReviewState.NEW
        return CardStateSnapshot(
            state=state_enum,
            stability=float(existing.stability or 0.0),
            difficulty=float(existing.difficulty if existing.difficulty and existing.difficulty > 0 else 5.0),
            last_review_date=existing.last_review_date,
            lapses=int(existing.lapses or 0),
            reps=int(existing.repetition_count or 0),
        )

    def _apply_fsrs_rating(
        self,
        db: Session,
        user_id: UUID,
        card_id: UUID,
        rating_enum: Rating,
        grading_source: str,
        now: datetime,
        existing: Optional[FlashcardReview] = None,
        last_inferred_prob: Optional[float] = None,
        exposure: Optional[ExposureSignal] = None,
    ) -> FlashcardReview:
        if existing is None:
            existing = flashcard_review_repo.get_by_user_and_card(db, user_id, card_id)
        if existing:
            raw_state = existing.state.value if hasattr(existing.state, "value") else str(existing.state)
            current_state = ReviewState(raw_state) if raw_state in {e.value for e in ReviewState} else ReviewState.NEW
            current_s = float(existing.stability or 0.0)
            current_d = float(existing.difficulty or 0.0)
            current_r = float(existing.retrievability or 0.0)
            current_lapses = int(existing.lapses or 0)
            current_reps = int(existing.repetition_count or 0)
            last_review = existing.last_review_date
        else:
            current_state = ReviewState.NEW
            current_s = 0.0
            current_d = 0.0
            current_r = 0.0
            current_lapses = 0
            current_reps = 0
            last_review = None

        new_state, new_s, new_d, new_r, new_lapses, new_reps, due_date = _fsrs.calculate_next_review(
            rating=rating_enum,
            state=current_state,
            stability=current_s,
            difficulty=current_d,
            retrievability=current_r,
            lapses=current_lapses,
            reps=current_reps,
            last_review_date=last_review,
            now=now,
        )

        update_data = {
            "state": new_state,
            "stability": new_s,
            "difficulty": new_d,
            "retrievability": new_r,
            "repetition_count": new_reps,
            "lapses": new_lapses,
            "last_review_date": now,
            "due_date": due_date,
            "last_rating": rating_enum,
            "grading_source": grading_source,
            "short_term_requeue": False,
            "last_inferred_prob": last_inferred_prob,
        }
        if exposure is not None:
            update_data.update({
                "last_exposure_dwell_ms": int(exposure.dwell_ms),
                "last_exposure_replays": int(exposure.audio_replays),
                "last_exposure_hint_opened": bool(exposure.hint_opened),
                "last_exposure_went_back": bool(exposure.went_back),
            })
        return flashcard_review_repo.upsert(db, user_id=user_id, card_id=card_id, update_data=update_data)

    async def submit_implicit_review(
        self,
        db: Session,
        user_id: UUID,
        card_id: UUID,
        is_correct: bool,
        response_ms: int,
        hint_opened: bool = False,
        user_role: Optional[str] = None,
    ) -> FlashcardReview:
        """Implicitly grade an objective question attempt (Quick Check, Quiz, Write, Match, Review)."""
        card = flashcard_card_repo.get_by_id(db, card_id)
        if not card:
            raise APIException(status_code=404, code="CARD_NOT_FOUND", message="Flashcard not found.")
        deck = flashcard_deck_repo.get_by_id(db, card.deck_id)
        self._ensure_can_access_deck(deck, user_id, user_role)
        rating_enum = grade_implicit_attempt(
            is_correct=is_correct,
            response_ms=response_ms,
            hint_opened=hint_opened,
        )
        now = datetime.now(timezone.utc)
        return self._apply_fsrs_rating(
            db=db,
            user_id=user_id,
            card_id=card_id,
            rating_enum=rating_enum,
            grading_source="quiz",
            now=now,
        )

    def _build_quick_check_question(
        self,
        target: Flashcard,
        pool: List[Flashcard],
        idx: int,
    ) -> dict:
        import random

        q_type = "audio_mcq" if (target.audio_url and idx % 2 == 1) else "meaning_mcq"
        if q_type == "audio_mcq":
            correct_text = target.word
            distractors = [
                c.word for c in pool if c.id != target.id and c.word and c.word != correct_text
            ]
            prompt = "Nghe phát âm và chọn đúng từ vựng:"
        else:
            correct_text = (target.definition_vi or target.definition_en or target.word).strip()
            distractors = [
                (c.definition_vi or c.definition_en or c.word).strip()
                for c in pool
                if c.id != target.id
                and (c.definition_vi or c.definition_en or c.word).strip() != correct_text
            ]
            prompt = f"Từ \"{target.word}\" có nghĩa phù hợp nhất là gì?"

        # Deduplicate distractors while keeping order deterministic per card
        seen = {correct_text.lower()}
        unique_distractors: List[str] = []
        for d in distractors:
            if d and d.lower() not in seen:
                seen.add(d.lower())
                unique_distractors.append(d)

        rng = random.Random(str(target.id))
        rng.shuffle(unique_distractors)
        options = [correct_text] + unique_distractors[:3]
        rng.shuffle(options)
        correct_index = options.index(correct_text)

        return {
            "card_id": target.id,
            "word": target.word,
            "ipa": target.ipa,
            "audio_url": target.audio_url,
            "question_type": q_type,
            "prompt": prompt,
            "options": options,
            "correct_index": correct_index,
        }

    async def prepare_quick_check(
        self,
        db: Session,
        user_id: UUID,
        deck_id: UUID,
        exposures: List[ExposureSignal],
        user_role: Optional[str] = None,
    ) -> dict:
        """Persist exposure telemetry ONLY (never advances FSRS) and sample Quick Check items."""
        deck = flashcard_deck_repo.get_by_id(db, deck_id)
        self._ensure_can_access_deck(deck, user_id, user_role)
        deck_cards, _ = flashcard_card_repo.get_by_deck(db, deck_id, page=1, limit=200)
        card_map = {c.id: c for c in deck_cards}
        valid_exposures = [e for e in exposures if e.card_id in card_map]
        if not valid_exposures:
            raise APIException(
                status_code=400,
                code="NO_VALID_EXPOSURES",
                message="Không tìm thấy thẻ hợp lệ trong phiên lật thẻ.",
            )

        card_ids = [e.card_id for e in valid_exposures]
        existing_reviews = flashcard_review_repo.get_reviews_for_cards(db, user_id, card_ids)
        review_map = {r.card_id: r for r in existing_reviews}
        state_map = {cid: self._snapshot_from_review(review_map.get(cid)) for cid in card_ids}

        # Record exposure signals ONLY — DO NOT change stability/difficulty/due_date/reps
        for sig in valid_exposures:
            existing = review_map.get(sig.card_id)
            if existing:
                flashcard_review_repo.upsert(
                    db,
                    user_id=user_id,
                    card_id=sig.card_id,
                    update_data={
                        "last_exposure_dwell_ms": int(sig.dwell_ms),
                        "last_exposure_replays": int(sig.audio_replays),
                        "last_exposure_hint_opened": bool(sig.hint_opened),
                        "last_exposure_went_back": bool(sig.went_back),
                    },
                )
            else:
                flashcard_review_repo.upsert(
                    db,
                    user_id=user_id,
                    card_id=sig.card_id,
                    update_data={
                        "state": ReviewState.NEW,
                        "stability": 0.0,
                        "difficulty": 0.0,
                        "repetition_count": 0,
                        "lapses": 0,
                        "grading_source": "exposure",
                        "last_exposure_dwell_ms": int(sig.dwell_ms),
                        "last_exposure_replays": int(sig.audio_replays),
                        "last_exposure_hint_opened": bool(sig.hint_opened),
                        "last_exposure_went_back": bool(sig.went_back),
                    },
                )

        selected_ids = select_quick_check_cards(valid_exposures, state_map)
        questions = [
            self._build_quick_check_question(card_map[cid], deck_cards, idx)
            for idx, cid in enumerate(selected_ids)
        ]

        return {
            "deck_id": deck_id,
            "total_exposed": len({e.card_id for e in valid_exposures}),
            "selected_count": len(questions),
            "questions": questions,
        }

    def _to_outcome_dict(
        self,
        card: Flashcard,
        review: FlashcardReview,
        grading_source: str,
        rating_str: Optional[str],
        predicted_prob: Optional[float],
        now: datetime,
    ) -> dict:
        summary = format_student_memory_summary(
            state=review.state,
            stability=float(review.stability or 0.0),
            difficulty=float(review.difficulty or 0.0),
            due_date=review.due_date,
            last_review_date=review.last_review_date,
            lapses=int(review.lapses or 0),
            short_term_requeue=bool(review.short_term_requeue),
            now=now,
        )
        raw_state = review.state.value if hasattr(review.state, "value") else str(review.state)
        return {
            "card_id": card.id,
            "word": card.word,
            "grading_source": grading_source,
            "rating": rating_str,
            "predicted_prob": predicted_prob,
            "short_term_requeue": bool(review.short_term_requeue),
            "state": raw_state,
            "stability": round(float(review.stability or 0.0), 2),
            "difficulty": round(float(review.difficulty or 0.0), 2),
            "retrievability": round(float(review.retrievability), 3) if review.retrievability is not None else None,
            "interval_days": summary["interval_days"],
            "due_date": review.due_date,
            "retention_pct": summary["retention_pct"],
            "status_label_vi": summary["status_label_vi"],
            "next_review_label_vi": summary["next_review_label_vi"],
            "is_difficult": summary["is_difficult"],
        }

    async def complete_quick_check(
        self,
        db: Session,
        user_id: UUID,
        deck_id: UUID,
        exposures: List[ExposureSignal],
        answers: List[QuickCheckOutcome],
        user_role: Optional[str] = None,
    ) -> dict:
        """Grade asked Quick Check cards and infer unasked cards via calibrated logistic model."""
        deck = flashcard_deck_repo.get_by_id(db, deck_id)
        self._ensure_can_access_deck(deck, user_id, user_role)
        now = datetime.now(timezone.utc)
        deck_cards, _ = flashcard_card_repo.get_by_deck(db, deck_id, page=1, limit=200)
        card_map = {c.id: c for c in deck_cards}

        exposures_by_id = {e.card_id: e for e in exposures if e.card_id in card_map}
        all_ids = list(set(exposures_by_id.keys()) | {a.card_id for a in answers if a.card_id in card_map})
        existing_reviews = flashcard_review_repo.get_reviews_for_cards(db, user_id, all_ids)
        review_map = {r.card_id: r for r in existing_reviews}
        state_map = {cid: self._snapshot_from_review(review_map.get(cid)) for cid in all_ids}

        valid_answers = [a for a in answers if a.card_id in card_map]
        session_offset = compute_session_offset(exposures_by_id, valid_answers, state_map, now=now)

        asked_results: List[dict] = []
        asked_ids = set()
        for ans in valid_answers:
            asked_ids.add(ans.card_id)
            rating_enum = grade_implicit_attempt(
                is_correct=ans.is_correct,
                response_ms=ans.response_ms,
                hint_opened=ans.hint_opened,
            )
            updated = self._apply_fsrs_rating(
                db=db,
                user_id=user_id,
                card_id=ans.card_id,
                rating_enum=rating_enum,
                grading_source="quiz",
                now=now,
                existing=review_map.get(ans.card_id),
                last_inferred_prob=None,
                exposure=exposures_by_id.get(ans.card_id),
            )
            review_map[ans.card_id] = updated
            asked_results.append(
                self._to_outcome_dict(
                    card_map[ans.card_id], updated, "quiz", rating_enum.value, None, now
                )
            )

        unasked_exposures = [sig for cid, sig in exposures_by_id.items() if cid not in asked_ids]
        decisions = infer_unasked_cards(unasked_exposures, state_map, session_offset, now=now)

        inferred_results: List[dict] = []
        requeued_count = 0
        for dec in decisions:
            sig = exposures_by_id[dec.card_id]
            existing = review_map.get(dec.card_id)
            if dec.should_advance_fsrs and dec.rating is not None:
                updated = self._apply_fsrs_rating(
                    db=db,
                    user_id=user_id,
                    card_id=dec.card_id,
                    rating_enum=dec.rating,
                    grading_source="inferred",
                    now=now,
                    existing=existing,
                    last_inferred_prob=dec.predicted_prob,
                    exposure=sig,
                )
            else:
                # Safety: p < 0.60 MUST NOT advance stability/reps — requeue for next session
                requeued_count += 1
                requeue_data = {
                    "grading_source": "inferred",
                    "short_term_requeue": True,
                    "last_inferred_prob": dec.predicted_prob,
                    "due_date": now,
                    "last_exposure_dwell_ms": int(sig.dwell_ms),
                    "last_exposure_replays": int(sig.audio_replays),
                    "last_exposure_hint_opened": bool(sig.hint_opened),
                    "last_exposure_went_back": bool(sig.went_back),
                }
                if not existing:
                    requeue_data.update({
                        "state": ReviewState.LEARNING,
                        "stability": 0.0,
                        "difficulty": 5.0,
                        "repetition_count": 0,
                        "lapses": 0,
                    })
                updated = flashcard_review_repo.upsert(
                    db, user_id=user_id, card_id=dec.card_id, update_data=requeue_data
                )
            review_map[dec.card_id] = updated
            inferred_results.append(
                self._to_outcome_dict(
                    card_map[dec.card_id],
                    updated,
                    "inferred",
                    dec.rating.value if dec.rating else None,
                    dec.predicted_prob,
                    now,
                )
            )

        all_outcomes = asked_results + inferred_results
        stabilities = [o["stability"] for o in all_outcomes if o["stability"] > 0]
        avg_stability = round(sum(stabilities) / len(stabilities), 2) if stabilities else 0.0
        intervals = [o["interval_days"] for o in all_outcomes if o["interval_days"] > 0]
        next_due_days = min(intervals) if intervals else None

        return {
            "deck_id": deck_id,
            "session_offset": session_offset,
            "asked_count": len(asked_results),
            "inferred_count": len(inferred_results),
            "requeued_count": requeued_count,
            "avg_stability": avg_stability,
            "next_due_days": next_due_days,
            "asked_results": asked_results,
            "inferred_results": inferred_results,
        }

    async def create_flashcard_from_mistake(
        self,
        db: Session,
        user_id: UUID,
        mistake_id: Optional[UUID] = None,
        deck_id: Optional[UUID] = None,
        question_id: Optional[UUID] = None,
        skill: Optional[str] = None,
        word: Optional[str] = None,
        definition_vi: Optional[str] = None,
        definition_en: Optional[str] = None,
        example_sentence: Optional[str] = None,
    ) -> dict:
        """1-click save from Mistake / CAT / IELTS result into personal FSRS deck."""
        now = datetime.now(timezone.utc)
        mistake: Optional[StudentMistake] = None
        if mistake_id is not None:
            mistake = (
                db.query(StudentMistake)
                .filter(
                    StudentMistake.id == mistake_id,
                    StudentMistake.user_id == user_id,
                    StudentMistake.deleted_at.is_(None),
                )
                .first()
            )
            if not mistake:
                raise APIException(status_code=404, code="MISTAKE_NOT_FOUND", message="Không tìm thấy câu sai.")
            if mistake.flashcard_id:
                existing_card = flashcard_card_repo.get_by_id(db, mistake.flashcard_id)
                if existing_card:
                    existing_deck = flashcard_deck_repo.get_by_id(db, existing_card.deck_id)
                    return {
                        "card_id": existing_card.id,
                        "deck_id": existing_card.deck_id,
                        "deck_title": existing_deck.title if existing_deck else "Sổ tay lỗi sai ôn tập",
                        "word": existing_card.word,
                        "already_existed": True,
                        "next_review_label_vi": "Đã có sẵn trong danh sách ôn tập",
                        "mistake_id": mistake.id,
                    }

        # Resolve target deck (auto-create personal mistake deck if omitted)
        target_deck: Optional[FlashcardDeck] = None
        if deck_id is not None:
            target_deck = flashcard_deck_repo.get_by_id(db, deck_id)
            if not target_deck or target_deck.created_by != user_id:
                raise APIException(status_code=403, code="DECK_FORBIDDEN", message="Không thể lưu vào bộ thẻ này.")
        else:
            default_title = "Sổ tay lỗi sai ôn tập"
            target_deck = (
                db.query(FlashcardDeck)
                .filter(
                    FlashcardDeck.created_by == user_id,
                    FlashcardDeck.title == default_title,
                    FlashcardDeck.deleted_at.is_(None),
                )
                .first()
            )
            if not target_deck:
                target_deck = flashcard_deck_repo.create(
                    db,
                    {
                        "title": default_title,
                        "description": "Bộ thẻ tự động lưu từ các câu làm sai ở IELTS Test, CAT và Sổ tay lỗi sai.",
                        "topic_tag": "ielts",
                        "level": "intermediate",
                        "is_public": False,
                        "card_count": 0,
                        "created_by": user_id,
                        "updated_by": user_id,
                    },
                )

        # Build concise card front/back
        raw_front = (word or (mistake.correct_answer if mistake else "") or "").strip()
        if not raw_front and mistake:
            raw_front = mistake.question_text.strip()
        card_word = raw_front[:195].strip()
        if not card_word:
            raise APIException(status_code=400, code="INVALID_CARD_CONTENT", message="Thiếu nội dung để tạo thẻ.")

        card_def_vi = (
            definition_vi
            or (mistake.explanation if mistake and mistake.explanation else None)
            or (f"Đáp án đúng: {mistake.correct_answer}" if mistake else None)
        )
        card_example = (
            example_sentence
            or (mistake.question_text if mistake else None)
        )

        # Idempotent check by word in target deck
        existing_by_word = (
            db.query(Flashcard)
            .filter(
                Flashcard.deck_id == target_deck.id,
                Flashcard.word == card_word,
                Flashcard.deleted_at.is_(None),
            )
            .first()
        )
        if existing_by_word:
            if mistake and mistake.flashcard_id != existing_by_word.id:
                mistake.flashcard_id = existing_by_word.id
                db.commit()
            return {
                "card_id": existing_by_word.id,
                "deck_id": target_deck.id,
                "deck_title": target_deck.title,
                "word": existing_by_word.word,
                "already_existed": True,
                "next_review_label_vi": "Đã có sẵn trong danh sách ôn tập",
                "mistake_id": mistake.id if mistake else None,
            }

        new_card = flashcard_card_repo.create(
            db,
            {
                "deck_id": target_deck.id,
                "word": card_word,
                "definition_vi": card_def_vi,
                "definition_en": definition_en,
                "example_sentence": card_example,
                "created_by": user_id,
                "updated_by": user_id,
            },
        )
        flashcard_deck_repo.increment_card_count(db, target_deck, delta=1)

        # Schedule immediately for review
        flashcard_review_repo.upsert(
            db,
            user_id=user_id,
            card_id=new_card.id,
            update_data={
                "state": ReviewState.LEARNING,
                "stability": 0.0,
                "difficulty": 5.0,
                "repetition_count": 0,
                "lapses": 0,
                "due_date": now,
                "grading_source": "quiz",
                "short_term_requeue": True,
            },
        )

        if mistake is not None:
            mistake.flashcard_id = new_card.id
            db.commit()

        return {
            "card_id": new_card.id,
            "deck_id": target_deck.id,
            "deck_title": target_deck.title,
            "word": new_card.word,
            "already_existed": False,
            "next_review_label_vi": "Sẵn sàng ôn ngay hôm nay trong Sổ tay lỗi sai",
            "mistake_id": mistake.id if mistake else None,
        }


# ---------------------------------------------------------------------------
# FlashcardStatsService
# ---------------------------------------------------------------------------

class FlashcardStatsService:

    async def get_stats(self, db: Session, user_id: UUID) -> dict:
        daily_activity = flashcard_review_repo.get_daily_activity(db, user_id, days=30)
        total_reviews = flashcard_review_repo.get_total_reviews(db, user_id)
        total_mastered = flashcard_review_repo.get_total_mastered(db, user_id)

        now = datetime.now(timezone.utc)
        due_today = len(flashcard_review_repo.get_due_cards(db, user_id=user_id, limit=9999))

        from app.services.streak import streak_service
        streak_days = streak_service.get_user_streak(db, user_id).get("current_streak", 0)
        avg_stability = flashcard_review_repo.get_average_stability(db, user_id)
        source_counts = flashcard_review_repo.get_grading_source_counts(db, user_id)

        return {
            "total_reviews": total_reviews,
            "total_mastered": total_mastered,
            "streak_days": streak_days,
            "due_today": due_today,
            "avg_stability": avg_stability,
            "quiz_graded_count": source_counts["quiz_graded_count"],
            "inferred_count": source_counts["inferred_count"],
            "requeue_count": source_counts["requeue_count"],
            "heatmap": daily_activity,
        }

    def _calculate_streak(self, daily_activity: List[dict]) -> int:
        """Tính số ngày liên tiếp ôn bài (tính từ hôm qua trở về trước)."""
        if not daily_activity:
            return 0

        activity_dates = {row["date"] for row in daily_activity}
        today = date.today()
        streak = 0

        # Bắt đầu kiểm tra từ hôm qua (hôm nay chưa chắc đã ôn)
        check_date = today - timedelta(days=1)
        # Nếu hôm nay đã có hoạt động thì tính cả hôm nay
        if today in activity_dates:
            check_date = today

        while check_date in activity_dates:
            streak += 1
            check_date -= timedelta(days=1)

        return streak


# Singleton instances
flashcard_deck_service = FlashcardDeckService()
flashcard_card_service = FlashcardCardService()
flashcard_review_service = FlashcardReviewService()
flashcard_stats_service = FlashcardStatsService()
