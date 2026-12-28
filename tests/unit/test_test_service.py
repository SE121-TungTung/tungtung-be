import pytest
from uuid import uuid4
from unittest.mock import MagicMock, AsyncMock, patch
from fastapi import HTTPException, UploadFile
from datetime import datetime

# ✅ FIX: Import đúng tên class từ schema
from app.schemas.test.test_create import (
    TestCreate, 
    TestSectionCreate, 
    TestSectionPartCreate, 
    QuestionGroupCreate, 
    QuestionCreate
)
from app.models.test import (
    Test, TestStatus, TestType, SkillArea, 
    QuestionType, QuestionBank
)
from app.services.test.test import test_service

# ==========================================
# 1. TEST CREATE TEST
# ==========================================
@pytest.mark.asyncio
async def test_create_test_success(mock_db_session, mock_upload_service, sample_user_id):
    # ... (Giữ nguyên phần Arrange data đầu vào) ...
    question_data = QuestionCreate(
        title="Q1",
        question_text="What is 1+1?",
        question_type=QuestionType.MULTIPLE_CHOICE,
        points=1.0,
        audio_url="file:q1_audio.mp3",
        skill_area=SkillArea.READING
    )
    
    group_data = QuestionGroupCreate(
        name="Group 1",
        order_number=1,
        question_type=QuestionType.MULTIPLE_CHOICE,
        questions=[question_data],
        image_url="file:group_img.png"
    )
    
    part_data = TestSectionPartCreate(
        name="Part 1",
        order_number=1,
        question_groups=[group_data],
        audio_url="file:part_audio.mp3",
        structure_part_id=None
    )
    
    section_data = TestSectionCreate(
        name="Section 1",
        skill_area=SkillArea.READING,
        order_number=1,
        parts=[part_data],
        structure_section_id=None
    )
    
    test_create_data = TestCreate(
        title="Unit Test Exam",
        test_type=TestType.QUIZ,
        sections=[section_data],
        exam_type_id=None, 
        structure_id=None
    )

    mock_files = [
        UploadFile(filename="q1_audio.mp3", file=MagicMock()),
        UploadFile(filename="group_img.png", file=MagicMock()),
        UploadFile(filename="part_audio.mp3", file=MagicMock())
    ]

    mock_db_session.query.return_value.filter.return_value.first.return_value = None

    # --- Act ---
    with patch(
        "app.services.test.test.upload_many_and_save_metadata",
        new=AsyncMock(return_value=[
            MagicMock(file_path="http://mock-url.com/q1_audio.mp3"),
            MagicMock(file_path="http://mock-url.com/group_img.png"),
            MagicMock(file_path="http://mock-url.com/part_audio.mp3"),
        ]),
    ) as mock_many_upload:
        result = await test_service.create_test(
            db=mock_db_session,
            data=test_create_data,
            created_by=sample_user_id,
            files=mock_files
        )

    # --- Assert ---
    assert mock_db_session.add.call_count >= 6 
    assert mock_db_session.commit.called
    assert mock_many_upload.call_count == 1

# ==========================================
# 2. TEST GET TEST (Fix Pydantic Error)
# ==========================================
def test_get_test_for_student_success(mock_db_session):
    # --- Arrange ---
    test_id = uuid4()
    
    # FIX: Gán giá trị cụ thể cho Mock Object để Pydantic validate
    mock_test = MagicMock(spec=Test)
    mock_test.id = test_id
    mock_test.title = "Sample Test Title"          # str
    mock_test.description = "Sample Desc"          # str
    mock_test.class_id = None
    mock_test.instructions = "Do this"             # str
    mock_test.test_type = TestType.QUIZ            # Enum
    mock_test.time_limit_minutes = 60              # int
    mock_test.total_points = 100.0                 # float
    mock_test.passing_score = 50.0                 # float
    mock_test.max_attempts = 1                     # int
    mock_test.randomize_questions = False          # bool
    mock_test.show_results_immediately = True      # bool
    mock_test.status = TestStatus.PUBLISHED        # Enum
    mock_test.ai_grading_enabled = False           # bool
    mock_test.start_time = None
    mock_test.end_time = None
    
    # Relationships (Empty list for simplicity)
    mock_test.sections = [] 
    
    # Mock Query Chain
    mock_query = mock_db_session.query.return_value
    mock_query.options.return_value = mock_query
    mock_query.filter.return_value = mock_query
    mock_query.first.return_value = mock_test

    # --- Act ---
    result = test_service.get_test_for_student(mock_db_session, test_id)

    # --- Assert ---
    assert result.id == test_id
    assert result.title == "Sample Test Title"

