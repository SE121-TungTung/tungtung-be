import pytest
from unittest.mock import MagicMock, AsyncMock, patch
from uuid import uuid4
from datetime import datetime, timedelta, timezone
from fastapi import HTTPException, UploadFile

from app.services.test.test_attempt_service import attempt_service
from app.models.test import (
    Test, TestAttempt, TestQuestion, TestResponse, QuestionBank,
    AttemptStatus, QuestionType, SkillArea
)
from app.schemas.test.test_attempt import (
    SubmitAttemptRequest, QuestionSubmitItem
)
# Import UploadType để mock
from app.models.file_upload import UploadType

# =======================================================
# 1. TEST START ATTEMPT
# =======================================================
def test_start_attempt_success_new(mock_db_session):
    # --- Arrange ---
    test_id = uuid4()
    student_id = uuid4()
    
    mock_test = MagicMock(spec=Test)
    mock_test.id = test_id
    mock_test.start_time = None
    mock_test.end_time = None
    mock_test.max_attempts = 2
    mock_test.time_limit_minutes = 60
    
    # Mock DB Query Chain
    mock_db_session.query.return_value.filter.return_value.first.side_effect = [
        mock_test,  # Call 1: Get Test
        None        # Call 3: Check existing attempt -> None
    ]
    mock_db_session.query.return_value.filter.return_value.count.return_value = 0
    
    # ✅ FIX 1: Mock db.refresh để điền đủ dữ liệu bắt buộc cho Schema StartAttemptResponse
    def side_effect_refresh(obj):
        obj.id = uuid4()
        obj.test_id = test_id          # Bắt buộc
        obj.attempt_number = 1         # Bắt buộc
        obj.started_at = datetime.now(timezone.utc) # Bắt buộc
    
    mock_db_session.refresh.side_effect = side_effect_refresh

    # --- Act ---
    result = attempt_service.start_attempt(mock_db_session, test_id, student_id)

    # --- Assert ---
    assert mock_db_session.add.call_count == 1
    assert mock_db_session.commit.called
    assert result.attempt_number == 1

def test_start_attempt_resume_existing(mock_db_session):
    # --- Arrange ---
    test_id = uuid4()
    student_id = uuid4()
    
    mock_test = MagicMock(spec=Test)
    mock_test.id = test_id 
    mock_test.time_limit_minutes = 60
    mock_test.start_time = None 
    mock_test.end_time = None   
    
    # ✅ FIX 2: Gán giá trị cụ thể cho max_attempts để tránh lỗi so sánh (int vs MagicMock)
    mock_test.max_attempts = 10 
    
    # Existing attempt phải có đủ field
    existing_attempt = MagicMock(spec=TestAttempt)
    existing_attempt.id = uuid4()
    existing_attempt.test_id = test_id # Bắt buộc
    existing_attempt.started_at = datetime.now(timezone.utc)
    existing_attempt.attempt_number = 1
    
    mock_db_session.query.return_value.filter.return_value.first.side_effect = [
        mock_test, 
        existing_attempt 
    ]
    mock_db_session.query.return_value.filter.return_value.count.return_value = 1

    # --- Act ---
    result = attempt_service.start_attempt(mock_db_session, test_id, student_id)

    # --- Assert ---
    assert mock_db_session.add.call_count == 0 
    assert result.attempt_id == existing_attempt.id

def test_start_attempt_fail_max_attempts(mock_db_session):
    # --- Arrange ---
    mock_test = MagicMock(spec=Test)
    mock_test.max_attempts = 1 # Max 1 lần
    mock_test.start_time = None
    mock_test.end_time = None
    
    mock_db_session.query.return_value.filter.return_value.first.side_effect = [
        mock_test,
        None,
    ]
    mock_db_session.query.return_value.filter.return_value.count.return_value = 1 # Đã làm 1 lần

    # --- Act & Assert ---
    with pytest.raises(HTTPException, match="Max attempts reached"):
        attempt_service.start_attempt(mock_db_session, uuid4(), uuid4())


