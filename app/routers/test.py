from fastapi import APIRouter, Depends, UploadFile, File, Form, BackgroundTasks, Query, Request
from sqlalchemy.orm import Session
from typing import List, Optional
from uuid import UUID
import json
from pydantic import ValidationError

from app.core.database import get_db
from app.dependencies import get_current_user, CommonQueryParams
from app.models.user import UserRole
from app.models.file_upload import UploadType, AccessLevel

from app.core.route import ResponseWrapperRoute
from app.schemas.base_schema import ApiResponse, PaginationResponse
from app.core.exceptions import APIException # Đã cập nhật path core.exceptions

from app.schemas.test.test_create import (
    TestCreate,
    TestUpdate,
    TeacherGenerateExplanationRequest,
)
from app.schemas.test.test_read import (
    TeacherTestListResponse,
    StudentTestListResponse,
    TestDetailResponse,
    TeacherTestDetailResponse,
    TestAttemptDetailResponse,
    DetailedQuestionExplanationResponse,
)
from app.schemas.test.test_attempt import (
    StartAttemptResponse,
    SubmitAttemptRequest,
    SubmitAttemptResponse,
    GuestSubmitAttemptResponse,
    TestAttemptSummaryResponse,
    GradeAttemptRequest,
    TestAttemptHistoryResponse
)

from app.services.test.test import test_service
from app.services.test.test_attempt_service import attempt_service
from app.services.self_study_tasks import collect_test_mistakes

from app.schemas.test.speaking import (
    PreUploadResponse,
    BatchSubmitSpeakingRequest,
    BatchSubmitSpeakingResponse
)
from app.services.test.speaking_service import speaking_service
from app.services.infra.cloudinary import upload_and_save_metadata

from app.schemas.test.dictation import DictationResponse
from app.services.test.dictation_service import dictation_service

from app.schemas.test.speaking_random import SpeakingPart1Response
from app.services.test.speaking_random_service import speaking_random_service

router = APIRouter(tags=["Tests"], prefix="/tests", route_class=ResponseWrapperRoute)

def _get_managed_class_ids(db: Session, user_id: UUID) -> List[UUID]:
    from sqlalchemy import or_
    from app.models.academic import Class

    return [
        row[0]
        for row in db.query(Class.id)
        .filter(
            Class.deleted_at.is_(None),
            or_(
                Class.teacher_id == user_id,
                Class.substitute_teacher_id == user_id,
                Class.ta_id == user_id,
            ),
        )
        .all()
    ]


# ============================================================
# LIST TESTS
# ============================================================
@router.get("", response_model=PaginationResponse[TeacherTestListResponse])
def list_tests(
    params: CommonQueryParams = Depends(),
    class_id: Optional[UUID] = None,
    status: Optional[str] = None,
    skill: Optional[str] = None,
    search: Optional[str] = None,
    test_type: Optional[str] = None,
    kind: Optional[str] = Query(None, description="class | practice"),
    scope: str = Query("mine", description="mine | all (áp dụng cho Teacher/TA)"),
    sort_by: str = Query("created_at"),
    sort_order: str = Query("desc"),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user)
):
    if current_user.role not in (
        UserRole.TEACHER,
        UserRole.TA,
        UserRole.OFFICE_ADMIN,
        UserRole.CENTER_ADMIN,
        UserRole.SYSTEM_ADMIN,
    ):
        raise APIException(status_code=403, code="FORBIDDEN", message="Not authorized")

    scope_user_id: Optional[UUID] = None
    managed_class_ids: Optional[List[UUID]] = None
    viewer_id: Optional[UUID] = None
    viewer_is_staff_limited = False
    viewer_managed_class_ids: Optional[List[UUID]] = None

    if current_user.role in (UserRole.TEACHER, UserRole.TA):
        managed = _get_managed_class_ids(db, current_user.id)
        viewer_id = current_user.id
        viewer_is_staff_limited = True
        viewer_managed_class_ids = managed
        if scope == "mine":
            scope_user_id = current_user.id
            managed_class_ids = managed

    return test_service.list_tests(
        db=db,
        skip=params.skip,
        limit=params.limit,
        class_id=class_id,
        status=status,
        skill=skill,
        search=search,
        test_type=test_type,
        kind=kind,
        scope_user_id=scope_user_id,
        managed_class_ids=managed_class_ids,
        sort_by=sort_by,
        sort_order=sort_order,
        viewer_id=viewer_id,
        viewer_is_staff_limited=viewer_is_staff_limited,
        viewer_managed_class_ids=viewer_managed_class_ids,
    )
