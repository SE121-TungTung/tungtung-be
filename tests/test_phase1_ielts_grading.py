"""Phase 1 Verification Tests: Cambridge IELTS scoring, grader fixes, async AI grading,
dual-track score preservation, and AI-vs-Teacher calibration statistics.
"""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from app.models.test import AIGradingStatus, AttemptStatus, QuestionType
from app.schemas.test.test_attempt import (
    GradeAttemptRequest,
    GradeQuestionRequest,
    QuestionSubmitItem,
    SubmitAttemptRequest,
)
from app.services.test.calibration_service import (
    compute_pair_metrics,
    compute_pearson_r,
    compute_qwk,
)
from app.services.test.test_attempt_service import AttemptService
from app.services.test.test_grader_service import (
    compute_writing_band,
    get_grader,
    normalize_rubric_scores,
    raw_score_to_ielts_band,
    round_ielts_band,
)


def test_round_ielts_band_half_up():
    assert round_ielts_band(6.25) == 6.5
    assert round_ielts_band(5.25) == 5.5
    assert round_ielts_band(6.75) == 7.0
    assert round_ielts_band(6.24) == 6.0
    assert round_ielts_band(-2.0) == 0.0
    assert round_ielts_band(12.0) == 9.0


def test_raw_score_to_ielts_band_cambridge_lookup():
    assert raw_score_to_ielts_band(20, 40, "listening") == 5.5
    assert raw_score_to_ielts_band(20, 40, "reading") == 5.5
    assert raw_score_to_ielts_band(30, 40, "reading") == 7.0
    assert raw_score_to_ielts_band(26, 40, "listening") == 6.5
    assert raw_score_to_ielts_band(39, 40, "reading") == 9.0
    assert raw_score_to_ielts_band(0, 40, "reading") == 0.0


def test_compute_writing_band_weighting():
    # Task 1 = 5.0, Task 2 = 7.0 -> (5 + 14) / 3 = 6.333 -> 6.5
    assert compute_writing_band(5.0, 7.0) == 6.5
    # Task 1 = 7.0, Task 2 = 5.5 -> (7 + 11) / 3 = 6.0
    assert compute_writing_band(7.0, 5.5) == 6.0
    assert compute_writing_band(None, 6.5) == 6.5
    assert compute_writing_band(6.0, None) == 6.0
    assert compute_writing_band(None, None) is None


def test_objective_graders_edge_cases():
    comp = get_grader(QuestionType.SHORT_ANSWER)
    # Date, fraction & units with bare "/" must NOT break
    assert comp.check("12/05", "12/05") is True
    assert comp.check("3/4", "3/4") is True
    assert comp.check("km/h", "km/h") is True
    assert comp.check("and/or", "and/or") is True
    # Space-padded slash & pipe alternatives
    assert comp.check("color", "colour / color") is True
    assert comp.check("colour", "colour / color") is True
    assert comp.check("15%", "15 percent | 15%") is True
    # Whitespace collapse & trailing punctuation
    assert comp.check("  New    York. ", "new york") is True
    assert comp.check("apple.", "apple") is True
    assert comp.check("12", "12/05") is False

    mcq = get_grader(QuestionType.MULTIPLE_CHOICE)
    assert mcq.check(["C", "A"], "A, C") is True
    assert mcq.check("C, A", "A, C") is True
    assert mcq.check("A, B", "A, C") is False

    boolean = get_grader(QuestionType.TRUE_FALSE_NOT_GIVEN)
    assert boolean.check("ng", "NOT GIVEN") is True
    assert boolean.check("T.", "true") is True


def test_normalize_rubric_scores_dual_keys():
    w = normalize_rubric_scores(
        {"taskResponse": 6.25, "coherence_cohesion": 7.0, "lexicalResource": 6.5, "grammaticalRange": 6.0},
        "writing",
    )
    assert w is not None
    assert w["task_response"] == 6.5
    assert w["taskResponse"] == 6.5
    assert w["coherenceCohesion"] == 7.0

    sp = normalize_rubric_scores({"Fluency": 7.25, "pronunciation": 6.5}, "speaking")
    assert sp is not None
    assert sp["fluency_coherence"] == 7.5
    assert sp["pronunciation"] == 6.5


