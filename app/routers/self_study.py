"""Personal self-study endpoints."""
from math import ceil
from random import shuffle
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.route import ResponseWrapperRoute
from app.dependencies import get_current_active_user
from app.models.flashcard import FlashcardDeck, Flashcard
from app.models.self_study import UserCustomDeck, UserCustomCard
from app.repositories.self_study import (
    custom_deck_repo, custom_card_repo, flashcard_star_repo, mistake_repo,
    daily_goal_repo,
)
from app.schemas.self_study import (
    CustomDeckCreate, CustomDeckUpdate, CustomDeckWithCardsResponse,
    CustomDeckResponse, CustomCardItemResponse, StarCardResponse,
    MistakeListResponse, MistakeResponse, RetrySessionResponse, RetryQuestion,
    DailyGoalResponse, PomodoroLogRequest, PomodoroLogResponse,
)

router = APIRouter(prefix="/self-study", tags=["Self Study"], route_class=ResponseWrapperRoute)


@router.get("/decks")
def list_decks(page: int = Query(1, ge=1), size: int = Query(20, ge=1, le=100), db: Session = Depends(get_db), user=Depends(get_current_active_user)):
    decks, total = custom_deck_repo.get_list_for_user(db, user.id, page, size)
    return {"items": [CustomDeckResponse.model_validate(d) for d in decks], "total": total, "page": page, "size": size, "total_pages": ceil(total / size) if total else 0}


@router.post("/decks", status_code=status.HTTP_201_CREATED)
def create_deck(payload: CustomDeckCreate, db: Session = Depends(get_db), user=Depends(get_current_active_user)):
    deck = UserCustomDeck(user_id=user.id, title=payload.title, description=payload.description, cover_image_url=payload.cover_image_url, is_public=payload.is_public, card_count=len(payload.cards))
    deck.cards = [UserCustomCard(**card.model_dump()) for card in payload.cards]
    db.add(deck); db.commit(); db.refresh(deck)
    return CustomDeckWithCardsResponse.model_validate(deck)


@router.get("/decks/{deck_id}")
def get_deck(deck_id: UUID, db: Session = Depends(get_db), user=Depends(get_current_active_user)):
    deck = custom_deck_repo.get_by_id_and_user(db, deck_id, user.id)
    if not deck:
        raise HTTPException(404, "Deck not found")
    return CustomDeckWithCardsResponse.model_validate(deck)


@router.put("/decks/{deck_id}")
def update_deck(deck_id: UUID, payload: CustomDeckUpdate, db: Session = Depends(get_db), user=Depends(get_current_active_user)):
    deck = custom_deck_repo.get_by_id_and_user(db, deck_id, user.id)
    if not deck: raise HTTPException(404, "Deck not found")
    for key, value in payload.model_dump(exclude_unset=True).items(): setattr(deck, key, value)
    db.commit(); db.refresh(deck)
    return CustomDeckResponse.model_validate(deck)


@router.delete("/decks/{deck_id}", status_code=204)
def delete_deck(deck_id: UUID, db: Session = Depends(get_db), user=Depends(get_current_active_user)):
    deck = custom_deck_repo.get_by_id_and_user(db, deck_id, user.id)
    if not deck: raise HTTPException(404, "Deck not found")
    custom_deck_repo.soft_delete(db, deck)


@router.post("/decks/{deck_id}/clone", status_code=201)
def clone_deck(deck_id: UUID, db: Session = Depends(get_db), user=Depends(get_current_active_user)):
    source = db.query(FlashcardDeck).filter(FlashcardDeck.id == deck_id, FlashcardDeck.is_public.is_(True), FlashcardDeck.deleted_at.is_(None)).first()
    if not source: raise HTTPException(404, "Public deck not found")
    cards = db.query(Flashcard).filter(Flashcard.deck_id == source.id, Flashcard.deleted_at.is_(None)).all()
    deck = UserCustomDeck(user_id=user.id, title=source.title, description=source.description, cover_image_url=source.cover_image_url, source_deck_id=source.id, card_count=len(cards))
    deck.cards = [UserCustomCard(word=c.word, definition_vi=c.definition_vi, definition_en=c.definition_en, example_sentence=c.example_sentence, audio_url=c.audio_url) for c in cards]
    db.add(deck); db.commit(); db.refresh(deck)
    return CustomDeckWithCardsResponse.model_validate(deck)


@router.post("/cards/{card_id}/star")
def star_card(card_id: UUID, db: Session = Depends(get_db), user=Depends(get_current_active_user)):
    custom = custom_card_repo.get_by_id(db, card_id)
    if custom:
        if custom.deck.user_id != user.id: raise HTTPException(404, "Card not found")
        card = custom_card_repo.toggle_star(db, custom)
        return StarCardResponse(card_id=card.id, is_starred=card.is_starred, message="Star updated")
    card = db.query(Flashcard).filter(Flashcard.id == card_id, Flashcard.deleted_at.is_(None)).first()
    if not card: raise HTTPException(404, "Card not found")
    starred = flashcard_star_repo.toggle_star(db, user.id, card_id)
    return StarCardResponse(card_id=card_id, is_starred=starred, message="Star updated")