def test_start_attempt_resumes_in_progress_even_when_max_attempts_reached(mock_db_session):
    test_id = uuid4()
    student_id = uuid4()

    mock_test = MagicMock(spec=Test)
    mock_test.id = test_id
    mock_test.max_attempts = 1
    mock_test.start_time = None
    mock_test.end_time = None

    existing_attempt = MagicMock(spec=TestAttempt)
    existing_attempt.id = uuid4()
    existing_attempt.test_id = test_id
    existing_attempt.started_at = datetime.now(timezone.utc)
    existing_attempt.attempt_number = 1

    mock_db_session.query.return_value.filter.return_value.first.side_effect = [
        mock_test,
        existing_attempt,
    ]
    mock_db_session.query.return_value.filter.return_value.count.return_value = 1

    result = attempt_service.start_attempt(mock_db_session, test_id, student_id)
    assert result.attempt_id == existing_attempt.id
    assert mock_db_session.add.call_count == 0


def test_cancel_attempt_success_and_validation(mock_db_session):
    attempt_id = uuid4()
    user_id = uuid4()

    mock_attempt = MagicMock(spec=TestAttempt)
    mock_attempt.id = attempt_id
    mock_attempt.student_id = user_id
    mock_attempt.status = AttemptStatus.IN_PROGRESS

    mock_db_session.query.return_value.filter.return_value.first.return_value = mock_attempt

    res = attempt_service.cancel_attempt(mock_db_session, attempt_id, user_id)
    assert res["status"] == AttemptStatus.CANCELLED.value
    assert mock_attempt.status == AttemptStatus.CANCELLED
    assert mock_db_session.commit.called

    # Non-in-progress cannot be cancelled
    mock_attempt.status = AttemptStatus.GRADED
    with pytest.raises(HTTPException) as exc:
        attempt_service.cancel_attempt(mock_db_session, attempt_id, user_id)
    assert exc.value.status_code == 400

# =======================================================
# 2. TEST SUBMIT ATTEMPT (AUTO GRADE)
# =======================================================
@pytest.mark.asyncio
async def test_submit_attempt_auto_grade(mock_db_session):
    # --- Arrange ---
    attempt_id = uuid4()
    user_id = uuid4()
    test_id = uuid4()
    
    mock_attempt = MagicMock(spec=TestAttempt)
    mock_attempt.id = attempt_id
    mock_attempt.student_id = user_id
    mock_attempt.test_id = test_id
    mock_attempt.status = AttemptStatus.IN_PROGRESS
    mock_attempt.started_at = datetime.now(timezone.utc) - timedelta(minutes=30)
    mock_attempt.test = MagicMock(passing_score=5.0, class_id=uuid4(), ai_grading_enabled=False)
    mock_attempt.ai_grading_status = None
    mock_attempt.ai_grading_error = None
    mock_attempt.ai_grading_progress = None
    mock_attempt.skill_bands = None
    mock_attempt.ai_band_score = None
    mock_attempt.teacher_band_score = None
    
    q_id = uuid4()
    mock_qb = MagicMock(spec=QuestionBank)
    mock_qb.id = q_id
    mock_qb.question_type = QuestionType.MULTIPLE_CHOICE
    mock_qb.correct_answer = "A"
    
    mock_db_session.query.return_value.join.return_value.filter.return_value.all.return_value = [
        (mock_qb, 10.0) 
    ]
    mock_db_session.query.return_value.filter.return_value.first.return_value = mock_attempt
    mock_db_session.query.return_value.filter.return_value.all.return_value = []

    # ✅ FIX 3: Sử dụng 'responses' (tên alias trong schema) thay vì 'answers' khi khởi tạo
    req = SubmitAttemptRequest(
        responses=[
            QuestionSubmitItem(
                question_id=q_id,
                response_data={"selected": "A"}
            )
        ]
    )

    # --- Act ---
    with patch.object(attempt_service, "_recompute_attempt_scores"):
        result = await attempt_service.submit_attempt(mock_db_session, attempt_id, req, user_id)

    # --- Assert ---
    assert result.status == AttemptStatus.GRADED.value
    assert result.total_score >= 0.0