def test_calibration_metrics_accuracy():
    pairs = [(6.5, 6.5), (7.0, 6.5), (6.0, 6.5), (5.5, 6.0), (8.0, 7.0)]
    metrics = compute_pair_metrics(pairs)
    assert metrics["sample_count"] == 5
    # |deltas| = [0, 0.5, 0.5, 0.5, 1.0] -> sum = 2.5 -> MAE = 0.5
    assert metrics["mae"] == 0.5
    assert metrics["exact_agreement_rate"] == 20.0
    assert metrics["within_half_band_rate"] == 80.0
    assert metrics["within_one_band_rate"] == 100.0
    assert metrics["pearson_r"] is not None and metrics["pearson_r"] > 0.7
    assert metrics["qwk"] == pytest.approx(0.5882, abs=0.001)

    assert compute_qwk([6.0, 7.0, 8.0], [6.0, 7.0, 8.0]) == 1.0
    assert compute_pearson_r([6.0, 7.0, 8.0], [6.0, 7.0, 8.0]) == 1.0


@pytest.mark.asyncio
async def test_background_writing_failure_never_stamps_zero_graded():
    service = AttemptService()
    test_id = uuid4()
    attempt_id = uuid4()
    student_id = uuid4()
    q_write_id = uuid4()

    attempt = SimpleNamespace(
        id=attempt_id,
        test_id=test_id,
        student_id=student_id,
        status=AttemptStatus.SUBMITTED,
        ai_grading_status=AIGradingStatus.QUEUED,
        ai_grading_error=None,
        ai_grading_progress=None,
        band_score=None,
    )
    qb_write = SimpleNamespace(id=q_write_id, question_type=QuestionType.WRITING_TASK_2, question_text="Essay prompt")
    resp_write = SimpleNamespace(question_id=q_write_id, response_text="A student essay about technology.")
    tq_write = SimpleNamespace(question_id=q_write_id, points=9.0)

    db = MagicMock()

    def query_side_effect(*entities):
        q = MagicMock()
        q.filter.return_value = q
        name = str(entities[0])
        if "TestAttempt" in name:
            q.first.return_value = attempt
        elif "QuestionBank" in name:
            q.all.return_value = [qb_write]
        elif "TestQuestion" in name:
            q.all.return_value = [tq_write]
        elif "TestResponse" in name:
            q.all.return_value = [resp_write]
        return q

    db.query.side_effect = query_side_effect

    with patch("app.core.database.SessionLocal", return_value=db), \
         patch("app.services.test.test_attempt_service.ai_grade_service.ai_grade_writing", new=AsyncMock(side_effect=RuntimeError("Both graders down"))), \
         patch("app.services.test.test_attempt_service.ai_grader_user_limiter.rollback", new=AsyncMock()) as rollback_mock, \
         patch("app.services.test.test_attempt_service.recommendation_service.invalidate_student_recommendation_cache", new=AsyncMock()):
        await service._grade_writing_in_background(attempt_id, [q_write_id], student_id, is_practice_test=True)

    assert attempt.ai_grading_status == AIGradingStatus.FAILED
    assert attempt.status == AttemptStatus.SUBMITTED  # MUST NOT be GRADED with 0.0!
    assert attempt.band_score is None
    assert "Both graders down" in (attempt.ai_grading_error or "")
    rollback_mock.assert_awaited_once_with(student_id)


