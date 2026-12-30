from fastapi import APIRouter, Depends, UploadFile, File, Form, BackgroundTasks, Query, Request
from sqlalchemy.orm import Session
from typing import List, Optional
from uuid import UUID
import json
from pydantic import ValidationError

from app.core.database import get_db
from app.core.rate_limit import exam_ai_helper_limiter, exam_ai_import_limiter
from app.dependencies import get_current_active_user, CommonQueryParams
from app.models.test import DifficultyLevel
from app.models.user import UserRole
from app.models.file_upload import UploadType, AccessLevel
from app.repositories.test_repository import test_repository

from app.core.route import ResponseWrapperRoute
from app.schemas.base_schema import ApiResponse, PaginationResponse
from app.core.exceptions import APIException # Đã cập nhật path core.exceptions

from app.schemas.test.test_create import (
    TestCreate,
    TestUpdate,
    TestDifficultyUpdateRequest,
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
    TestAttemptHistoryResponse,
    AttemptGradingStatusResponse,
)

from app.services.test.test import test_service
from app.services.test.test_attempt_service import attempt_service
from app.services.self_study.self_study_tasks import collect_test_mistakes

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
    return test_repository.get_managed_class_ids(db, user_id)


# ============================================================
# LIST TESTS
# ============================================================
@router.get("", response_model=PaginationResponse[TeacherTestListResponse])
def list_tests(
    params: CommonQueryParams = Depends(),
    class_id: Optional[UUID] = None,
    status: Optional[str] = None,
    skill: Optional[str] = None,
    difficulty: Optional[DifficultyLevel] = None,
    search: Optional[str] = None,
    test_type: Optional[str] = None,
    kind: Optional[str] = Query(None, description="class | practice"),
    scope: str = Query("mine", description="mine | all (áp dụng cho Teacher/TA)"),
    sort_by: str = Query("created_at"),
    sort_order: str = Query("desc"),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user)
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
        difficulty=difficulty,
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
    difficulty: Optional[DifficultyLevel] = None,
    db: Session = Depends(get_db)
):
    from app.core.cache import cache_get_json, cache_set_json

    diff_key = difficulty.value if difficulty else "all"
    cache_key = f"cache:tests:public:{skill or 'all'}:{diff_key}:{params.skip}:{params.limit}"
    cached = cache_get_json(cache_key)
    if cached is not None:
        return PaginationResponse[StudentTestListResponse].model_validate(cached)

    res = test_service.list_tests_for_guest(
        db=db,
        skill=skill,
        difficulty=difficulty,
        skip=params.skip,
        limit=params.limit
    )
    if hasattr(res, "model_dump"):
        cache_set_json(cache_key, res.model_dump(mode="json"), ttl_seconds=60)
    elif isinstance(res, dict):
        cache_set_json(cache_key, res, ttl_seconds=60)
    return res

@router.get("/student", response_model=PaginationResponse[StudentTestListResponse])
def list_tests_student(
    params: CommonQueryParams = Depends(),
    class_id: Optional[UUID] = None,
    skill: Optional[str] = None,
    difficulty: Optional[DifficultyLevel] = None,
    # Tags filter (Writing Task 1/2 chart type, essay type, topic...)
    tags_task_type: Optional[str] = None,   # e.g. writing_task_1 | writing_task_2
    tags_chart_type: Optional[str] = None,  # e.g. bar_chart | line_graph | pie_chart
    tags_essay_type: Optional[str] = None,  # e.g. agree_disagree | discussion | adv_disadv
    tags_topic: Optional[str] = None,       # e.g. environment | technology
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user)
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
        difficulty=difficulty,
        tags=tags if tags else None,
        skip=params.skip,
        limit=params.limit,
        user_role=current_user.role,
    )