def test_get_test_for_teacher_success(mock_db_session):
    # --- Arrange ---
    test_id = uuid4()
    user_id = uuid4()
    
    # FIX: Gán đầy đủ giá trị cho Teacher Response (nhiều field hơn Student)
    mock_test = MagicMock(spec=Test)
    mock_test.id = test_id
    mock_test.title = "Teacher Test"
    mock_test.description = "Desc"
    mock_test.instructions = "Instr"
    mock_test.test_type = TestType.FINAL
    mock_test.time_limit_minutes = 90
    mock_test.total_points = 100.0
    mock_test.passing_score = 60.0
    mock_test.max_attempts = 2
    mock_test.randomize_questions = True
    mock_test.show_results_immediately = False
    mock_test.status = TestStatus.DRAFT
    mock_test.ai_grading_enabled = True
    mock_test.start_time = datetime.now()
    mock_test.end_time = datetime.now()
    
    # Audit fields
    mock_test.created_by = user_id
    mock_test.created_at = datetime.now()
    mock_test.updated_at = datetime.now()
    mock_test.class_id = None
    mock_test.course_id = None
    mock_test.exam_type_id = None
    mock_test.structure_id = None
    
    mock_test.sections = [] 

    mock_query = mock_db_session.query.return_value
    mock_query.options.return_value = mock_query
    mock_query.filter.return_value = mock_query
    mock_query.first.return_value = mock_test

    # --- Act ---
    result = test_service.get_test_for_teacher(mock_db_session, test_id)

    # --- Assert ---
    assert result.id == test_id
    assert result.created_by == user_id

def test_get_test_not_found(mock_db_session):
    # --- Arrange ---
    mock_db_session.query.return_value.options.return_value.filter.return_value.filter.return_value.first.return_value = None
    
    # --- Act & Assert ---
    with pytest.raises(HTTPException) as exc:
        test_service.get_test_for_student(mock_db_session, uuid4())
    assert exc.value.status_code == 404

# ==========================================
# 3. TEST LIST TESTS
# ==========================================
def test_list_tests_filters(mock_db_session):
    # --- Arrange ---
    # Mock list of tests
    # Cần mock attribute sections và questions cho eager loading
    t1 = MagicMock(spec=Test)
    t1.id = uuid4()
    t1.title = "Test 1"
    t1.description = "Reading test 1"
    t1.sections = [MagicMock(skill_area=SkillArea.READING)]
    t1.questions = [MagicMock(), MagicMock()] # 2 questions
    t1.test_type = TestType.QUIZ
    t1.time_limit_minutes = 30
    t1.total_points = 10.0
    t1.created_at = datetime.now()
    t1.updated_at = None
    t1.start_time = None
    t1.end_time = None
    t1.class_id = None
    t1.created_by = None
    t1.status = TestStatus.PUBLISHED

    t2 = MagicMock(spec=Test)
    t2.id = uuid4()
    t2.title = "Test 2"
    t2.description = None
    t2.sections = []
    t2.questions = []
    t2.test_type = None
    t2.time_limit_minutes = None
    t2.total_points = 0.0
    t2.created_at = datetime.now()
    t2.updated_at = None
    t2.start_time = None
    t2.end_time = None
    t2.class_id = None
    t2.created_by = None
    t2.status = TestStatus.DRAFT

    row1 = MagicMock(
        total_attempts=4,
        pending_attempts=1,
        graded_attempts=2,
        in_progress_attempts=1,
        unique_students=3,
        avg_percentage=75.0,
        passed_attempts=2,
        last_attempt_at=None,
    )
    row1.__getitem__ = lambda self, idx: t1.id
    row2 = MagicMock(
        total_attempts=0,
        pending_attempts=0,
        graded_attempts=0,
        in_progress_attempts=0,
        unique_students=0,
        avg_percentage=None,
        passed_attempts=0,
        last_attempt_at=None,
    )
    row2.__getitem__ = lambda self, idx: t2.id

    base_q = MagicMock()
    base_q.filter.return_value = base_q
    base_q.count.return_value = 2

    id_q = MagicMock()
    id_q.outerjoin.return_value = id_q
    id_q.order_by.return_value = id_q
    id_q.offset.return_value = id_q
    id_q.limit.return_value = id_q
    id_q.all.return_value = [row1, row2]
    base_q.with_entities.return_value = id_q

    subq = MagicMock()
    subq.filter.return_value = subq
    subq.group_by.return_value = subq
    subq.subquery.return_value = MagicMock()

    tests_q = MagicMock()
    tests_q.options.return_value = tests_q
    tests_q.filter.return_value = tests_q
    tests_q.all.return_value = [t1, t2]

    mock_db_session.query.side_effect = [base_q, subq, subq, tests_q]

    # --- Act ---
    result = test_service.list_tests(
        db=mock_db_session,
        status=TestStatus.PUBLISHED.value,
        skill=SkillArea.READING.value,
    )

    # --- Assert ---
    assert result.meta.total == 2
    assert len(result.data) == 2
    assert result.data[0].total_attempts_count == 4
    assert result.data[0].pass_rate == 100.0
    assert len(result.data) == 2
    assert result.data[0].title == "Test 1"
    assert result.data[0].total_questions == 2

    # Verify filters were called
    assert base_q.filter.call_count >= 1

