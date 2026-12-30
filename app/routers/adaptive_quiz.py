"""Router: Adaptive Quiz (CAT & IRT)
Prefix: /api/v1/adaptive-quiz

Endpoints:
  /sessions                        POST  Start new CAT session (Student / Guest)
  /sessions                        GET   List user CAT sessions (Student / Guest)
  /sessions/{id}                   GET   Get session details & theta history (Student owner / Staff)
  /sessions/{id}/next-question     GET   Fetch next adaptive question (Student owner)
  /sessions/{id}/responses         POST  Submit response & recalculate theta (Student owner)
  /sessions/{id}/finish            POST  Finalize session & calculate final band (Student owner)
  /sessions/{id}/responses         GET   List administered responses with IRT params (Owner / Staff)
  /assignments                     POST  Teacher/Admin assign CAT progress check to class
  /assignments                     GET   List class assignments (Staff/Admin)
  /assignments/my                  GET   List current student's assigned assessments
  /assignments/{id}/start          POST  Student starts assigned CAT assessment
  /assignments/{id}/report         GET   Staff views class band distribution & delta report
  /assignments/{id}/close          POST  Staff closes assignment
  /questions                       GET   List questions with IRT parameters (Teacher / Admin)
  /questions/{id}/irt              PUT   Manually update question IRT parameters (Teacher / Admin)
  /calibration-stats               GET   Get overall calibration metrics (Teacher / Admin)
  /calibrate                       POST  Trigger batch calibration job (System Admin)
"""

import os
from typing import List, Optional
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, Query, UploadFile
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.exceptions import APIException
from app.core.route import ResponseWrapperRoute
from app.dependencies import (
    get_current_active_user,
    require_any_role,
    require_role,
)
from app.models.user import User, UserRole
from app.schemas.adaptive_quiz.adaptive_quiz import (
    AdaptiveSessionResponse,
    AssignPlacementRequest,
    AssignPlacementResponse,
    AssignmentReportResponse,
    AssignmentResponse,
    CalibrationStatsResponse,
    CatImportConfirmRequest,
    CatImportConfirmResponse,
    CreateAssignmentRequest,
    CreateCATQuestionRequest,
    FinishSessionResponse,
    GenerateAudioRequest,
    MyAssignmentItem,
    NextQuestionResponse,
    QuestionIRTRead,
    SessionResponseDetail,
    StartSessionRequest,
    SubmitResponseRequest,
    SubmitResponseResponse,
    TriggerCalibrateRequest,
    TriggerCalibrateResponse,
    UpdateCATQuestionRequest,
    UpdateQuestionIRTRequest,
)
from app.schemas.base_schema import PaginationMetadata, PaginationResponse
from app.services.adaptive_quiz.adaptive_quiz_service import AdaptiveQuizService
from app.services.adaptive_quiz.assessment_assignment_service import (
    AssessmentAssignmentService,
)
from app.services.adaptive_quiz.cat_bank_service import CATBankService
from app.services.adaptive_quiz.cat_import_service import (
    CATImportService,
    SUPPORTED_STRUCTURED_EXTS,
    get_cat_import_job,
)
from app.services.adaptive_quiz.irt_calibration_service import IRTCalibrationService


# RBAC Role Helpers
_require_student_or_guest = require_any_role(
    UserRole.STUDENT, UserRole.GUEST_STUDENT
)
_require_staff_or_admin = require_any_role(
    UserRole.TEACHER, UserRole.TA, UserRole.OFFICE_ADMIN, UserRole.CENTER_ADMIN, UserRole.SYSTEM_ADMIN
)
_require_admin_office = require_any_role(
    UserRole.OFFICE_ADMIN, UserRole.CENTER_ADMIN, UserRole.SYSTEM_ADMIN
)
_require_system_admin = require_role(UserRole.SYSTEM_ADMIN)


router = APIRouter(
    prefix="/adaptive-quiz",
    tags=["Adaptive Quiz (CAT & IRT)"],
    route_class=ResponseWrapperRoute,
)