# =======================================================
# 3. TEST SUBMIT ATTEMPT (WRITING / AI)
# =======================================================
@pytest.mark.asyncio
async def test_submit_attempt_writing_ai(mock_db_session):
    # --- Arrange ---
    attempt_id = uuid4()
    user_id = uuid4()
    q_id = uuid4()
    
    mock_attempt = MagicMock(spec=TestAttempt)
    mock_attempt.id = attempt_id
    mock_attempt.student_id = user_id
    mock_attempt.status = AttemptStatus.IN_PROGRESS
    mock_attempt.started_at = datetime.now(timezone.utc)
    mock_attempt.test = MagicMock(class_id=uuid4(), passing_score=5.0, ai_grading_enabled=True)
    mock_attempt.ai_grading_status = None
    mock_attempt.ai_grading_error = None
    mock_attempt.ai_grading_progress = None
    mock_attempt.skill_bands = None
    mock_attempt.ai_band_score = None
    mock_attempt.teacher_band_score = None
    
    mock_qb = MagicMock(spec=QuestionBank)
    mock_qb.id = q_id
    mock_qb.question_type = QuestionType.WRITING_TASK_2
    
    mock_db_session.query.return_value.join.return_value.filter.return_value.all.return_value = [
        (mock_qb, 10.0)
    ]
    mock_db_session.query.return_value.filter.return_value.first.return_value = mock_attempt
    mock_db_session.query.return_value.filter.return_value.all.return_value = []

    # ✅ FIX 3: Sử dụng 'responses'
    req = SubmitAttemptRequest(
        responses=[
            QuestionSubmitItem(question_id=q_id, response_text="My Essay")
        ]
    )

    with (
        patch("app.services.test.test_attempt_service.ai_grade_service") as mock_ai,
        patch.object(attempt_service, "_recompute_attempt_scores"),
    ):
        mock_ai.ai_grade_writing = AsyncMock(return_value={
            "raw": {
                "overallScore": 6.5,
                "detailedFeedback": "Good job"
            }
        })
        
        # --- Act ---
        result = await attempt_service.submit_attempt(mock_db_session, attempt_id, req, user_id)

        # --- Assert ---
        # Writing AI grading now queues asynchronously (status=submitted, ai_grading_status=queued)
        assert result.status in (AttemptStatus.SUBMITTED.value, AttemptStatus.GRADED.value)
        assert result.attempt_id == attempt_id

# Speaking submission tests have been moved to speaking service tests