# ==========================================
# 4. TEST GET SUMMARY
# ==========================================
def test_get_test_summary(mock_db_session):
    # --- Arrange ---
    test_id = uuid4()
    mock_test = MagicMock(spec=Test)
    mock_test.id = test_id
    mock_test.title = "Summary Test"
    mock_test.total_points = 100
    mock_test.test_type = TestType.FINAL
    mock_test.status = TestStatus.PUBLISHED
    
    # Mock Test Query
    # Query 1: Get Test
    mock_db_session.query.return_value.filter.return_value.first.return_value = mock_test
    
    # Mock các query count/scalar tiếp theo
    # Vì service gọi db.query() nhiều lần, ta cần config side_effect hoặc return value cho các lần gọi
    # Cách đơn giản nhất cho unit test service cô lập là mock hàm count() và scalar() của query builder
    
    # Tạo một mock query builder chung
    mock_query = mock_db_session.query.return_value
    mock_query.filter.return_value = mock_query
    mock_query.count.return_value = 10 # Default for count()
    mock_query.scalar.return_value = 85.5 # Default for scalar() (avg score)

    # --- Act ---
    result = test_service.get_test_summary(mock_db_session, test_id)

    # --- Assert ---
    assert result["id"] == test_id
    assert result["title"] == "Summary Test"
    # Logic: pass_rate = (passed_count / completed_attempts) * 100
    # count() trả về 10 cho cả passed_count và completed_attempts -> 100%
    assert result["pass_rate"] == 100.0
    assert result["average_score"] == 85.5
    assert result["total_questions"] == 10