@router.get("/public", response_model=PaginationResponse[StudentTestListResponse])
def list_tests_public(
    params: CommonQueryParams = Depends(),
    skill: Optional[str] = None,
    db: Session = Depends(get_db)
):
    return test_service.list_tests_for_guest(
        db=db,
        skill=skill,
        skip=params.skip,
        limit=params.limit
    )

@router.get("/student", response_model=PaginationResponse[StudentTestListResponse])
def list_tests_student(
    params: CommonQueryParams = Depends(),
    class_id: Optional[UUID] = None,
    skill: Optional[str] = None,
    # Tags filter (Writing Task 1/2 chart type, essay type, topic...)
    tags_task_type: Optional[str] = None,   # e.g. writing_task_1 | writing_task_2
    tags_chart_type: Optional[str] = None,  # e.g. bar_chart | line_graph | pie_chart
    tags_essay_type: Optional[str] = None,  # e.g. agree_disagree | discussion | adv_disadv
    tags_topic: Optional[str] = None,       # e.g. environment | technology
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user)
):
    # Build tags dict — chỉ truyền các key có giá trị
    tags = {}
    if tags_task_type:
        tags["task_type"] = tags_task_type
    if tags_chart_type:
        tags["chart_type"] = tags_chart_type
    if tags_essay_type:
        tags["essay_type"] = tags_essay_type
    if tags_topic:
        tags["topics"] = tags_topic  # QuestionBank.tags["topics"] là array, dùng contains khớp 1 phần tử

    return test_service.list_tests_for_student(
        db=db,
        student_id=current_user.id,
        class_id=class_id,
        skill=skill,
        tags=tags if tags else None,
        skip=params.skip,
        limit=params.limit
    )