@pytest.mark.asyncio
async def test_submit_attempt_queues_writing_async_without_blocking():
    service = AttemptService()
    test_id = uuid4()
    attempt_id = uuid4()
    student_id = uuid4()
    q_read_id = uuid4()
    q_write_id = uuid4()

    test_obj = SimpleNamespace(id=test_id, class_id=None, passing_score=60.0)
    attempt = SimpleNamespace(
        id=attempt_id,
        test_id=test_id,
        student_id=student_id,
        test=test_obj,
        started_at=datetime.now(timezone.utc),
        submitted_at=None,
        time_taken_seconds=None,
        status=AttemptStatus.IN_PROGRESS,
        ai_grading_status=AIGradingStatus.NONE,
        ai_grading_error=None,
        ai_grading_progress=None,
        total_score=0.0,
        percentage_score=0.0,
        band_score=None,
        ai_band_score=None,
        teacher_band_score=None,
        skill_bands=None,
        passed=None,
        graded_by=None,
        graded_at=None,
        ai_feedback=None,
        teacher_feedback=None,
    )

    qb_read = SimpleNamespace(id=q_read_id, question_type=QuestionType.TRUE_FALSE_NOT_GIVEN, correct_answer="TRUE", skill_area="reading")
    qb_write = SimpleNamespace(id=q_write_id, question_type=QuestionType.WRITING_TASK_2, correct_answer=None, skill_area="writing")

    tq_read = SimpleNamespace(question_id=q_read_id, points=1.0, question=qb_read, group=SimpleNamespace(part=SimpleNamespace(test_section=SimpleNamespace(skill_area="reading"))))
    tq_write = SimpleNamespace(question_id=q_write_id, points=9.0, question=qb_write, group=SimpleNamespace(part=SimpleNamespace(test_section=SimpleNamespace(skill_area="writing"))))

    added = []
    db = MagicMock()

    def query_side_effect(*entities):
        q = MagicMock()
        if entities == (MagicMock,):
            return q
        q.filter.return_value = q
        q.join.return_value = q
        q.options.return_value = q
        name = str(entities[0])
        if "TestAttempt" in name:
            q.first.return_value = attempt
        elif "QuestionBank" in name:
            q.all.return_value = [(qb_read, 1.0), (qb_write, 9.0)]
        elif "TestResponse" in name:
            q.all.return_value = [obj for obj in added if hasattr(obj, "question_id")]
        elif "TestQuestion" in name:
            q.all.return_value = [tq_read, tq_write]
        elif "role" in name:
            q.scalar.return_value = "student"
        return q

    db.query.side_effect = query_side_effect
    db.add.side_effect = lambda obj: added.append(obj)

    bg = MagicMock()
    payload = SubmitAttemptRequest(
        responses=[
            QuestionSubmitItem(question_id=q_read_id, response_text="TRUE"),
            QuestionSubmitItem(question_id=q_write_id, response_text="Nowadays education is very important for society."),
        ]
    )

    with patch("app.services.test.test_attempt_service.ai_grader_user_limiter.check_and_consume", new=AsyncMock()), \
         patch("app.services.test.test_attempt_service.audit_service.log"), \
         patch("app.services.test.test_attempt_service.recommendation_service.invalidate_student_recommendation_cache", new=AsyncMock()):
        res = await service.submit_attempt(db=db, attempt_id=attempt_id, data=payload, user_id=student_id, background_tasks=bg)

    assert res.status == AttemptStatus.SUBMITTED.value
    assert res.ai_grading_status == AIGradingStatus.QUEUED.value
    assert res.ai_grading_progress == {"total": 1, "completed": 0, "failed": 0, "stage": "queued"}
    bg.add_task.assert_called_once()