# ============================================================
# SPEAKING RANDOM PART 1
# ============================================================
@router.get("/speaking/random-part1", response_model=ApiResponse[SpeakingPart1Response])
def get_random_speaking_part1(
    num_topics: int = Query(3, ge=1, le=10, description="Số topics cần lấy ngẫu nhiên"),
    questions_per_topic: int = Query(4, ge=1, le=5, description="Số câu hỏi mỗi topic (1-5)"),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user),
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
    dependencies=[Depends(exam_ai_helper_limiter)],
)
async def generate_teacher_question_explanation(
    payload: TeacherGenerateExplanationRequest,
    current_user=Depends(get_current_active_user),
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
    "/ai/transcribe-audio",
    response_model=ApiResponse[dict],
    dependencies=[Depends(exam_ai_import_limiter)],
)
async def transcribe_listening_audio_endpoint(
    audio: Optional[UploadFile] = File(None),
    audio_url: Optional[str] = Form(None),
    current_user=Depends(get_current_active_user),
):
    """Tạo transcript nguyên văn từ file audio hoặc URL cho phần IELTS Listening."""
    if current_user.role not in (
        UserRole.TEACHER,
        UserRole.TA,
        UserRole.CENTER_ADMIN,
        UserRole.SYSTEM_ADMIN,
    ):
        raise APIException(status_code=403, code="FORBIDDEN", message="Not authorized")

    from app.services.test.listening_transcript_service import transcribe_listening_audio

    audio_bytes: Optional[bytes] = None
    filename: Optional[str] = None
    content_type: Optional[str] = None
    if audio is not None:
        audio_bytes = await audio.read()
        filename = audio.filename
        content_type = audio.content_type

    data = await transcribe_listening_audio(
        audio_bytes=audio_bytes,
        filename=filename,
        content_type=content_type,
        audio_url=audio_url,
    )
    return ApiResponse(data=data, message="Đã tạo transcript từ audio thành công.")


@router.post(
    "/ai/generate-sample-answer",
    response_model=ApiResponse[dict],
    dependencies=[Depends(exam_ai_helper_limiter)],
)
async def generate_sample_answer_endpoint(
    payload: dict,
    current_user=Depends(get_current_active_user),
):
    """Tạo bài mẫu Band 8 (Writing Task 1/2 hoặc Speaking Part 1/2/3) kèm dàn ý & từ vựng."""
    if current_user.role not in (
        UserRole.TEACHER,
        UserRole.TA,
        UserRole.CENTER_ADMIN,
        UserRole.SYSTEM_ADMIN,
    ):
        raise APIException(status_code=403, code="FORBIDDEN", message="Not authorized")

    question_text = str(payload.get("question_text") or "").strip()
    question_type = str(payload.get("question_type") or "").strip()
    if not question_text or not question_type:
        raise APIException(
            status_code=400,
            code="VALIDATION_ERROR",
            message="Cần cung cấp question_type và question_text để tạo bài mẫu.",
        )

    from app.services.test.listening_transcript_service import generate_sample_answer

    data = await generate_sample_answer(
        question_type=question_type,
        question_text=question_text,
        prompt_text=payload.get("prompt_text"),
        image_url=payload.get("image_url"),
        target_band=float(payload.get("target_band") or 8.0),
    )
    return ApiResponse(data=data, message="Đã tạo bài mẫu tham khảo thành công.")


@router.post(
    "/ai/import-from-file",
    response_model=ApiResponse[dict],
    dependencies=[Depends(exam_ai_import_limiter)],
)
async def import_test_from_file(
    file: UploadFile = File(...),
    skill_hint: Optional[str] = Form(None),
    auto_explanations: bool = Form(True),
    current_user=Depends(get_current_active_user),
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
    "/ai/import-jobs",
    response_model=ApiResponse[dict],
    dependencies=[Depends(exam_ai_import_limiter)],
)
async def create_test_import_job(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    skill_hint: Optional[str] = Form(None),
    auto_explanations: bool = Form(True),
    auto_suggest_answers: bool = Form(True),
    current_user=Depends(get_current_active_user),
):
    """Tạo job bất đồng bộ trích xuất đề thi từ PDF/DOCX/ảnh kèm theo dõi tiến trình từng bước."""
    if current_user.role not in (
        UserRole.TEACHER,
        UserRole.TA,
        UserRole.CENTER_ADMIN,
        UserRole.SYSTEM_ADMIN,
    ):
        raise APIException(status_code=403, code="FORBIDDEN", message="Not authorized")

    import os
    from app.services.test.exam_ingestion_agent import (
        ALLOWED_EXTENSIONS,
        MAX_FILE_SIZE_BYTES,
        create_import_job,
        run_import_job,
    )

    file_name = (file.filename or "exam-import").strip()
    ext = os.path.splitext(file_name)[1].lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise APIException(
            status_code=400,
            code="UNSUPPORTED_FILE_TYPE",
            message=f"Định dạng '{ext}' chưa được hỗ trợ. Chỉ chấp nhận: PDF, DOCX, TXT, MD, PNG, JPG, WEBP.",
        )

    raw_bytes = await file.read()
    if not raw_bytes:
        raise APIException(status_code=400, code="EMPTY_FILE", message="File tải lên rỗng.")
    if len(raw_bytes) > MAX_FILE_SIZE_BYTES:
        raise APIException(
            status_code=400,
            code="FILE_TOO_LARGE",
            message="Kích thước file vượt quá giới hạn 15MB.",
        )

    snapshot = await create_import_job(
        owner_id=str(current_user.id),
        file_name=file_name,
        skill_hint=skill_hint,
        auto_explanations=auto_explanations,
        auto_suggest_answers=auto_suggest_answers,
    )
    background_tasks.add_task(
        run_import_job,
        job_id=snapshot["job_id"],
        raw_bytes=raw_bytes,
        file_name=file_name,
        skill_hint=skill_hint,
        auto_explanations=auto_explanations,
        auto_suggest_answers=auto_suggest_answers,
    )
    return ApiResponse(data=snapshot, message="Đã khởi tạo tiến trình phân tích đề thi.")