# ============================================================
# SPEAKING RANDOM PART 1
# ============================================================
@router.get("/speaking/random-part1", response_model=ApiResponse[SpeakingPart1Response])
def get_random_speaking_part1(
    num_topics: int = Query(3, ge=1, le=10, description="Số topics cần lấy ngẫu nhiên"),
    questions_per_topic: int = Query(4, ge=1, le=5, description="Số câu hỏi mỗi topic (1-5)"),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """
    **Lấy ngẫu nhiên câu hỏi Speaking Part 1 theo topic.**

    - Lấy ngẫu nhiên `num_topics` topics từ Question Bank.
    - Mỗi topic sẽ có `questions_per_topic` câu hỏi.
    - Kết quả **không persist vào DB** — mỗi lần gọi trả về bộ câu hỏi khác nhau.
    - Dùng cho chế độ luyện tập tự do (không tính điểm chính thức).
    """
    data = speaking_random_service.get_random_part1(
        db=db,
        num_topics=num_topics,
        questions_per_topic=questions_per_topic,
    )
    return ApiResponse(data=data)


# ============================================================
# TEACHER AI EXPLANATION HELPER
# ============================================================
@router.post(
    "/ai/generate-explanation",
    response_model=ApiResponse[DetailedQuestionExplanationResponse],
)
async def generate_teacher_question_explanation(
    payload: TeacherGenerateExplanationRequest,
    current_user=Depends(get_current_user),
):
    if current_user.role not in (
        UserRole.TEACHER,
        UserRole.TA,
        UserRole.CENTER_ADMIN,
        UserRole.SYSTEM_ADMIN,
    ):
        raise APIException(status_code=403, code="FORBIDDEN", message="Not authorized")

    data = await test_service.generate_question_explanation(payload)
    return ApiResponse(data=data)


@router.post(
    "/ai/import-from-file",
    response_model=ApiResponse[dict],
)
async def import_test_from_file(
    file: UploadFile = File(...),
    skill_hint: Optional[str] = Form(None),
    auto_explanations: bool = Form(True),
    current_user=Depends(get_current_user),
):
    """AI Agent trích xuất đề thi từ PDF / DOCX / TXT / ảnh sang JSON bản nháp TestBuilder."""
    if current_user.role not in (
        UserRole.TEACHER,
        UserRole.TA,
        UserRole.CENTER_ADMIN,
        UserRole.SYSTEM_ADMIN,
    ):
        raise APIException(status_code=403, code="FORBIDDEN", message="Not authorized")

    from app.services.test.exam_ingestion_agent import extract_test_from_file

    data = await extract_test_from_file(
        file=file,
        skill_hint=skill_hint,
        auto_explanations=auto_explanations,
    )
    return ApiResponse(data=data, message="Đã trích xuất đề thi từ file thành công.")


@router.post(
    "/ai/suggest-answers",
    response_model=ApiResponse[dict],
)
async def suggest_test_answers(
    payload: dict,
    current_user=Depends(get_current_user),
):
    """AI suy luận đáp án đúng kèm độ tin cậy & dẫn chứng cho 1 câu hoặc cả nhóm."""
    if current_user.role not in (
        UserRole.TEACHER,
        UserRole.TA,
        UserRole.CENTER_ADMIN,
        UserRole.SYSTEM_ADMIN,
    ):
        raise APIException(status_code=403, code="FORBIDDEN", message="Not authorized")

    from app.services.test.exam_ingestion_agent import suggest_answers_for_questions

    questions = payload.get("questions") or []
    if not isinstance(questions, list) or not questions:
        raise APIException(
            status_code=400,
            code="EMPTY_QUESTIONS",
            message="Cần ít nhất 1 câu hỏi để AI gợi ý đáp án.",
        )

    suggestions = await suggest_answers_for_questions(
        questions=questions,
        passage_title=payload.get("passage_title"),
        passage_content=payload.get("passage_content"),
        group_instructions=payload.get("group_instructions"),
        group_options=payload.get("group_options"),
    )
    return ApiResponse(
        data={"suggestions": suggestions},
        message="Đã tạo gợi ý đáp án bằng AI.",
    )


@router.get(
    "/grading-queue",
    response_model=ApiResponse[dict],
)
def get_grading_queue(
    status: str = Query("all", description="all | submitted | graded"),
    class_id: Optional[UUID] = Query(None),
    test_id: Optional[UUID] = Query(None),
    search: Optional[str] = Query(None),
    include_auto_graded: bool = Query(
        False,
        description="Include auto-graded class attempts (Reading/Listening)",
    ),
    sort_by: str = Query(
        "submitted_at",
        description="submitted_at | score | student_name | test_title | status",
    ),
    sort_order: str = Query("asc", description="asc | desc"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """Hàng đợi chấm bài tập trung cho Giáo viên / TA / Admin."""
    if current_user.role not in (
        UserRole.TEACHER,
        UserRole.TA,
        UserRole.CENTER_ADMIN,
        UserRole.SYSTEM_ADMIN,
    ):
        raise APIException(status_code=403, code="FORBIDDEN", message="Not authorized")

    from sqlalchemy import and_, case, func, or_
    from app.models.academic import Class
    from app.models.test import AttemptStatus, Test, TestAttempt
    from app.models.user import User

    scope_query = (
        db.query(TestAttempt, Test, User, Class.name.label("class_name"))
        .join(Test, Test.id == TestAttempt.test_id)
        .join(User, User.id == TestAttempt.student_id)
        .outerjoin(Class, Class.id == Test.class_id)
        .filter(
            TestAttempt.deleted_at.is_(None),
            Test.deleted_at.is_(None),
            Test.class_id.isnot(None),
            TestAttempt.status.in_([AttemptStatus.SUBMITTED, AttemptStatus.GRADED]),
        )
    )

    if not include_auto_graded:
        scope_query = scope_query.filter(
            or_(
                TestAttempt.status == AttemptStatus.SUBMITTED,
                and_(
                    TestAttempt.status == AttemptStatus.GRADED,
                    TestAttempt.graded_by.isnot(None),
                ),
            )
        )

    if current_user.role in (UserRole.TEACHER, UserRole.TA):
        managed_class_ids = _get_managed_class_ids(db, current_user.id)
        if managed_class_ids:
            scope_query = scope_query.filter(
                or_(Test.created_by == current_user.id, Test.class_id.in_(managed_class_ids))
            )
        else:
            scope_query = scope_query.filter(Test.created_by == current_user.id)

    # Collect filter options from scope before applying class/test/search filters
    class_rows = (
        scope_query.with_entities(Class.id, Class.name)
        .filter(Class.id.isnot(None))
        .distinct()
        .order_by(Class.name.asc())
        .all()
    )
    test_rows = (
        scope_query.with_entities(Test.id, Test.title, Test.class_id)
        .distinct()
        .order_by(Test.title.asc())
        .all()
    )
    filter_options = {
        "classes": [{"id": str(cid), "name": cname} for cid, cname in class_rows],
        "tests": [
            {
                "id": str(tid),
                "title": ttitle,
                "class_id": str(tcid) if tcid else None,
            }
            for tid, ttitle, tcid in test_rows
        ],
    }

    base_query = scope_query
    if class_id:
        base_query = base_query.filter(Test.class_id == class_id)
    if test_id:
        base_query = base_query.filter(Test.id == test_id)
    if search and search.strip():
        kw = f"%{search.strip()}%"
        base_query = base_query.filter(
            or_(
                Test.title.ilike(kw),
                User.first_name.ilike(kw),
                User.last_name.ilike(kw),
                User.email.ilike(kw),
            )
        )

    pending_count = base_query.filter(TestAttempt.status == AttemptStatus.SUBMITTED).count()
    graded_count = base_query.filter(TestAttempt.status == AttemptStatus.GRADED).count()
    total_all = pending_count + graded_count

    filtered_query = base_query
    if status == "submitted":
        filtered_query = filtered_query.filter(TestAttempt.status == AttemptStatus.SUBMITTED)
    elif status == "graded":
        filtered_query = filtered_query.filter(TestAttempt.status == AttemptStatus.GRADED)

    is_desc = sort_order.lower() == "desc"
    status_rank = case((TestAttempt.status == AttemptStatus.SUBMITTED, 0), else_=1)
    effective_score = func.coalesce(TestAttempt.band_score, TestAttempt.total_score)

    if sort_by == "score":
        order_clauses = [
            effective_score.desc().nullslast()
            if is_desc
            else effective_score.asc().nullslast(),
            TestAttempt.submitted_at.asc().nullslast(),
        ]
    elif sort_by == "student_name":
        order_clauses = [
            User.first_name.desc().nullslast()
            if is_desc
            else User.first_name.asc().nullslast(),
            User.last_name.desc().nullslast()
            if is_desc
            else User.last_name.asc().nullslast(),
        ]
    elif sort_by == "test_title":
        order_clauses = [
            Test.title.desc().nullslast()
            if is_desc
            else Test.title.asc().nullslast(),
            TestAttempt.submitted_at.asc().nullslast(),
        ]
    elif sort_by == "status":
        order_clauses = [
            status_rank.desc() if is_desc else status_rank.asc(),
            TestAttempt.submitted_at.asc().nullslast(),
        ]
    else:  # submitted_at (default)
        order_clauses = [
            TestAttempt.submitted_at.desc().nullslast()
            if is_desc
            else TestAttempt.submitted_at.asc().nullslast(),
        ]

    filtered_total = filtered_query.count()
    rows = (
        filtered_query.order_by(*order_clauses)
        .offset((page - 1) * limit)
        .limit(limit)
        .all()
    )

    items = []
    for att, test_obj, student, class_name in rows:
        score_val = (
            float(att.band_score)
            if att.band_score is not None
            else (float(att.total_score) if att.total_score is not None else None)
        )
        items.append(
            {
                "attempt_id": str(att.id),
                "test_id": str(test_obj.id),
                "test_title": test_obj.title,
                "class_id": str(test_obj.class_id) if test_obj.class_id else None,
                "class_name": class_name,
                "student_id": str(student.id),
                "student_name": student.full_name,
                "student_email": student.email,
                "status": att.status.value if hasattr(att.status, "value") else str(att.status),
                "grading_mode": (
                    "pending"
                    if att.status == AttemptStatus.SUBMITTED
                    else ("manual" if att.graded_by is not None else "auto")
                ),
                "score": score_val,
                "started_at": att.started_at.isoformat() if att.started_at else None,
                "submitted_at": att.submitted_at.isoformat() if att.submitted_at else None,
                "graded_at": att.graded_at.isoformat() if getattr(att, "graded_at", None) else None,
            }
        )

    return ApiResponse(
        data={
            "summary": {
                "total": total_all,
                "pending_count": pending_count,
                "graded_count": graded_count,
            },
            "items": items,
            "total": filtered_total,
            "page": page,
            "limit": limit,
            "filter_options": filter_options,
        }
    )


@router.get(
    "/manage/overview",
    response_model=ApiResponse[dict],
)
def get_manage_overview(
    scope: str = Query("mine", description="mine | all (áp dụng cho Teacher/TA)"),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """Dashboard KPI tổng hợp cho trang quản lý đề thi (Teacher/TA/Admin)."""
    if current_user.role not in (
        UserRole.TEACHER,
        UserRole.TA,
        UserRole.OFFICE_ADMIN,
        UserRole.CENTER_ADMIN,
        UserRole.SYSTEM_ADMIN,
    ):
        raise APIException(status_code=403, code="FORBIDDEN", message="Not authorized")

    scope_user_id: Optional[UUID] = None
    managed_class_ids: Optional[List[UUID]] = None
    if current_user.role in (UserRole.TEACHER, UserRole.TA) and scope == "mine":
        scope_user_id = current_user.id
        managed_class_ids = _get_managed_class_ids(db, current_user.id)

    data = test_service.get_manage_overview(
        db=db,
        scope_user_id=scope_user_id,
        managed_class_ids=managed_class_ids,
    )
    return ApiResponse(data=data)


# ============================================================
# CREATE / UPDATE / DELETE / PUBLISH
# ============================================================
@router.post("/create", response_model=ApiResponse[TeacherTestDetailResponse])
async def create_test(
    background_tasks: BackgroundTasks,
    test_data_str: str = Form(..., description="JSON string of TestCreate schema"),
    files: List[UploadFile] = File(None),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user)
):
    if current_user.role not in (UserRole.TEACHER, UserRole.CENTER_ADMIN):
        raise APIException(status_code=403, code="FORBIDDEN", message="Not authorized")
    
    try:
        test_data_dict = json.loads(test_data_str)
        data = TestCreate(**test_data_dict)
    except (json.JSONDecodeError, ValidationError) as e:
        raise APIException(status_code=422, code="VALIDATION_ERROR", message=f"Invalid test data format: {str(e)}")

    test = await test_service.create_test(
        db=db,
        data=data,
        files=files,
        created_by=current_user.id
    )
    background_tasks.add_task(test_service.pregenerate_missing_explanations_for_test, test.id)
    return ApiResponse(data=test_service.get_test_for_teacher(db, test.id))

@router.patch("/{test_id}", response_model=ApiResponse[TeacherTestDetailResponse])
async def update_test(
    test_id: UUID,
    background_tasks: BackgroundTasks,
    test_data_str: str = Form(...),
    files: list[UploadFile] | None = File(None),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user)
):
    if current_user.role not in (UserRole.TEACHER, UserRole.CENTER_ADMIN, UserRole.SYSTEM_ADMIN):
        raise APIException(status_code=403, code="FORBIDDEN", message="Not authorized")

    try:
        payload_dict = json.loads(test_data_str)
        payload = TestUpdate(**payload_dict)
    except Exception as e:
        raise APIException(status_code=400, code="BAD_REQUEST", message=f"Invalid test data: {e}")

    updated_test = await test_service.update_test(
        db=db,
        test_id=test_id,
        payload=payload,
        user_id=current_user.id,
        files=files
    )
    if payload.sections is not None:
        background_tasks.add_task(test_service.pregenerate_missing_explanations_for_test, updated_test.id)
    return ApiResponse(data=test_service.get_test_for_teacher(db, updated_test.id))

@router.post("/{test_id}/publish", response_model=ApiResponse[TeacherTestDetailResponse])
def publish_test(
    test_id: UUID,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user)
):
    if current_user.role not in (UserRole.TEACHER, UserRole.CENTER_ADMIN, UserRole.SYSTEM_ADMIN):
        raise APIException(status_code=403, code="FORBIDDEN", message="Not authorized")

    published_test = test_service.publish_test(db=db, test_id=test_id, user_id=current_user.id)
    return ApiResponse(data=test_service.get_test_for_teacher(db, published_test.id))

@router.delete("/{test_id}", response_model=ApiResponse[bool])
def delete_test(
    test_id: UUID,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user)
):
    if current_user.role not in (UserRole.TEACHER, UserRole.CENTER_ADMIN, UserRole.SYSTEM_ADMIN):
        raise APIException(status_code=403, code="FORBIDDEN", message="Not authorized")

    result = test_service.delete_test(db, test_id, current_user.id)
    return ApiResponse(data=result)