@pytest.mark.asyncio
async def test_grade_attempt_preserves_reading_score_and_dual_track_bands():
    service = AttemptService()
    test_id = uuid4()
    attempt_id = uuid4()
    student_id = uuid4()
    teacher_id = uuid4()
    q_read_id = uuid4()
    q_write_id = uuid4()

    test_obj = SimpleNamespace(id=test_id, class_id=uuid4(), passing_score=60.0)
    attempt = SimpleNamespace(
        id=attempt_id,
        test_id=test_id,
        student_id=student_id,
        test=test_obj,
        started_at=datetime.now(timezone.utc),
        submitted_at=datetime.now(timezone.utc),
        time_taken_seconds=120,
        status=AttemptStatus.SUBMITTED,
        ai_grading_status=AIGradingStatus.COMPLETED,
        ai_grading_error=None,
        ai_grading_progress=None,
        total_score=0.0,
        percentage_score=0.0,
        band_score=None,
        ai_band_score=None,
        teacher_band_score=None,
        skill_bands=None,
        passed=None,
        graded_by=None,
        graded_at=None,
        ai_feedback=None,
        teacher_feedback=None,
        attempt_number=1,
        ip_address=None,
        user_agent=None,
        responses=[],
    )

    qb_read = SimpleNamespace(id=q_read_id, question_type=QuestionType.MULTIPLE_CHOICE, skill_area="reading")
    qb_write = SimpleNamespace(id=q_write_id, question_type=QuestionType.WRITING_TASK_2, skill_area="writing")

    resp_read = SimpleNamespace(
        question_id=q_read_id,
        question=qb_read,
        points_earned=10.0,
        ai_band_score=None,
        teacher_band_score=None,
        teacher_points_earned=None,
        teacher_rubric_scores=None,
        teacher_feedback=None,
    )
    resp_write = SimpleNamespace(
        question_id=q_write_id,
        question=qb_write,
        points_earned=0.0,
        ai_band_score=6.5,
        ai_rubric_scores={"task_response": 6.5, "coherence_cohesion": 6.5, "lexical_resource": 6.5, "grammatical_range": 6.5},
        teacher_band_score=None,
        teacher_points_earned=None,
        teacher_rubric_scores=None,
        teacher_feedback=None,
        band_score=None,
        rubric_scores=None,
    )
    attempt.responses = [resp_read, resp_write]

    tq_read = SimpleNamespace(question_id=q_read_id, points=10.0, question=qb_read, group=SimpleNamespace(part=SimpleNamespace(test_section=SimpleNamespace(skill_area="reading"))))
    tq_write = SimpleNamespace(question_id=q_write_id, points=9.0, question=qb_write, group=SimpleNamespace(part=SimpleNamespace(test_section=SimpleNamespace(skill_area="writing"))))

    db = MagicMock()

    def query_side_effect(*entities):
        q = MagicMock()
        q.filter.return_value = q
        q.options.return_value = q
        name = str(entities[0])
        if "TestAttempt" in name:
            q.first.return_value = attempt
        elif "TestQuestion" in name:
            q.all.return_value = [tq_read, tq_write]
        elif "TestResponse" in name:
            q.all.return_value = [resp_read, resp_write]
        return q

    db.query.side_effect = query_side_effect

    # Teacher ONLY submits the Writing question; Reading score (10/10) MUST be preserved!
    payload = GradeAttemptRequest(
        questions=[
            GradeQuestionRequest(
                question_id=q_write_id,
                teacher_points_earned=7.0,
                teacher_band_score=None,  # Auto-computed from rubric average
                teacher_rubric_scores={
                    "task_response": 7.0,
                    "coherence_cohesion": 7.0,
                    "lexical_resource": 7.0,
                    "grammatical_range": 7.0,
                },
                teacher_feedback="Good essay.",
            )
        ],
        overall_feedback="Solid work.",
    )

    with patch("app.services.test.test_attempt_service.audit_service.log"), \
         patch("app.services.test.test_attempt_service.recommendation_service.invalidate_student_recommendation_cache", new=AsyncMock()), \
         patch("app.services.test.test_attempt_service.notification_service.send_notification", new=AsyncMock()), \
         patch.object(service, "_build_full_attempt_response", return_value={"ok": True}):
        await service.grade_attempt(db=db, attempt_id=attempt_id, teacher_id=teacher_id, data=payload)

    # Reading 10 + Writing 7 = 17 / 19 -> ~89.47% (NOT 7 / 9!)
    assert attempt.percentage_score == round((17.0 / 19.0) * 100.0, 2)
    assert resp_write.ai_band_score == 6.5  # AI score preserved
    assert resp_write.teacher_band_score == 7.0
    assert attempt.skill_bands["reading"] == 9.0
    assert attempt.skill_bands["writing_ai"] == 6.5
    assert attempt.skill_bands["writing_teacher"] == 7.0
    assert attempt.ai_band_score == 8.0      # avg(9.0, 6.5) = 7.75 -> 8.0
    assert attempt.teacher_band_score == 8.0 # avg(9.0, 7.0) = 8.0
    assert attempt.band_score == 8.0
    assert attempt.status == AttemptStatus.GRADED