@router.get(
    "/ai/import-jobs/{job_id}",
    response_model=ApiResponse[dict],
)
async def get_test_import_job_status(
    job_id: str,
    current_user=Depends(get_current_active_user),
):
    """Polling tiến trình từng bước của job phân tích đề thi AI."""
    from app.services.test.exam_ingestion_agent import get_import_job

    job = await get_import_job(job_id)
    if not job:
        raise APIException(status_code=404, code="IMPORT_JOB_NOT_FOUND", message="Không tìm thấy tiến trình phân tích đề thi.")

    is_admin = current_user.role in (UserRole.CENTER_ADMIN, UserRole.SYSTEM_ADMIN)
    if not is_admin and str(job.get("owner_id")) != str(current_user.id):
        raise APIException(status_code=403, code="FORBIDDEN", message="Not authorized")

    return ApiResponse(data=job)


@router.post(
    "/ai/suggest-answers",
    response_model=ApiResponse[dict],
    dependencies=[Depends(exam_ai_helper_limiter)],
)
async def suggest_test_answers(
    payload: dict,
    current_user=Depends(get_current_active_user),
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
    current_user=Depends(get_current_active_user),
):
    """Hàng đợi chấm bài tập trung cho Giáo viên / TA / Admin."""
    if current_user.role not in (
        UserRole.TEACHER,
        UserRole.TA,
        UserRole.CENTER_ADMIN,
        UserRole.SYSTEM_ADMIN,
    ):
        raise APIException(status_code=403, code="FORBIDDEN", message="Not authorized")

    scope_user_id: Optional[UUID] = None
    managed_class_ids: Optional[List[UUID]] = None
    if current_user.role in (UserRole.TEACHER, UserRole.TA):
        scope_user_id = current_user.id
        managed_class_ids = _get_managed_class_ids(db, current_user.id)

    data = test_repository.get_grading_queue(
        db,
        status=status,
        class_id=class_id,
        test_id=test_id,
        search=search,
        include_auto_graded=include_auto_graded,
        sort_by=sort_by,
        sort_order=sort_order,
        page=page,
        limit=limit,
        scope_user_id=scope_user_id,
        managed_class_ids=managed_class_ids,
    )
    return ApiResponse(data=data)


@router.get(
    "/manage/overview",
    response_model=ApiResponse[dict],
)
def get_manage_overview(
    scope: str = Query("mine", description="mine | all (áp dụng cho Teacher/TA)"),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user),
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


@router.get(
    "/analytics/ai-teacher-calibration",
    response_model=ApiResponse[dict],
)
def get_ai_teacher_calibration_report(
    skill: Optional[str] = Query(None, description="writing | speaking"),
    test_id: Optional[UUID] = Query(None),
    class_id: Optional[UUID] = Query(None),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user),
):
    """Báo cáo thống kê độ lệch thực nghiệm AI vs. Giáo viên (MAE, RMSE, Bias, Within-0.5, Pearson r, QWK)."""
    if current_user.role not in (
        UserRole.TEACHER,
        UserRole.TA,
        UserRole.OFFICE_ADMIN,
        UserRole.CENTER_ADMIN,
        UserRole.SYSTEM_ADMIN,
    ):
        raise APIException(status_code=403, code="FORBIDDEN", message="Not authorized")

    from app.services.test.calibration_service import get_ai_teacher_calibration

    scope_user_id: Optional[UUID] = None
    managed_class_ids: Optional[List[UUID]] = None
    if current_user.role in (UserRole.TEACHER, UserRole.TA):
        scope_user_id = current_user.id
        managed_class_ids = _get_managed_class_ids(db, current_user.id)

    data = get_ai_teacher_calibration(
        db=db,
        skill=skill.lower().strip() if skill else None,
        test_id=test_id,
        class_id=class_id,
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
    current_user=Depends(get_current_active_user)
):
    if current_user.role not in (UserRole.TEACHER, UserRole.CENTER_ADMIN, UserRole.SYSTEM_ADMIN):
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
    current_user=Depends(get_current_active_user)
):
    if current_user.role not in (UserRole.TEACHER, UserRole.CENTER_ADMIN, UserRole.SYSTEM_ADMIN):
        raise APIException(status_code=403, code="FORBIDDEN", message="Not authorized")

    test_repository.assert_teacher_can_manage_test(
        db, test_service.get_test_by_id(db, test_id), current_user
    )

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