# =======================================================
# 5. TEST GET ATTEMPT DETAIL
# =======================================================
def test_get_attempt_detail(mock_db_session):
    # --- Arrange ---
    attempt_id = uuid4()
    user_id = uuid4()
    
    # ✅ FIX 6: Gán các giá trị cụ thể cho Mock để Pydantic validate
    mock_attempt = MagicMock(spec=TestAttempt)
    mock_attempt.id = attempt_id
    mock_attempt.student_id = user_id
    mock_attempt.test = MagicMock(
        title="Test Title",
        test_type=None,
        passing_score=60.0,
        show_results_immediately=True,
    )
    mock_attempt.test_id = uuid4()
    mock_attempt.status = AttemptStatus.GRADED
    
    # Các field bắt buộc khác trong TestAttemptDetailResponse
    mock_attempt.started_at = datetime.now(timezone.utc)
    mock_attempt.submitted_at = datetime.now(timezone.utc)
    mock_attempt.time_taken_seconds = 120
    mock_attempt.total_score = 5.0
    mock_attempt.percentage_score = 50.0
    mock_attempt.band_score = None
    mock_attempt.passed = True
    mock_attempt.ai_feedback = None
    mock_attempt.teacher_feedback = None
    mock_attempt.graded_by = None
    mock_attempt.graded_at = datetime.now(timezone.utc)
    mock_attempt.ip_address = None
    mock_attempt.user_agent = None

    # Mock responses query
    mock_resp = MagicMock(spec=TestResponse)
    mock_resp.question_id = uuid4()
    # FIX: Gán giá trị cụ thể cho QuestionResultDetail
    mock_resp.points_earned = 5.0
    mock_resp.audio_response_url = None
    mock_resp.response_text = "Ans"
    mock_resp.response_data = None
    mock_resp.is_correct = True
    mock_resp.auto_graded = True
    mock_resp.ai_points_earned = None
    mock_resp.ai_band_score = None
    mock_resp.ai_rubric_scores = None
    mock_resp.ai_feedback = None
    mock_resp.teacher_points_earned = None
    mock_resp.teacher_band_score = None
    mock_resp.teacher_rubric_scores = None
    mock_resp.teacher_feedback = None
    mock_resp.time_spent_seconds = 10
    mock_resp.flagged_for_review = False
    
    mock_qb = MagicMock(spec=QuestionBank)
    mock_qb.question_text = "ABC"
    mock_qb.question_type = QuestionType.MULTIPLE_CHOICE
    mock_qb.skill_area = SkillArea.READING
    mock_qb.options = [{"key": "A", "text": "Choice A"}]
    mock_qb.correct_answer = "A"
    mock_qb.explanation = "Matched paragraph B."
    mock_qb.image_url = None
    mock_qb.audio_url = None
    
    mock_resp.question = mock_qb
    mock_attempt.ai_grading_status = None
    mock_attempt.ai_grading_error = None
    mock_attempt.responses = [mock_resp]
    
    from app.models.user import User
    
    def mock_query(model):
        mock_q = MagicMock()
        if model == TestAttempt:
            mock_q.options.return_value.filter.return_value.first.return_value = mock_attempt
        elif model == User:
            mock_user = MagicMock()
            mock_user.first_name = "First"
            mock_user.last_name = "Last"
            mock_q.filter.return_value.first.return_value = mock_user
        elif model == TestQuestion:
            mock_tq = MagicMock(spec=TestQuestion)
            mock_tq.question_id = mock_resp.question_id
            mock_tq.points = 10.0
            mock_tq.order_number = 1
            mock_tq.group = None
            mock_q.options.return_value.filter.return_value.all.return_value = [mock_tq]
            mock_q.filter.return_value.all.return_value = [mock_tq]
        return mock_q

    mock_db_session.query.side_effect = mock_query

    # --- Act ---
    result = attempt_service.get_attempt_detail(mock_db_session, attempt_id, user_id)

    # --- Assert ---
    assert result.id == attempt_id
    assert result.test_title == "Test Title"
    assert len(result.details) == 1
    assert result.details[0].points_earned == 5.0
    assert result.details[0].order_number == 1
    assert result.details[0].skill_area == "reading"
    assert result.details[0].correct_answer == "A"
    assert result.details[0].explanation == "Matched paragraph B."
    assert result.primary_skill == "reading"
    assert result.skills == ["reading"]
    assert result.graded_at is not None


