"""Service helper to aggregate all-role daily & resource quotas for /users/me/quotas."""

from datetime import datetime, timedelta, timezone
from typing import Any, Dict
from sqlalchemy.orm import Session

from app.core.rate_limit import (
    ADAPTIVE_QUIZ_DAILY_LIMIT_BY_ROLE,
    FLASHCARD_MAX_DECKS_BY_ROLE,
    RateLimiter,
    ai_grader_user_limiter,
    chatbot_user_limiter,
    flashcard_ai_generate_limiter,
    flashcard_ai_insight_limiter,
    flashcard_ai_quiz_limiter,
    flashcard_review_guest_limiter,
)
from app.models.user import User, UserRole
from app.repositories.adaptive_quiz_repository import AdaptiveQuizSessionRepository
from app.repositories.flashcard import flashcard_deck_repo
from app.services.pronunciation.pronunciation_service import pronunciation_rate_limiter

_adaptive_session_repo = AdaptiveQuizSessionRepository()


def _format_limiter_entry(usage: dict, unlimited: bool = False) -> Dict[str, Any]:
    return {
        "used": usage["used"],
        "limit": usage["limit"],
        "remaining": usage["remaining"],
        "reset_in_seconds": usage.get("reset_in_seconds"),
        "unlimited": unlimited,
    }


async def get_all_user_quotas(db: Session, current_user: User) -> Dict[str, Any]:
    """Return structured daily and resource quota usage for any authenticated user role."""
    role = current_user.role
    role_val = role.value if hasattr(role, "value") else str(role)
    is_freemium = role in (UserRole.GUEST, UserRole.GUEST_STUDENT)

    limiters: Dict[str, RateLimiter] = {
        "chatbot": chatbot_user_limiter,
        "ai_grader": ai_grader_user_limiter,
        "pronunciation": pronunciation_rate_limiter,
        "flashcard_ai_generate": flashcard_ai_generate_limiter,
        "flashcard_ai_quiz": flashcard_ai_quiz_limiter,
        "flashcard_ai_insight": flashcard_ai_insight_limiter,
    }

    data: Dict[str, Any] = {
        "role": role_val,
        "is_freemium": is_freemium,
    }
    for key, limiter in limiters.items():
        usage = await limiter.get_usage(identifier=current_user.id, role=role)
        data[key] = _format_limiter_entry(usage, unlimited=False)

    if is_freemium:
        review_usage = await flashcard_review_guest_limiter.get_usage(
            identifier=current_user.id, role=role
        )
        data["flashcard_reviews"] = _format_limiter_entry(review_usage, unlimited=False)
    else:
        data["flashcard_reviews"] = {
            "used": 0,
            "limit": None,
            "remaining": None,
            "reset_in_seconds": None,
            "unlimited": True,
        }

    max_decks = FLASHCARD_MAX_DECKS_BY_ROLE.get(role, 50)
    used_decks = flashcard_deck_repo.count_by_user(db, current_user.id)
    data["flashcard_decks"] = {
        "used": used_decks,
        "limit": max_decks,
        "remaining": max(0, max_decks - used_decks),
        "reset_in_seconds": None,
        "unlimited": False,
    }

    daily_quiz_limit = ADAPTIVE_QUIZ_DAILY_LIMIT_BY_ROLE.get(role, 10)
    used_quiz_today = _adaptive_session_repo.count_today_sessions(db, current_user.id)
    quiz_reset_seconds = None
    if used_quiz_today > 0:
        now = datetime.now(timezone.utc)
        next_midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        quiz_reset_seconds = max(1, int((next_midnight - now).total_seconds()))

    data["adaptive_quiz"] = {
        "used": used_quiz_today,
        "limit": daily_quiz_limit,
        "remaining": max(0, daily_quiz_limit - used_quiz_today),
        "reset_in_seconds": quiz_reset_seconds,
        "unlimited": False,
    }

    return data