# ============================================================
# DICTATION MODE
# ============================================================
@router.get("/{test_id}/dictation-segments", response_model=ApiResponse[DictationResponse])
def get_dictation_segments(
    test_id: UUID,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """
    **Lấy toàn bộ segments cho chế độ Dictation (Listening).**

    - Chỉ hoạt động với các test có section **Listening**.
    - Mỗi Part của section sẽ trả về: `audio_url` + danh sách câu/đoạn (`segments`).
    - `start_ms` / `end_ms` có giá trị nếu audio đã được xử lý kèm SRT/VTT, \
      ngược lại là `null` (frontend tự quản lý timer).
    - Học viên (Student, Guest) đều có thể truy cập.
    """
    data = dictation_service.get_dictation_segments(db=db, test_id=test_id)
    return ApiResponse(data=data)


# ============================================================
# STUDENT VIEW & ATTEMPTS
# ============================================================
@router.get("/public/{test_id}", response_model=ApiResponse[TestDetailResponse])
def get_public_test_guest(
    test_id: UUID,
    db: Session = Depends(get_db),
):
    """Lấy chi tiết đề thi công khai cho Guest (không cần đăng nhập)."""
    data = test_service.get_public_test_for_guest(db, test_id)
    return ApiResponse(data=data)


@router.get("/{test_id}", response_model=ApiResponse[TestDetailResponse])
def get_test_student(
    test_id: UUID,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user)
):
    data = test_service.get_test_for_student(db, test_id)
    return ApiResponse(data=data)