@router.patch("/{test_id}/difficulty", response_model=ApiResponse[dict])
def update_test_difficulty(
    test_id: UUID,
    payload: TestDifficultyUpdateRequest,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user),
):
    if current_user.role not in (UserRole.TEACHER, UserRole.CENTER_ADMIN, UserRole.SYSTEM_ADMIN):
        raise APIException(status_code=403, code="FORBIDDEN", message="Not authorized")

    test = test_service.get_test_by_id(db, test_id)
    test_repository.assert_teacher_can_manage_test(db, test, current_user)
    updated = test_service.update_test_difficulty(
        db=db,
        test_id=test_id,
        difficulty_level=payload.difficulty_level,
        target_band_min=payload.target_band_min,
        target_band_max=payload.target_band_max,
        difficulty_override=payload.difficulty_override,
        updated_by=current_user.id,
    )
    return ApiResponse(
        data={
            "id": str(updated.id),
            "difficulty_level": updated.difficulty_level.value if updated.difficulty_level else None,
            "difficulty_override": bool(updated.difficulty_override),
            "target_band_min": float(updated.target_band_min) if updated.target_band_min is not None else None,
            "target_band_max": float(updated.target_band_max) if updated.target_band_max is not None else None,
        },
        message="Đã cập nhật độ khó và Target Band của bài thi.",
    )


@router.post("/{test_id}/publish", response_model=ApiResponse[TeacherTestDetailResponse])
def publish_test(
    test_id: UUID,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user)
):
    if current_user.role not in (UserRole.TEACHER, UserRole.CENTER_ADMIN, UserRole.SYSTEM_ADMIN):
        raise APIException(status_code=403, code="FORBIDDEN", message="Not authorized")

    test_repository.assert_teacher_can_manage_test(
        db, test_service.get_test_by_id(db, test_id), current_user
    )

    published_test = test_service.publish_test(db=db, test_id=test_id, user_id=current_user.id)
    return ApiResponse(data=test_service.get_test_for_teacher(db, published_test.id))

@router.delete("/{test_id}", response_model=ApiResponse[bool])
def delete_test(
    test_id: UUID,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user)
):
    if current_user.role not in (UserRole.TEACHER, UserRole.CENTER_ADMIN, UserRole.SYSTEM_ADMIN):
        raise APIException(status_code=403, code="FORBIDDEN", message="Not authorized")

    test_repository.assert_teacher_can_manage_test(
        db, test_service.get_test_by_id(db, test_id), current_user
    )

    result = test_service.delete_test(db, test_id, current_user.id)
    return ApiResponse(data=result)

# ============================================================
# DICTATION MODE
# ============================================================
@router.get("/{test_id}/dictation-segments", response_model=ApiResponse[DictationResponse])
def get_dictation_segments(
    test_id: UUID,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user),
):
    """
    **Lấy toàn bộ segments cho chế độ Dictation (Listening).**

    - Chỉ hoạt động với các test có section **Listening**.
    - Mỗi Part của section sẽ trả về: `audio_url` + danh sách câu/đoạn (`segments`).
    - `start_ms` / `end_ms` có giá trị nếu audio đã được xử lý kèm SRT/VTT, \
      ngược lại là `null` (frontend tự quản lý timer).
    - Học viên (Student, Guest) đều có thể truy cập.
    """
    test = test_service.get_test_by_id(db, test_id)
    test_repository.assert_student_can_access_test(db, test, current_user, for_start=False)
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
    current_user=Depends(get_current_active_user)
):
    test = test_service.get_test_by_id(db, test_id)
    test_repository.assert_student_can_access_test(db, test, current_user, for_start=False)
    data = test_service.get_test_for_student(db, test_id)
    return ApiResponse(data=data)

