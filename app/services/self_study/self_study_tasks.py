"""Background jobs for self-study progress."""
from app.core.database import SessionLocal
from app.models.test import TestAttempt, TestResponse, QuestionBank, TestQuestion
from app.models.self_study import StudentMistake
from app.repositories.self_study import daily_goal_repo


def collect_test_mistakes(attempt_id, user_id):
    """Persist auto-graded wrong answers after a test submission."""
    db = SessionLocal()
    try:
        # One authenticated test submission is one completed quiz toward today's goal.
        daily_goal_repo.increment_quizzes(db, user_id)
        rows = (
            db.query(TestAttempt, TestResponse, QuestionBank)
            .join(TestResponse, TestResponse.attempt_id == TestAttempt.id)
            .join(QuestionBank, QuestionBank.id == TestResponse.question_id)
            .filter(TestAttempt.id == attempt_id, TestAttempt.student_id == user_id,
                    TestResponse.is_correct.is_(False), TestResponse.auto_graded.is_(True))
            .all()
        )
        for attempt, response, question in rows:
            test_question = db.query(TestQuestion).filter(
                TestQuestion.test_id == attempt.test_id,
                TestQuestion.question_id == question.id,
            ).first()
            group = test_question.group if test_question else None
            part = group.part if group else None
            section = part.test_section if part else None
            skill = section.skill_area.value if section and section.skill_area else "reading"
            passage = part.passage.text_content if part and part.passage else None
            selected = response.response_data.get("selected") if isinstance(response.response_data, dict) else response.response_text
            exists = db.query(StudentMistake.id).filter_by(user_id=user_id, question_id=question.id, attempt_id=attempt.id).first()
            if exists:
                continue
            db.add(StudentMistake(
                user_id=user_id, question_id=question.id, test_id=attempt.test_id, attempt_id=attempt.id,
                skill=skill, question_text=question.question_text, question_options=question.options,
                passage_text=passage, selected_answer=str(selected) if selected is not None else None,
                correct_answer=question.correct_answer or "", explanation=question.explanation,
            ))
        db.commit()
        try:
            from app.services.roadmap.roadmap_service import roadmap_service

            attempt_row = db.query(TestAttempt.band_score).filter(TestAttempt.id == attempt_id).first()
            est_band = float(attempt_row[0]) if attempt_row and attempt_row[0] is not None else None
            roadmap_service.record_learning_event(
                db=db,
                student_id=user_id,
                event_type="exam_graded",
                payload={"attempt_id": str(attempt_id), "estimated_band": est_band},
            )
        except Exception:
            pass
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