@router.get("/admin/{test_id}", response_model=ApiResponse[TeacherTestDetailResponse])
def get_test_teacher(
    test_id: UUID,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user)
):
    if current_user.role not in (UserRole.TEACHER, UserRole.OFFICE_ADMIN, UserRole.CENTER_ADMIN, UserRole.SYSTEM_ADMIN):
        raise APIException(status_code=403, code="FORBIDDEN", message="Not authorized")

    data = test_service.get_test_for_teacher(db, test_id)
    return ApiResponse(data=data)

@router.post("/{test_id}/start", response_model=ApiResponse[StartAttemptResponse])
def start_test_attempt(
    test_id: UUID,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user)
):
    return ApiResponse(data=attempt_service.start_attempt(db=db, test_id=test_id, student_id=current_user.id))

@router.post("/attempts/{attempt_id}/submit", response_model=ApiResponse[SubmitAttemptResponse])
async def submit_test_attempt(
    attempt_id: UUID,
    payload: SubmitAttemptRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user)
):
    result = await attempt_service.submit_attempt(db=db, attempt_id=attempt_id, data=payload, user_id=current_user.id)
    background_tasks.add_task(collect_test_mistakes, attempt_id, current_user.id)
    try:
        from app.models.streak import StreakActivityType
        from app.services.streak import streak_service
        streak_service.record_activity(
            db=db,
            user_id=current_user.id,
            activity_type=StreakActivityType.EXAM,
            ref_id=str(attempt_id),
            xp=25,
        )
    except Exception:
        pass
    return ApiResponse(data=result)