quiz_service = AdaptiveQuizService()
assignment_service = AssessmentAssignmentService(quiz_service=quiz_service)
calibration_service = IRTCalibrationService()
cat_bank_service = CATBankService()
cat_import_service = CATImportService(bank_service=cat_bank_service)


# ---------------------------------------------------------------------------
# 1. Start CAT Session
# ---------------------------------------------------------------------------
@router.post(
    "/sessions",
    response_model=AdaptiveSessionResponse,
    summary="Start or resume an adaptive test session",
)
def start_session(
    payload: StartSessionRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_student_or_guest),
):
    session = quiz_service.start_session(
        db=db,
        current_user=current_user,
        skill_area=payload.skill_area,
        max_items=payload.max_items or 20,
        purpose=payload.purpose or "practice",
    )
    return session


# ---------------------------------------------------------------------------
# 2. List user CAT sessions
# ---------------------------------------------------------------------------
@router.get(
    "/sessions",
    summary="List past adaptive test sessions of current user",
)
def list_sessions(
    skill_area: Optional[str] = Query(
        None, description="Filter by skill area: reading / listening / grammar / vocabulary / mixed"
    ),
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(20, ge=1, le=100, description="Page size"),
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_student_or_guest),
):
    items, total = quiz_service.list_user_sessions(
        db=db,
        current_user=current_user,
        skill_area=skill_area,
        page=page,
        page_size=page_size,
    )
    total_pages = (total + page_size - 1) // page_size if total > 0 else 1
    return PaginationResponse(
        data=[AdaptiveSessionResponse.model_validate(s) for s in items],
        meta=PaginationMetadata(
            page=page,
            limit=page_size,
            total=total,
            total_pages=total_pages,
        ),
    )


# ---------------------------------------------------------------------------
# 3. Get session details & theta history
# ---------------------------------------------------------------------------
@router.get(
    "/sessions/{id}",
    response_model=AdaptiveSessionResponse,
    summary="Get adaptive session detail with theta progression history",
)
def get_session(
    id: UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    return quiz_service.get_session(db=db, current_user=current_user, session_id=id)


# ---------------------------------------------------------------------------
# 4. Fetch next adaptive question (Fisher Information max)
# ---------------------------------------------------------------------------
@router.get(
    "/sessions/{id}/next-question",
    response_model=NextQuestionResponse,
    summary="Get next optimal question selected by Fisher Information",
)
def get_next_question(
    id: UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_student_or_guest),
):
    return quiz_service.get_next_question(db=db, current_user=current_user, session_id=id)


# ---------------------------------------------------------------------------
# 5. Submit response & update theta
# ---------------------------------------------------------------------------
@router.post(
    "/sessions/{id}/responses",
    response_model=SubmitResponseResponse,
    summary="Submit answer and update latent ability theta via MLE/EAP",
)
def submit_response(
    id: UUID,
    payload: SubmitResponseRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_student_or_guest),
):
    return quiz_service.submit_response(
        db=db,
        current_user=current_user,
        session_id=id,
        question_id=payload.question_id,
        response_data=payload.response_data,
        time_spent_seconds=payload.time_spent_seconds,
    )


# ---------------------------------------------------------------------------
# 6. Finalize session & get report
# ---------------------------------------------------------------------------
@router.post(
    "/sessions/{id}/finish",
    response_model=FinishSessionResponse,
    summary="Finalize adaptive session and return final IELTS Band report",
)
def finish_session(
    id: UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_student_or_guest),
):
    return quiz_service.finish_session(db=db, current_user=current_user, session_id=id)