@router.get("/admin/{test_id}", response_model=ApiResponse[TeacherTestDetailResponse])
def get_test_teacher(
    test_id: UUID,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user)
):
    if current_user.role not in (UserRole.TEACHER, UserRole.TA, UserRole.OFFICE_ADMIN, UserRole.CENTER_ADMIN, UserRole.SYSTEM_ADMIN):
        raise APIException(status_code=403, code="FORBIDDEN", message="Not authorized")

    test = test_service.get_test_by_id(db, test_id)
    test_repository.assert_teacher_can_view_test_admin(db, test, current_user)
    data = test_service.get_test_for_teacher(db, test_id)
    return ApiResponse(data=data)

@router.post("/{test_id}/start", response_model=ApiResponse[StartAttemptResponse])
def start_test_attempt(
    test_id: UUID,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user)
):
    return ApiResponse(
        data=attempt_service.start_attempt(
            db=db,
            test_id=test_id,
            student_id=current_user.id,
            user_role=current_user.role,
        )
    )

@router.post("/attempts/{attempt_id}/submit", response_model=ApiResponse[SubmitAttemptResponse])
async def submit_test_attempt(
    attempt_id: UUID,
    payload: SubmitAttemptRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user)
):
    result = await attempt_service.submit_attempt(
        db=db,
        attempt_id=attempt_id,
        data=payload,
        user_id=current_user.id,
        background_tasks=background_tasks,
    )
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
    current_user = Depends(get_current_active_user)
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
    current_user = Depends(get_current_active_user)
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
    current_user=Depends(get_current_active_user)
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
    current_user=Depends(get_current_active_user)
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
    current_user=Depends(get_current_active_user)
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
    current_user=Depends(get_current_active_user)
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
    current_user=Depends(get_current_active_user)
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
    dependencies=[Depends(exam_ai_helper_limiter)],
)
async def explain_attempt_question(
    attempt_id: UUID,
    question_id: UUID,
    force_refresh: bool = Query(False, description="Bỏ qua cache để phân tích lại bằng AI"),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user),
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

@router.get("/attempts/{attempt_id}/grading-status", response_model=ApiResponse[AttemptGradingStatusResponse])
def get_attempt_grading_status(
    attempt_id: UUID,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user),
):
    """Polling trạng thái chấm AI bất đồng bộ của lượt làm bài."""
    return ApiResponse(
        data=attempt_service.get_grading_status(
            db=db,
            attempt_id=attempt_id,
            user_id=current_user.id,
            user_role=current_user.role,
        )
    )


@router.post("/attempts/{attempt_id}/ai-grade/retry", response_model=ApiResponse[AttemptGradingStatusResponse])
async def retry_attempt_ai_grading(
    attempt_id: UUID,
    background_tasks: BackgroundTasks,
    force: bool = Query(False, description="Chấm lại cả các câu đã có điểm AI"),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user),
):
    """Kích hoạt chấm lại bằng AI cho các câu Writing/Speaking lỗi hoặc thiếu điểm AI."""
    return ApiResponse(
        data=await attempt_service.retry_ai_grading(
            db=db,
            attempt_id=attempt_id,
            user_id=current_user.id,
            user_role=current_user.role,
            background_tasks=background_tasks,
            force=force,
        ),
        message="Đã xếp hàng chấm lại bằng AI.",
    )


@router.get("/attempts/{attempt_id}/teacher", response_model=ApiResponse[TestAttemptDetailResponse])
def teacher_view_attempt(
    attempt_id: UUID,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user)
):
    if current_user.role not in (UserRole.TEACHER, UserRole.TA, UserRole.CENTER_ADMIN, UserRole.SYSTEM_ADMIN):
        raise APIException(status_code=403, code="FORBIDDEN", message="Not authorized")

    return ApiResponse(
        data=attempt_service.get_attempt_detail_for_teacher(
            db=db,
            attempt_id=attempt_id,
            viewer_id=current_user.id,
            viewer_role=current_user.role,
        )
    )

@router.post("/attempts/{attempt_id}/grade", response_model=ApiResponse[TestAttemptDetailResponse])
async def grade_attempt(
    attempt_id: UUID,
    payload: GradeAttemptRequest,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user)
):
    if current_user.role not in (UserRole.TEACHER, UserRole.TA, UserRole.CENTER_ADMIN, UserRole.SYSTEM_ADMIN):
        raise APIException(status_code=403, code="FORBIDDEN", message="Not authorized")

    result = await attempt_service.grade_attempt(
        db=db,
        attempt_id=attempt_id,
        teacher_id=current_user.id,
        data=payload,
        viewer_role=current_user.role,
    )
    return ApiResponse(data=result)