@router.post("/{test_id}/guest-start", response_model=ApiResponse[StartAttemptResponse])
def start_guest_test_attempt(
    test_id: UUID,
    guest_session_id: str = Query(..., description="Unique session ID from localStorage"),
    db: Session = Depends(get_db)
):
    """Bắt đầu làm bài thi cho Guest (không cần login)."""
    return ApiResponse(data=attempt_service.start_guest_attempt(db=db, test_id=test_id, guest_session_id=guest_session_id))

@router.post("/attempts/guest/{attempt_id}/submit", response_model=ApiResponse[GuestSubmitAttemptResponse])
async def submit_guest_test_attempt(
    request: Request,
    attempt_id: UUID,
    payload: SubmitAttemptRequest,
    guest_session_id: str = Query(..., description="Guest Session ID stored in client localStorage"),
    db: Session = Depends(get_db),
):
    ip_address = request.client.host if request.client else "unknown"
    result = await attempt_service.submit_guest_attempt(
        db=db, 
        attempt_id=attempt_id, 
        data=payload, 
        guest_session_id=guest_session_id,
        ip_address=ip_address
    )
    return ApiResponse(data=result)

@router.get("/attempts/guest/active", response_model=ApiResponse[Optional[TestAttemptHistoryResponse]])
def get_active_guest_attempt(
    guest_session_id: str = Query(..., description="Unique session ID from localStorage"),
    db: Session = Depends(get_db)
):
    """Lấy lượt thi đang làm (IN_PROGRESS) gần nhất của Guest."""
    result = attempt_service.get_active_guest_attempt(db=db, guest_session_id=guest_session_id)
    return ApiResponse(data=result)