def test_get_attempt_detail_sorts_by_order_and_resolves_hierarchy(mock_db_session):
    attempt_id = uuid4()
    user_id = uuid4()

    mock_attempt = MagicMock(spec=TestAttempt)
    mock_attempt.id = attempt_id
    mock_attempt.student_id = user_id
    mock_attempt.test = MagicMock(title="Reading Academic", test_type=None, passing_score=65.0, show_results_immediately=True)
    mock_attempt.test_id = uuid4()
    mock_attempt.attempt_number = 1
    mock_attempt.status = AttemptStatus.GRADED
    mock_attempt.started_at = datetime.now(timezone.utc)
    mock_attempt.submitted_at = datetime.now(timezone.utc)
    mock_attempt.time_taken_seconds = 900
    mock_attempt.total_score = 8.0
    mock_attempt.percentage_score = 80.0
    mock_attempt.band_score = 7.5
    mock_attempt.passed = True
    mock_attempt.ai_feedback = None
    mock_attempt.teacher_feedback = None
    mock_attempt.graded_by = None
    mock_attempt.graded_at = datetime.now(timezone.utc)
    mock_attempt.ip_address = None
    mock_attempt.user_agent = None

    q1_id = uuid4()
    q2_id = uuid4()

    resp2 = MagicMock(spec=TestResponse)
    resp2.question_id = q2_id
    resp2.points_earned = 1.0
    resp2.audio_response_url = None
    resp2.response_text = "TRUE"
    resp2.response_data = None
    resp2.is_correct = True
    resp2.auto_graded = True
    resp2.ai_points_earned = None
    resp2.ai_band_score = None
    resp2.ai_rubric_scores = None
    resp2.ai_feedback = None
    resp2.teacher_points_earned = None
    resp2.teacher_band_score = None
    resp2.teacher_rubric_scores = None
    resp2.teacher_feedback = None
    resp2.time_spent_seconds = 15
    resp2.flagged_for_review = False
    qb2 = MagicMock(spec=QuestionBank)
    qb2.question_text = "Question two"
    qb2.question_type = QuestionType.TRUE_FALSE_NOT_GIVEN
    qb2.skill_area = SkillArea.READING
    qb2.options = None
    qb2.correct_answer = "TRUE"
    qb2.explanation = "See line 10"
    qb2.image_url = None
    qb2.audio_url = None
    resp2.question = qb2

    resp1 = MagicMock(spec=TestResponse)
    resp1.question_id = q1_id
    resp1.points_earned = 0.0
    resp1.audio_response_url = None
    resp1.response_text = "B"
    resp1.response_data = None
    resp1.is_correct = False
    resp1.auto_graded = True
    resp1.ai_points_earned = None
    resp1.ai_band_score = None
    resp1.ai_rubric_scores = None
    resp1.ai_feedback = None
    resp1.teacher_points_earned = None
    resp1.teacher_band_score = None
    resp1.teacher_rubric_scores = None
    resp1.teacher_feedback = None
    resp1.time_spent_seconds = 20
    resp1.flagged_for_review = True
    qb1 = MagicMock(spec=QuestionBank)
    qb1.question_text = "Question one"
    qb1.question_type = QuestionType.MULTIPLE_CHOICE
    qb1.skill_area = SkillArea.READING
    qb1.options = [{"key": "A", "text": "Opt A"}, {"key": "B", "text": "Opt B"}]
    qb1.correct_answer = "A"
    qb1.explanation = "See line 2"
    qb1.image_url = None
    qb1.audio_url = None
    resp1.question = qb1

    # Return out of order from ORM to ensure service sorts by order_number
    mock_attempt.ai_grading_status = None
    mock_attempt.ai_grading_error = None
    mock_attempt.responses = [resp2, resp1]

    mock_section = MagicMock(name="Reading Section", skill_area=SkillArea.READING)
    mock_section.name = "Reading Section"
    mock_passage = MagicMock(title="Urban Heat", text_content="Long passage body.", image_url=None, audio_url=None)
    mock_part = MagicMock(order_number=1, image_url=None, audio_url=None, passage=mock_passage, test_section=mock_section)
    mock_part.name = "Passage 1"
    mock_group = MagicMock(instructions="Answer Q1-Q2", image_url=None, part=mock_part)
    mock_group.name = "Questions 1-2"

    tq1 = MagicMock(spec=TestQuestion, question_id=q1_id, points=1.0, order_number=1, group=mock_group)
    tq2 = MagicMock(spec=TestQuestion, question_id=q2_id, points=1.0, order_number=2, group=mock_group)

    from app.models.user import User

    def mock_query(model):
        mock_q = MagicMock()
        if model == TestAttempt:
            mock_q.options.return_value.filter.return_value.first.return_value = mock_attempt
        elif model == User:
            mock_q.filter.return_value.first.return_value = None
        elif model == TestQuestion:
            mock_q.options.return_value.filter.return_value.all.return_value = [tq2, tq1]
        return mock_q

    mock_db_session.query.side_effect = mock_query

    result = attempt_service.get_attempt_detail(mock_db_session, attempt_id, user_id)

    assert [d.order_number for d in result.details] == [1, 2]
    assert result.details[0].question_id == q1_id
    assert result.details[0].passage_title == "Urban Heat"
    assert result.details[0].part_name == "Passage 1"
    assert result.details[0].group_name == "Questions 1-2"
    assert result.details[0].correct_answer == "A"
    assert result.details[1].correct_answer == "TRUE"