def test_build_test_response_hides_structured_explanation_from_student_visible_metadata():
    from app.models.test import ContentPassage, TestSection, TestSectionPart, QuestionGroup, TestQuestion

    mock_test = MagicMock(spec=Test)
    mock_test.id = uuid4()
    mock_test.title = "Reading Test"
    mock_test.description = None
    mock_test.instructions = None
    mock_test.test_type = TestType.QUIZ
    mock_test.time_limit_minutes = 60
    mock_test.total_points = 10
    mock_test.passing_score = 50
    mock_test.max_attempts = 1
    mock_test.randomize_questions = False
    mock_test.show_results_immediately = True
    mock_test.start_time = None
    mock_test.end_time = None
    mock_test.status = TestStatus.PUBLISHED
    mock_test.ai_grading_enabled = False
    mock_test.created_by = uuid4()
    mock_test.created_at = datetime.now()
    mock_test.updated_at = datetime.now()
    mock_test.class_id = None
    mock_test.course_id = None
    mock_test.exam_type_id = None
    mock_test.structure_id = None

    qb = MagicMock(spec=QuestionBank)
    qb.id = uuid4()
    qb.title = "Q1"
    qb.question_text = "Question text?"
    qb.question_type = QuestionType.MULTIPLE_CHOICE
    qb.difficulty_level = None
    qb.skill_area = SkillArea.READING
    qb.options = [{"key": "A", "text": "Opt A", "is_correct": True}]
    qb.image_url = None
    qb.audio_url = None
    qb.tags = None
    qb.status = MagicMock(value="active")
    qb.correct_answer = "A"
    qb.rubric = None
    qb.explanation = "Pre-authored explanation"
    qb.extra_metadata = {
        "source": "Cambridge",
        "structured_explanation": {
            "summary": "Tóm tắt",
            "evidence_quote": "Evidence sentence",
            "why_correct": "Vì dẫn chứng khớp hoàn toàn.",
        },
    }

    tq = MagicMock(spec=TestQuestion)
    tq.question = qb
    tq.points = 1
    tq.order_number = 1
    tq.group_order_number = 1

    group = MagicMock(spec=QuestionGroup)
    group.id = uuid4()
    group.name = "G1"
    group.order_number = 1
    group.question_type = QuestionType.MULTIPLE_CHOICE
    group.instructions = None
    group.image_url = None
    group.test_questions = [tq]

    part = MagicMock(spec=TestSectionPart)
    part.id = uuid4()
    part.name = "P1"
    part.order_number = 1
    part.passage = MagicMock(spec=ContentPassage, id=uuid4(), title="P", text_content="Body", audio_url=None, image_url=None, duration_seconds=None)
    part.min_questions = None
    part.max_questions = None
    part.image_url = None
    part.audio_url = None
    part.instructions = None
    part.structure_part_id = None
    part.question_groups = [group]

    sec = MagicMock(spec=TestSection)
    sec.id = uuid4()
    sec.name = "Sec 1"
    sec.order_number = 1
    sec.skill_area = SkillArea.READING
    sec.time_limit_minutes = None
    sec.instructions = None
    sec.structure_section_id = None
    sec.parts = [part]

    mock_test.sections = [sec]

    payload = test_service.build_test_response(mock_test)
    q_payload = payload["sections"][0]["parts"][0]["question_groups"][0]["questions"][0]

    assert q_payload["visible_metadata"] == {"source": "Cambridge"}
    assert "structured_explanation" in q_payload["internal_metadata"]
    assert q_payload["explanation"] == "Pre-authored explanation"


@pytest.mark.asyncio
async def test_generate_question_explanation_uses_teacher_quote_and_fallback():
    from unittest.mock import patch
    from app.schemas.test.test_create import TeacherGenerateExplanationRequest

    req = TeacherGenerateExplanationRequest(
        question_text="The Antikythera mechanism was used for astronomical calculations.",
        question_type="true_false_not_given",
        skill_area="reading",
        correct_answer="TRUE",
        passage_title="Antikythera",
        passage_content="Paragraph A. Divers found a wreck.\n\nResearchers discovered its gears predicted eclipses and planetary motions.",
        evidence_quote="Researchers discovered its gears predicted eclipses and planetary motions.",
    )

    with patch(
        "app.services.test.test.call_gemini_json",
        new=AsyncMock(side_effect=HTTPException(status_code=503, detail="down")),
    ):
        res = await test_service.generate_question_explanation(req)

    assert res.evidence_quote == "Researchers discovered its gears predicted eclipses and planetary motions."
    assert res.evidence_location == "Đoạn 2"
    assert "TRUE" in res.why_correct