# ---------------------------------------------------------------------------
# 6b. Get administered responses in session
# ---------------------------------------------------------------------------
@router.get(
    "/sessions/{id}/responses",
    response_model=List[SessionResponseDetail],
    summary="Get detailed list of responses with IRT parameters for a session",
)
def get_session_responses(
    id: UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    return quiz_service.get_session_responses(
        db=db, current_user=current_user, session_id=id
    )


# ---------------------------------------------------------------------------
# Teacher-Assigned CAT Progress Assessments
# ---------------------------------------------------------------------------
@router.post(
    "/assignments",
    response_model=AssignmentResponse,
    summary="Assign an adaptive assessment (CAT) to a class",
)
async def create_assignment(
    payload: CreateAssignmentRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_staff_or_admin),
):
    return await assignment_service.create_assignment(
        db=db,
        current_user=current_user,
        class_id=payload.class_id,
        title=payload.title,
        skill_area=payload.skill_area,
        max_items=payload.max_items,
        due_at=payload.due_at,
        note=payload.note,
    )


@router.get(
    "/assignments/my",
    response_model=List[MyAssignmentItem],
    summary="List adaptive assessments assigned to current student's classes",
)
def list_my_assignments(
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_student_or_guest),
):
    return assignment_service.list_my_assignments(db=db, current_user=current_user)


@router.get(
    "/assignments",
    response_model=List[AssignmentResponse],
    summary="List adaptive assessments assigned to a class (Staff/Admin)",
)
def list_class_assignments(
    class_id: UUID = Query(..., description="Class ID"),
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_staff_or_admin),
):
    return assignment_service.list_for_class(
        db=db, current_user=current_user, class_id=class_id
    )


@router.post(
    "/assignments/{id}/start",
    response_model=AdaptiveSessionResponse,
    summary="Start or resume an assigned adaptive assessment",
)
def start_assignment(
    id: UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_student_or_guest),
):
    return assignment_service.start_assignment(
        db=db, current_user=current_user, assignment_id=id
    )


@router.get(
    "/assignments/{id}/report",
    response_model=AssignmentReportResponse,
    summary="Get class band distribution and progress delta report",
)
def get_assignment_report(
    id: UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_staff_or_admin),
):
    return assignment_service.get_report(
        db=db, current_user=current_user, assignment_id=id
    )


@router.post(
    "/assignments/{id}/close",
    response_model=AssignmentResponse,
    summary="Close an adaptive assessment assignment",
)
def close_assignment(
    id: UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_staff_or_admin),
):
    return assignment_service.close_assignment(
        db=db, current_user=current_user, assignment_id=id
    )


# ---------------------------------------------------------------------------
# 7. List questions with IRT parameters + rich filters (Teacher / Admin)
# ---------------------------------------------------------------------------
@router.get(
    "/questions",
    summary="List questions with psychometric IRT parameters (Staff/Admin)",
)
def list_questions(
    skill_area: Optional[str] = Query(None, description="reading / listening / grammar / vocabulary"),
    question_type: Optional[str] = Query(None, description="Question type filter"),
    calibrated: Optional[bool] = Query(None, description="Filter calibrated status"),
    is_cat_eligible: Optional[bool] = Query(None, description="Filter CAT eligibility"),
    has_audio: Optional[bool] = Query(None, description="Filter whether question has audio URL"),
    b_min: Optional[float] = Query(None, ge=-4.0, le=4.0, description="Minimum difficulty b"),
    b_max: Optional[float] = Query(None, ge=-4.0, le=4.0, description="Maximum difficulty b"),
    search: Optional[str] = Query(None, description="Search by title or text"),
    sort_by: str = Query("created_at", description="Sort field: created_at | irt_difficulty | irt_discrimination | usage_count | title"),
    sort_dir: str = Query("desc", description="Sort direction: asc | desc"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_staff_or_admin),
):
    items, total = cat_bank_service.list_questions(
        db=db,
        skill_area=skill_area,
        question_type=question_type,
        calibrated=calibrated,
        is_cat_eligible=is_cat_eligible,
        has_audio=has_audio,
        b_min=b_min,
        b_max=b_max,
        search=search,
        sort_by=sort_by,
        sort_dir=sort_dir,
        page=page,
        page_size=page_size,
    )
    total_pages = (total + page_size - 1) // page_size if total > 0 else 1
    return PaginationResponse(
        data=[QuestionIRTRead.model_validate(q) for q in items],
        meta=PaginationMetadata(
            page=page,
            limit=page_size,
            total=total,
            total_pages=total_pages,
        ),
    )