@router.get("/attempts/guest/history", response_model=ApiResponse[List[dict]])
def get_guest_attempts_history(
    guest_session_id: str = Query(..., description="Unique session ID from localStorage"),
    limit: int = Query(20, ge=1, le=50),
    db: Session = Depends(get_db),
):
    """Lấy danh sách lịch sử làm bài của Guest theo guest_session_id."""
    result = attempt_service.list_guest_attempts_history(
        db=db,
        guest_session_id=guest_session_id,
        limit=limit,
    )
    return ApiResponse(data=result)

@router.post("/attempts/guest/{attempt_id}/cancel", response_model=ApiResponse[dict])
def cancel_guest_attempt(
    attempt_id: UUID,
    guest_session_id: str = Query(..., description="Unique session ID from localStorage"),
    db: Session = Depends(get_db)
):
    """Hủy lượt thi đang làm (IN_PROGRESS) của Guest để bắt đầu bài khác."""
    result = attempt_service.cancel_guest_attempt(db=db, attempt_id=attempt_id, guest_session_id=guest_session_id)
    return ApiResponse(data=result)

@router.get("/attempts/guest/{attempt_id}", response_model=ApiResponse[GuestSubmitAttemptResponse])
def get_guest_test_attempt(
    attempt_id: UUID,
    guest_session_id: str = Query(..., description="Unique session ID from localStorage"),
    db: Session = Depends(get_db)
):
    """Xem điểm tổng bài thi cho Guest."""
    result = attempt_service.get_guest_attempt_summary(db=db, attempt_id=attempt_id, guest_session_id=guest_session_id)
    return ApiResponse(data=result)


# ============================================================
# SPEAKING PROCESS
# ============================================================
@router.post("/attempts/{attempt_id}/speaking/upload/{question_id}", response_model=ApiResponse[PreUploadResponse])
async def pre_upload_speaking_audio(
    attempt_id: UUID,
    question_id: UUID,
    audio: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user = Depends(get_current_user)
):
    try:
        file_meta = await upload_and_save_metadata(
            db=db,
            uploaded_file=audio,
            user_id=current_user.id,
            upload_type_value=UploadType.AUDIO.value,
            access_level_value=AccessLevel.PRIVATE.value
        )
    except Exception as e:
        raise APIException(status_code=500, code="UPLOAD_FAILED", message=f"Failed to upload file: {str(e)}")
    
    result = await speaking_service.pre_upload_audio(
        db=db, attempt_id=attempt_id, question_id=question_id, file_meta=file_meta, user_id=current_user.id
    )
    return ApiResponse(data=result)

@router.post("/attempts/{attempt_id}/speaking/batch-submit", response_model=ApiResponse[BatchSubmitSpeakingResponse])
async def batch_submit_speaking(
    attempt_id: UUID,
    request: BatchSubmitSpeakingRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user = Depends(get_current_user)
):
    result = await speaking_service.batch_submit_speaking(
        db=db,
        attempt_id=attempt_id,
        request=request,
        user_id=current_user.id,
        background_tasks=background_tasks
    )
    try:
        from app.models.streak import StreakActivityType
        from app.services.streak import streak_service
        streak_service.record_activity(
            db=db,
            user_id=current_user.id,
            activity_type=StreakActivityType.EXAM,
            ref_id=str(attempt_id),
            xp=25,
        )
    except Exception:
        pass
    return ApiResponse(data=result)