def test_get_attempt_detail_hides_answers_when_in_progress(mock_db_session):
    attempt_id = uuid4()
    user_id = uuid4()

    mock_attempt = MagicMock(spec=TestAttempt)
    mock_attempt.id = attempt_id
    mock_attempt.student_id = user_id
    mock_attempt.test = MagicMock(title="Ongoing Test", test_type=None, passing_score=60.0, show_results_immediately=True)
    mock_attempt.test_id = uuid4()
    mock_attempt.attempt_number = 1
    mock_attempt.status = AttemptStatus.IN_PROGRESS
    mock_attempt.started_at = datetime.now(timezone.utc)
    mock_attempt.test = MagicMock(class_id=uuid4(), passing_score=5.0)
    mock_attempt.submitted_at = None
    mock_attempt.time_taken_seconds = None
    mock_attempt.total_score = None
    mock_attempt.percentage_score = None
    mock_attempt.band_score = None
    mock_attempt.passed = None
    mock_attempt.ai_feedback = None
    mock_attempt.teacher_feedback = None
    mock_attempt.graded_by = None
    mock_attempt.graded_at = None
    mock_attempt.ip_address = None
    mock_attempt.user_agent = None

    q_id = uuid4()
    mock_resp = MagicMock(spec=TestResponse)
    mock_resp.question_id = q_id
    mock_resp.points_earned = 0.0
    mock_resp.audio_response_url = None
    mock_resp.response_text = None
    mock_resp.response_data = None
    mock_resp.is_correct = None
    mock_resp.auto_graded = False
    mock_resp.ai_points_earned = None
    mock_resp.ai_band_score = None
    mock_resp.ai_rubric_scores = None
    mock_resp.ai_feedback = None
    mock_resp.teacher_points_earned = None
    mock_resp.teacher_band_score = None
    mock_resp.teacher_rubric_scores = None
    mock_resp.teacher_feedback = None
    mock_resp.time_spent_seconds = None
    mock_resp.flagged_for_review = False

    mock_qb = MagicMock(spec=QuestionBank)
    mock_qb.question_text = "Secret Q"
    mock_qb.question_type = QuestionType.MULTIPLE_CHOICE
    mock_qb.skill_area = SkillArea.LISTENING
    mock_qb.options = [{"key": "A", "text": "Opt A"}]
    mock_qb.correct_answer = "A"
    mock_qb.explanation = "Secret explanation"
    mock_qb.image_url = None
    mock_qb.audio_url = "https://cdn.example.com/audio.mp3"
    mock_resp.question = mock_qb
    mock_attempt.ai_grading_status = None
    mock_attempt.ai_grading_error = None
    mock_attempt.responses = [mock_resp]

    mock_tq = MagicMock(spec=TestQuestion, question_id=q_id, points=1.0, order_number=1, group=None)

    from app.models.user import User

    def mock_query(model):
        mock_q = MagicMock()
        if model == TestAttempt:
            mock_q.options.return_value.filter.return_value.first.return_value = mock_attempt
        elif model == User:
            mock_q.filter.return_value.first.return_value = None
        elif model == TestQuestion:
            mock_q.options.return_value.filter.return_value.all.return_value = [mock_tq]
        return mock_q

    mock_db_session.query.side_effect = mock_query

    result = attempt_service.get_attempt_detail(mock_db_session, attempt_id, user_id)

    assert result.details[0].correct_answer is None
    assert result.details[0].explanation is None

# =======================================================
# 6. HELPER METHODS
# =======================================================
def test_helper_check_answer_correctness():
    assert attempt_service._check_answer_correctness(["A"], "A", QuestionType.MULTIPLE_CHOICE) is True
    assert attempt_service._check_answer_correctness("  TrUe ", "TRUE", QuestionType.TRUE_FALSE_NOT_GIVEN) is True

def test_helper_calculate_band_score():
    # Cambridge 40-question lookup: 100% -> 40/40 -> 9.0, 50% -> 20/40 -> 5.5 (listening)
    assert attempt_service._calculate_band_score(100) == 9.0
    assert attempt_service._calculate_band_score(50) == 5.5