# ---------------------------------------------------------------------------
# 7b. Import Jobs & Confirm (declared before /questions/{id} routes)
# ---------------------------------------------------------------------------
@router.post(
    "/questions/import-jobs",
    summary="Upload PDF/DOCX/TXT/Image/JSON/CSV to extract CAT questions",
)
async def create_cat_import_job(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    skill_hint: Optional[str] = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_staff_or_admin),
):
    file_name = (file.filename or "cat-import").strip()
    raw_bytes = await file.read()
    ext = os.path.splitext(file_name)[1].lower()
    if ext in SUPPORTED_STRUCTURED_EXTS:
        return await cat_import_service.create_and_process_structured(
            db,
            owner_id=str(current_user.id),
            file_name=file_name,
            raw_bytes=raw_bytes,
            skill_hint=skill_hint,
        )

    snapshot = await cat_import_service.create_ai_job(
        owner_id=str(current_user.id),
        file_name=file_name,
        skill_hint=skill_hint,
    )
    background_tasks.add_task(
        cat_import_service.run_ai_job,
        job_id=snapshot["job_id"],
        raw_bytes=raw_bytes,
        file_name=file_name,
        skill_hint=skill_hint,
    )
    return snapshot


@router.get(
    "/questions/import-jobs/{job_id}",
    summary="Poll CAT question import job status and preview items",
)
async def poll_cat_import_job(
    job_id: str,
    current_user: User = Depends(_require_staff_or_admin),
):
    snapshot = await get_cat_import_job(job_id)
    if not snapshot:
        raise APIException(
            status_code=404,
            code="IMPORT_JOB_NOT_FOUND",
            message="Không tìm thấy tiến trình nhập câu hỏi hoặc đã hết hạn",
        )
    return snapshot


@router.post(
    "/questions/import-confirm",
    response_model=CatImportConfirmResponse,
    summary="Confirm previewed CAT questions and bulk-insert into DB",
)
def confirm_cat_import(
    payload: CatImportConfirmRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_staff_or_admin),
):
    return cat_import_service.confirm_import(db=db, current_user=current_user, items=payload.items)


# ---------------------------------------------------------------------------
# 7c. Create / Update / Delete / Audio CRUD (Teacher / Admin)
# ---------------------------------------------------------------------------
@router.post(
    "/questions",
    response_model=QuestionIRTRead,
    summary="Create a new CAT question in question_bank",
)
def create_cat_question(
    payload: CreateCATQuestionRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_staff_or_admin),
):
    return cat_bank_service.create_question(
        db=db,
        current_user=current_user,
        payload=payload.model_dump(),
    )


@router.put(
    "/questions/{id}",
    response_model=QuestionIRTRead,
    summary="Update full CAT question content, options, audio, and IRT params",
)
def update_cat_question(
    id: UUID,
    payload: UpdateCATQuestionRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_staff_or_admin),
):
    return cat_bank_service.update_question(
        db=db,
        current_user=current_user,
        question_id=id,
        payload=payload.model_dump(exclude_unset=True),
    )


@router.delete(
    "/questions/{id}",
    summary="Soft-delete a CAT question from the pool",
)
def delete_cat_question(
    id: UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_staff_or_admin),
):
    cat_bank_service.delete_question(db=db, current_user=current_user, question_id=id)
    return {"id": str(id), "deleted": True}


@router.post(
    "/questions/{id}/audio",
    response_model=QuestionIRTRead,
    summary="Upload MP3/WAV audio file to Cloudinary for a CAT Listening question",
)
async def upload_cat_question_audio(
    id: UUID,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_staff_or_admin),
):
    file_bytes = await file.read()
    return cat_bank_service.upload_question_audio(
        db=db,
        current_user=current_user,
        question_id=id,
        file_bytes=file_bytes,
        filename=file.filename or "audio.mp3",
    )