@router.get("/attempts/my-history", response_model=ApiResponse[List[TestAttemptHistoryResponse]])
def get_student_attempts_history(
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user)
):
    attempts = attempt_service.list_student_attempts_history(
        db=db,
        student_id=current_user.id
    )
    return ApiResponse(data=attempts)

@router.post("/attempts/{attempt_id}/cancel", response_model=ApiResponse[dict])
def cancel_test_attempt(
    attempt_id: UUID,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user)
):
    """Hủy một lượt thi đang ở trạng thái in_progress của học viên."""
    result = attempt_service.cancel_attempt(
        db=db,
        attempt_id=attempt_id,
        user_id=current_user.id,
    )
    return ApiResponse(data=result)

@router.get("/{test_id}/my-attempts", response_model=ApiResponse[List[TestAttemptSummaryResponse]])
def list_my_attempts(
    test_id: UUID,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user)
):
    attempts = attempt_service.list_my_attempts(
        db=db,
        test_id=test_id,
        student_id=current_user.id
    )
    return ApiResponse(data=attempts)

@router.get("/{test_id}/attempts", response_model=PaginationResponse[TestAttemptSummaryResponse])
def list_test_attempts_for_teacher(
    test_id: UUID,
    params: CommonQueryParams = Depends(),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user)
):
    if current_user.role not in (UserRole.TEACHER, UserRole.CENTER_ADMIN, UserRole.SYSTEM_ADMIN):
        raise APIException(status_code=403, code="FORBIDDEN", message="Not authorized")

    return attempt_service.list_attempts_for_teacher(
        db=db,
        test_id=test_id,
        user_id=current_user.id,
        user_role=current_user.role,
        skip=params.skip,
        limit=params.limit
    )

# ============================================================
# ATTEMPT DETAIL & GRADING
# ============================================================
@router.get("/attempts/{attempt_id}", response_model=ApiResponse[TestAttemptDetailResponse])
def get_attempt_detail(
    attempt_id: UUID,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user)
):
    return ApiResponse(
        data=attempt_service.get_attempt_detail(
            db=db,
            attempt_id=attempt_id,
            user_id=current_user.id,
            viewer_role=current_user.role,
        )
    )


@router.post(
    "/attempts/{attempt_id}/questions/{question_id}/explain",
    response_model=ApiResponse[DetailedQuestionExplanationResponse],
)
async def explain_attempt_question(
    attempt_id: UUID,
    question_id: UUID,
    force_refresh: bool = Query(False, description="Bỏ qua cache để phân tích lại bằng AI"),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    data = await attempt_service.explain_attempt_question(
        db=db,
        attempt_id=attempt_id,
        question_id=question_id,
        user_id=current_user.id,
        user_role=current_user.role,
        force_refresh=force_refresh,
    )
    return ApiResponse(data=data)

@router.get("/attempts/{attempt_id}/teacher", response_model=ApiResponse[TestAttemptDetailResponse])
def teacher_view_attempt(
    attempt_id: UUID,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user)
):
    if current_user.role not in (UserRole.TEACHER, UserRole.CENTER_ADMIN):
        raise APIException(status_code=403, code="FORBIDDEN", message="Not authorized")

    return ApiResponse(data=attempt_service.get_attempt_detail_for_teacher(db=db, attempt_id=attempt_id))

@router.post("/attempts/{attempt_id}/grade", response_model=ApiResponse[TestAttemptDetailResponse])
async def grade_attempt(
    attempt_id: UUID,
    payload: GradeAttemptRequest,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user)
):
    if current_user.role not in (UserRole.TEACHER, UserRole.CENTER_ADMIN):
        raise APIException(status_code=403, code="FORBIDDEN", message="Not authorized")

    result = await attempt_service.grade_attempt(
        db=db, attempt_id=attempt_id, teacher_id=current_user.id, data=payload
    )
    return ApiResponse(data=result)