# =======================================================
# 7. DETAILED AI QUESTION EXPLANATION & EVIDENCE
# =======================================================
@pytest.mark.asyncio
async def test_explain_attempt_question_returns_cached(mock_db_session):
    attempt_id = uuid4()
    question_id = uuid4()
    user_id = uuid4()

    mock_resp = MagicMock(spec=TestResponse)
    mock_resp.question_id = question_id
    mock_resp.response_data = {
        "selected": "B",
        "ai_explanation": {
            "summary": "Thông tin trùng khớp đoạn 1.",
            "evidence_quote": "Solar panels reduced household grid dependency by 40%.",
            "evidence_location": "Đoạn 1",
            "evidence_translation": "Tấm pin mặt trời giảm 40% phụ thuộc lưới điện.",
            "paraphrase_pairs": [
                {"in_question": "cut reliance on electricity grid", "in_passage": "reduced household grid dependency"}
            ],
            "why_correct": "Câu văn khẳng định mức giảm là 40%.",
            "why_wrong": "Phương án B nói tăng là trái ngược.",
            "exam_tip": "Chú ý động từ chỉ xu hướng tăng/giảm.",
        },
    }

    mock_attempt = MagicMock(spec=TestAttempt)
    mock_attempt.id = attempt_id
    mock_attempt.student_id = user_id
    mock_attempt.status = AttemptStatus.GRADED
    mock_attempt.test = MagicMock(show_results_immediately=True)
    mock_attempt.responses = [mock_resp]

    mock_db_session.query.return_value.options.return_value.filter.return_value.first.return_value = mock_attempt

    with patch("app.services.test.test_attempt_service.call_gemini_json", new_callable=AsyncMock) as mock_gemini:
        res = await attempt_service.explain_attempt_question(
            db=mock_db_session,
            attempt_id=attempt_id,
            question_id=question_id,
            user_id=user_id,
        )

    assert mock_gemini.call_count == 0
    assert res.cached is True
    assert res.evidence_location == "Đoạn 1"
    assert len(res.paraphrase_pairs) == 1


@pytest.mark.asyncio
async def test_explain_attempt_question_generates_and_persists(mock_db_session):
    attempt_id = uuid4()
    question_id = uuid4()
    user_id = uuid4()

    mock_qb = MagicMock(spec=QuestionBank)
    mock_qb.question_text = "Urban farming improves local food resilience."
    mock_qb.question_type = QuestionType.TRUE_FALSE_NOT_GIVEN
    mock_qb.correct_answer = "TRUE"
    mock_qb.explanation = None
    mock_qb.options = None

    mock_resp = MagicMock(spec=TestResponse)
    mock_resp.question_id = question_id
    mock_resp.question = mock_qb
    mock_resp.response_text = "FALSE"
    mock_resp.response_data = None
    mock_resp.is_correct = False

    mock_attempt = MagicMock(spec=TestAttempt)
    mock_attempt.id = attempt_id
    mock_attempt.test_id = uuid4()
    mock_attempt.student_id = user_id
    mock_attempt.status = AttemptStatus.GRADED
    mock_attempt.test = MagicMock(show_results_immediately=True)
    mock_attempt.responses = [mock_resp]

    mock_passage = MagicMock()
    mock_passage.title = "Future Cities"
    mock_passage.text_content = "Rooftop gardens have strengthened neighborhood supply chains against disruptions."
    mock_part = MagicMock(passage=mock_passage)
    mock_group = MagicMock(part=mock_part)
    mock_tq = MagicMock(spec=TestQuestion, group=mock_group)

    def mock_query(model):
        mock_q = MagicMock()
        if model == TestAttempt:
            mock_q.options.return_value.filter.return_value.first.return_value = mock_attempt
        elif model == TestQuestion:
            mock_q.options.return_value.filter.return_value.first.return_value = mock_tq
        return mock_q

    mock_db_session.query.side_effect = mock_query

    fake_ai = {
        "summary": "Thông tin hoàn toàn trùng khớp với bài đọc.",
        "evidence_quote": "Rooftop gardens have strengthened neighborhood supply chains against disruptions.",
        "evidence_location": "Đoạn 1",
        "evidence_translation": "Vườn trên mái đã củng cố chuỗi cung ứng địa phương trước các gián đoạn.",
        "paraphrase_pairs": [
            {"in_question": "food resilience", "in_passage": "strengthened neighborhood supply chains"}
        ],
        "why_correct": "Đoạn 1 nêu rõ hệ thống cung ứng được củng cố.",
        "why_wrong": "FALSE là sai vì không có chi tiết nào phủ nhận thông tin này.",
        "exam_tip": "Phân biệt từ đồng nghĩa của từ khóa chính.",
    }

    with patch(
        "app.services.test.test_attempt_service.call_gemini_json",
        new_callable=AsyncMock,
        return_value=fake_ai,
    ):
        res = await attempt_service.explain_attempt_question(
            db=mock_db_session,
            attempt_id=attempt_id,
            question_id=question_id,
            user_id=user_id,
        )

    assert res.cached is False
    assert res.evidence_quote == fake_ai["evidence_quote"]
    assert mock_resp.response_data["ai_explanation"]["why_correct"] == fake_ai["why_correct"]
    assert mock_db_session.commit.called


