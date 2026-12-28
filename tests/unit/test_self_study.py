from datetime import date
from unittest.mock import MagicMock
from uuid import uuid4

from app.models.self_study import StudentDailyGoal
from app.repositories.self_study import daily_goal_repo
from app.services.self_study import self_study_tasks
from app.routers import self_study


def test_daily_goal_increments_streak_only_once_when_achieved():
    goal = StudentDailyGoal(
        user_id=uuid4(), goal_date=date.today(),
        target_quizzes=1, completed_quizzes=1,
        target_flashcards=20, completed_flashcards=20,
        target_study_minutes=30, completed_study_minutes=30,
        is_achieved=False, streak_count=2,
    )

    daily_goal_repo._check_achievement(goal)
    daily_goal_repo._check_achievement(goal)

    assert goal.is_achieved is True
    assert goal.streak_count == 3


def test_test_submission_background_counts_quiz_even_when_no_wrong_answers(monkeypatch):
    db = MagicMock()
    monkeypatch.setattr(self_study_tasks, "SessionLocal", lambda: db)
    increment = MagicMock()
    monkeypatch.setattr(self_study_tasks.daily_goal_repo, "increment_quizzes", increment)

    attempt_id, user_id = uuid4(), uuid4()
    self_study_tasks.collect_test_mistakes(attempt_id, user_id)

    increment.assert_called_once_with(db, user_id)
    db.commit.assert_called_once()
    db.close.assert_called_once()


def test_retry_session_maps_option_keys_to_labels(monkeypatch):
    user_id = uuid4()
    mistake = MagicMock(
        id=uuid4(), question_text="Choose one", passage_text=None,
        question_options=[
            {"key": "A", "text": "First choice"},
            {"key": "B", "text": "Correct choice"},
        ], correct_answer="B", explanation="Because B", grammar_tip=None,
    )
    monkeypatch.setattr(self_study.mistake_repo, "get_unresolved_for_retry", lambda *_: [mistake])

    result = self_study.retry_session(MagicMock(), MagicMock(id=user_id))

    question = result.questions[0]
    assert set(question.options) == {"First choice", "Correct choice"}
    assert question.options[question.correct_index] == "Correct choice"