@pytest.mark.asyncio
async def test_update_test_syncs_sections_and_updates_question_explanation(
    mock_db_session, sample_user_id
):
    from unittest.mock import patch
    from app.schemas.test.test_create import TestUpdate
    from app.models.test import TestQuestion

    test_id = uuid4()
    q_id = uuid4()

    mock_test = MagicMock(spec=Test)
    mock_test.id = test_id
    mock_test.status = TestStatus.PUBLISHED
    mock_test.sections = []

    mock_qb = MagicMock(spec=QuestionBank)
    mock_qb.id = q_id

    def query_side_effect(model):
        mq = MagicMock()
        mq.options.return_value = mq
        mq.filter.return_value = mq
        mq.delete.return_value = 0
        mq.all.return_value = []
        if model is Test:
            mq.first.return_value = mock_test
        elif model is QuestionBank:
            mq.first.return_value = mock_qb
        elif model is TestQuestion:
            mq.delete.return_value = 0
        return mq

    mock_db_session.query.side_effect = query_side_effect

    payload = TestUpdate(
        title="Updated IELTS Test",
        status=TestStatus.PUBLISHED,
        sections=[
            TestSectionCreate(
                name="Section 1",
                skill_area=SkillArea.READING,
                order_number=1,
                parts=[
                    TestSectionPartCreate(
                        name="Part 1",
                        order_number=1,
                        question_groups=[
                            QuestionGroupCreate(
                                name="G1",
                                order_number=1,
                                question_type=QuestionType.MULTIPLE_CHOICE,
                                questions=[
                                    QuestionCreate(
                                        id=q_id,
                                        title="Q1",
                                        question_text="Updated stem?",
                                        question_type=QuestionType.MULTIPLE_CHOICE,
                                        skill_area=SkillArea.READING,
                                        correct_answer="B",
                                        explanation="Teacher authored explanation",
                                        extra_metadata={
                                            "structured_explanation": {
                                                "evidence_quote": "Updated verbatim quote.",
                                                "evidence_location": "Đoạn 1",
                                                "why_correct": "Teacher authored explanation",
                                            }
                                        },
                                        points=2.0,
                                    )
                                ],
                            )
                        ],
                    )
                ],
            )
        ],
    )

    with patch("app.services.test.test.audit_service.log") as mock_audit:
        res = await test_service.update_test(
            db=mock_db_session,
            test_id=test_id,
            payload=payload,
            user_id=sample_user_id,
        )

    assert res.title == "Updated IELTS Test"
    assert res.total_points == 2.0
    assert mock_qb.explanation == "Teacher authored explanation"
    assert mock_qb.extra_metadata["structured_explanation"]["evidence_quote"] == "Updated verbatim quote."
    assert mock_db_session.commit.called
    assert mock_audit.called


@pytest.mark.asyncio
async def test_generate_part_explanations_batch_merges_ai_and_fallback():
    from unittest.mock import patch

    qid1 = str(uuid4())
    qid2 = str(uuid4())
    passage_text = (
        "Agent: The destination for this commercial shipment is Auckland, New Zealand.\n"
        "Customer: That works well, please book bank transfer as our payment method."
    )

    ai_response = {
        qid1: {
            "summary": "Đích đến là New Zealand.",
            "evidence_quote": "The destination for this commercial shipment is Auckland, New Zealand.",
            "evidence_location": "",
            "evidence_translation": "Điểm đến của lô hàng thương mại này là Auckland, New Zealand.",
            "paraphrase_pairs": [
                {"in_question": "Destination Country", "in_passage": "destination for this commercial shipment", "note": "Khớp trực tiếp"}
            ],
            "why_correct": "Nhân viên xác nhận lô hàng chuyển tới New Zealand.",
            "why_wrong": "Tránh nhầm tên thành phố Auckland với quốc gia New Zealand.",
            "exam_tip": "Chú ý phân biệt thành phố và quốc gia khi điền form.",
        }
    }

    with patch("app.services.test.test.call_gemini_json", new=AsyncMock(return_value=ai_response)):
        batch = await test_service.generate_part_explanations_batch(
            skill_area="listening",
            passage_title="Part 1",
            passage_content=passage_text,
            questions=[
                {
                    "question_id": qid1,
                    "order_number": 2,
                    "question_type": "note_completion",
                    "question_text": "Destination Country: [_______]",
                    "options": None,
                    "correct_answer": "New Zealand",
                    "teacher_note": "",
                },
                {
                    "question_id": qid2,
                    "order_number": 9,
                    "question_type": "note_completion",
                    "question_text": "Preferred payment method: [_______]",
                    "options": None,
                    "correct_answer": "bank transfer",
                    "teacher_note": "",
                },
            ],
        )

    assert qid1 in batch
    assert batch[qid1]["why_correct"] == "Nhân viên xác nhận lô hàng chuyển tới New Zealand."
    assert batch[qid1]["evidence_location"] == "Đoạn 1"
    assert len(batch[qid1]["paraphrase_pairs"]) == 1

    # qid2 bị thiếu trong response AI -> fallback có dẫn chứng rõ ràng thay vì để trống
    assert qid2 in batch
    assert "bank transfer" in batch[qid2]["why_correct"]
    assert batch[qid2]["evidence_quote"] is not None