@pytest.mark.asyncio
async def test_explain_attempt_question_blocks_in_progress(mock_db_session):
    attempt_id = uuid4()
    question_id = uuid4()
    user_id = uuid4()

    mock_attempt = MagicMock(spec=TestAttempt)
    mock_attempt.id = attempt_id
    mock_attempt.student_id = user_id
    mock_attempt.status = AttemptStatus.IN_PROGRESS
    mock_attempt.test = MagicMock(show_results_immediately=True)
    mock_attempt.responses = []

    mock_db_session.query.return_value.options.return_value.filter.return_value.first.return_value = mock_attempt

    with pytest.raises(HTTPException) as exc_info:
        await attempt_service.explain_attempt_question(
            db=mock_db_session,
            attempt_id=attempt_id,
            question_id=question_id,
            user_id=user_id,
        )

    assert exc_info.value.status_code == 400


def test_map_response_exposes_preauthored_structured_explanation_only_when_revealed():
    q_id = uuid4()
    mock_qb = MagicMock(spec=QuestionBank)
    mock_qb.id = q_id
    mock_qb.question_text = "Sample stem"
    mock_qb.question_type = QuestionType.MULTIPLE_CHOICE
    mock_qb.skill_area = SkillArea.READING
    mock_qb.options = [{"key": "A", "text": "Choice A"}]
    mock_qb.correct_answer = "A"
    mock_qb.explanation = "Author explanation"
    mock_qb.extra_metadata = {
        "structured_explanation": {
            "summary": "Khớp đoạn 2",
            "evidence_quote": "Exact evidence from passage.",
            "evidence_location": "Đoạn 2",
            "why_correct": "Vì đoạn 2 nêu đúng ý A.",
            "exam_tip": "Chú ý paraphrase.",
        }
    }
    mock_qb.image_url = None
    mock_qb.audio_url = None

    mock_resp = MagicMock(spec=TestResponse)
    mock_resp.question_id = q_id
    mock_resp.question = mock_qb
    mock_resp.response_text = "A"
    mock_resp.response_data = {"selected": "A"}
    mock_resp.audio_response_url = None
    mock_resp.is_correct = True
    mock_resp.auto_graded = True
    mock_resp.points_earned = 1.0
    mock_resp.ai_points_earned = None
    mock_resp.ai_band_score = None
    mock_resp.ai_rubric_scores = None
    mock_resp.ai_feedback = None
    mock_resp.teacher_points_earned = None
    mock_resp.teacher_band_score = None
    mock_resp.teacher_rubric_scores = None
    mock_resp.teacher_feedback = None
    mock_resp.time_spent_seconds = 10
    mock_resp.flagged_for_review = False

    hidden = attempt_service._map_response_to_result_schema(
        resp=mock_resp,
        max_points=1.0,
        tq=None,
        can_reveal_answers=False,
    )
    assert hidden.explanation is None
    assert hidden.structured_explanation is None

    revealed = attempt_service._map_response_to_result_schema(
        resp=mock_resp,
        max_points=1.0,
        tq=None,
        can_reveal_answers=True,
    )
    assert revealed.explanation == "Author explanation"
    assert revealed.structured_explanation is not None
    assert revealed.structured_explanation.evidence_quote == "Exact evidence from passage."
    assert revealed.structured_explanation.evidence_location == "Đoạn 2"