@router.post(
    "/questions/{id}/generate-audio",
    response_model=QuestionIRTRead,
    summary="Generate TTS MP3 from transcript and upload to Cloudinary",
)
async def generate_cat_question_audio(
    id: UUID,
    payload: Optional[GenerateAudioRequest] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_staff_or_admin),
):
    return await cat_bank_service.generate_tts_audio_for_question(
        db=db,
        current_user=current_user,
        question_id=id,
        transcript_text=payload.transcript if payload else None,
        voice=(payload.voice if payload and payload.voice else "en-GB-SoniaNeural"),
    )


# ---------------------------------------------------------------------------
# 8. Manually update question IRT parameters (Teacher / Admin)
# ---------------------------------------------------------------------------
@router.put(
    "/questions/{id}/irt",
    response_model=QuestionIRTRead,
    summary="Manually update IRT parameters (a, b, c) of a question",
)
def update_question_irt(
    id: UUID,
    payload: UpdateQuestionIRTRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_staff_or_admin),
):
    question = calibration_service.update_question_irt(
        db=db,
        question_id=id,
        a=payload.irt_discrimination,
        b=payload.irt_difficulty,
        c=payload.irt_guessing,
        is_cat_eligible=payload.is_cat_eligible if payload.is_cat_eligible is not None else True,
    )
    return question


# ---------------------------------------------------------------------------
# 9. Get calibration statistics (Teacher / Admin)
# ---------------------------------------------------------------------------
@router.get(
    "/calibration-stats",
    response_model=CalibrationStatsResponse,
    summary="Get calibration health and item pool statistics",
)
def get_calibration_stats(
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_staff_or_admin),
):
    return calibration_service.get_calibration_stats(db=db)


# ---------------------------------------------------------------------------
# 10. Trigger batch calibration job (System Admin only)
# ---------------------------------------------------------------------------
@router.post(
    "/calibrate",
    response_model=TriggerCalibrateResponse,
    summary="Trigger empirical batch calibration of question parameters (System Admin)",
)
def trigger_batch_calibrate(
    payload: Optional[TriggerCalibrateRequest] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_system_admin),
):
    min_resp = payload.min_responses if payload else 50
    return calibration_service.trigger_batch_calibration(db=db, min_responses=min_resp)


# ---------------------------------------------------------------------------
# 11. Assign / Revoke Placement Test (Admin / Office Admin)
# ---------------------------------------------------------------------------
@router.post(
    "/admin/students/{student_id}/assign-placement",
    response_model=AssignPlacementResponse,
    summary="Admin/Office assigns or revokes placement test eligibility for a student",
)
async def assign_placement_test(
    student_id: UUID,
    payload: AssignPlacementRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_admin_office),
):
    result = quiz_service.assign_placement_test(
        db=db,
        admin_user=current_user,
        student_id=student_id,
        assigned=payload.assigned,
        note=payload.note,
    )
    if payload.assigned:
        try:
            from app.models.notification import NotificationPriority, NotificationType
            from app.schemas.system.notification import NotificationCreate
            from app.services.system.notification_service import notification_service

            content = (
                "Phòng học vụ đã mở quyền làm bài Kiểm tra xếp lớp IELTS thích ứng cho bạn. "
                "Hãy vào làm bài để nhận lộ trình học phù hợp."
            )
            if payload.note and payload.note.strip():
                content = f"{content} Ghi chú: {payload.note.strip()}"
            noti = NotificationCreate(
                user_id=student_id,
                title="Bạn được chỉ định làm Kiểm Tra Xếp Lớp Đầu Vào",
                content=content,
                notification_type=NotificationType.SYSTEM_ALERT,
                priority=NotificationPriority.NORMAL,
                action_url="/student/placement-test",
                data={"placement_test_assigned": True},
            )
            await notification_service.send_notification(db=db, noti_info=noti)
        except Exception:
            pass
    return result