@router.post("/cards/{card_id}/reviewed", status_code=204)
def mark_custom_card_reviewed(card_id: UUID, db: Session = Depends(get_db), user=Depends(get_current_active_user)):
    card = custom_card_repo.get_by_id(db, card_id)
    if not card or card.deck.user_id != user.id:
        raise HTTPException(404, "Card not found")
    daily_goal_repo.increment_flashcards(db, user.id)
    try:
        from app.models.streak import StreakActivityType
        from app.services.streak import streak_service
        streak_service.record_activity(db, user.id, StreakActivityType.FLASHCARD, xp=2)
    except Exception:
        pass


@router.get("/mistakes", response_model=MistakeListResponse)
def list_mistakes(skill: str | None = None, is_resolved: bool | None = None, page: int = Query(1, ge=1), size: int = Query(20, ge=1, le=100), db: Session = Depends(get_db), user=Depends(get_current_active_user)):
    items, total = mistake_repo.get_list(db, user.id, skill, is_resolved, page, size)
    return MistakeListResponse(items=[MistakeResponse.model_validate(x) for x in items], total=total, page=page, size=size, total_pages=ceil(total / size) if total else 0)


@router.post("/mistakes/retry-session", response_model=RetrySessionResponse)
def retry_session(db: Session = Depends(get_db), user=Depends(get_current_active_user)):
    mistakes = mistake_repo.get_unresolved_for_retry(db, user.id)
    questions = []
    for m in mistakes:
        raw_options = m.question_options or []
        pairs = []
        if isinstance(raw_options, dict):
            for key, value in raw_options.items():
                if isinstance(value, dict):
                    pairs.append((str(value.get("key", key)), str(value.get("text", value.get("label", value)))))
                else:
                    pairs.append((str(key), str(value)))
        elif isinstance(raw_options, list):
            for option in raw_options:
                if isinstance(option, dict):
                    key = option.get("key", option.get("id", option.get("value", "")))
                    label = option.get("text", option.get("label", option.get("value", key)))
                    pairs.append((str(key), str(label)))
                elif option is not None:
                    pairs.append((str(option), str(option)))

        shuffle(pairs)
        correct = str(m.correct_answer or "")
        correct_index = next(
            (i for i, (key, label) in enumerate(pairs) if correct == key or correct == label),
            None,
        )
        if correct_index is None:
            pairs.append((correct, correct))
            correct_index = len(pairs) - 1
        options = [label for _, label in pairs]
        questions.append(RetryQuestion(
            mistake_id=m.id, question_text=m.question_text, passage_text=m.passage_text,
            options=options, correct_index=correct_index, explanation=m.explanation,
            grammar_tip=m.grammar_tip,
        ))
    return RetrySessionResponse(session_id=str(uuid4()), total_questions=len(questions), questions=questions)


@router.post("/mistakes/{mistake_id}/resolve")
def resolve_mistake(mistake_id: UUID, db: Session = Depends(get_db), user=Depends(get_current_active_user)):
    mistake = mistake_repo.get_by_id_and_user(db, mistake_id, user.id)
    if not mistake: raise HTTPException(404, "Mistake not found")
    resolved = mistake_repo.mark_resolved(db, mistake)
    try:
        from app.models.streak import StreakActivityType
        from app.services.streak import streak_service
        streak_service.record_activity(
            db, user.id, StreakActivityType.MISTAKE_RETRY, ref_id=str(mistake_id), xp=5
        )
    except Exception:
        pass
    try:
        from app.services.roadmap.roadmap_service import roadmap_service

        roadmap_service.record_learning_event(
            db=db,
            student_id=user.id,
            event_type="mistake_resolved",
            payload={"mistake_id": str(mistake_id), "skill": mistake.skill},
        )
    except Exception:
        pass
    return MistakeResponse.model_validate(resolved)


@router.get("/daily-goal", response_model=DailyGoalResponse)
def daily_goal(db: Session = Depends(get_db), user=Depends(get_current_active_user)):
    goal = daily_goal_repo.get_or_create_today(db, user.id)
    result = DailyGoalResponse.model_validate(goal)
    result.pct_quizzes = min(100, 100 * goal.completed_quizzes / goal.target_quizzes) if goal.target_quizzes else 100
    result.pct_flashcards = min(100, 100 * goal.completed_flashcards / goal.target_flashcards) if goal.target_flashcards else 100
    result.pct_study_minutes = min(100, 100 * goal.completed_study_minutes / goal.target_study_minutes) if goal.target_study_minutes else 100
    try:
        from app.services.streak import streak_service
        result.streak_count = streak_service.get_user_streak(db, user.id).get("current_streak", result.streak_count)
    except Exception:
        pass
    return result


@router.post("/pomodoro/log", response_model=PomodoroLogResponse)
def log_pomodoro(payload: PomodoroLogRequest, db: Session = Depends(get_db), user=Depends(get_current_active_user)):
    goal = daily_goal_repo.add_study_minutes(db, user.id, payload.minutes)
    try:
        from app.models.streak import StreakActivityType
        from app.services.streak import streak_service
        streak_service.record_activity(
            db, user.id, StreakActivityType.POMODORO, count=payload.minutes, xp=payload.minutes
        )
    except Exception:
        pass
    return PomodoroLogResponse(logged_minutes=payload.minutes, total_completed_minutes=goal.completed_study_minutes, is_achieved=goal.is_achieved, message="Study time recorded")
