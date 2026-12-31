"""
ClassEnrollment Router

Sử dụng generic CRUD cho create/update/delete,
nhưng override GET endpoints để thêm student_name và class_name vào response.
"""
from fastapi import APIRouter, Depends, Query, Path, HTTPException
from sqlalchemy.orm import Session
from typing import List, Optional, Tuple
from uuid import UUID
import logging
import math

from app.core.cache import cache_delete
from app.core.database import get_db
from app.core.exceptions import APIException
from app.dependencies import get_current_admin_user, require_any_role
from app.models.academic import ClassEnrollment, Class, ClassStatus, PaymentStatus, EnrollmentStatus
from app.models.adaptive_quiz import (
    AdaptiveQuizSession,
    AdaptiveSessionPurpose,
    AdaptiveSessionStatus,
)
from app.models.finance import Invoice, InvoiceStatus
from app.models.notification import NotificationPriority, NotificationType
from app.models.user import User, UserRole, UserStatus
from app.schemas.base_schema import ApiResponse, PaginationResponse, PaginationMetadata
from app.schemas.academic.enrollment import (
    ClassEnrollmentResponse,
    EnrollmentApproveRequest,
    EnrollmentApproveResponse,
    EnrollmentRejectRequest,
    SelfEnrollmentCreate,
    SelfEnrollmentResponse,
)
from app.schemas.system.notification import NotificationCreate
from app.services.system.notification_service import notification_service
from app.routers.generator import create_crud_router
from pydantic import BaseModel
from decimal import Decimal
from datetime import datetime, timezone, timedelta

logger = logging.getLogger(__name__)

# Shorthand role dependencies
AdminUp = Depends(require_any_role(
    UserRole.OFFICE_ADMIN, UserRole.CENTER_ADMIN, UserRole.SYSTEM_ADMIN
))
LearnerRole = Depends(require_any_role(UserRole.GUEST_STUDENT, UserRole.STUDENT))

# Generate base CRUD (update, delete only)
base_router = create_crud_router(
    model=ClassEnrollment,
    db_dependency=get_db,
    auth_dependency=get_current_admin_user,
    tag_prefix="Class Enrollment",
    exclude_routes=["list", "get", "create"],  # Exclude create route
)

class ClassEnrollmentCreate(BaseModel):
    class_id: UUID
    student_id: UUID
    notes: Optional[str] = None


# Main router
router = APIRouter()
router.include_router(base_router, prefix="")


def _enrich_enrollment(db: Session, enrollment: ClassEnrollment) -> ClassEnrollmentResponse:
    """Attach student_name and class_name to an enrollment record."""
    data = ClassEnrollmentResponse.model_validate(enrollment)

    # Get student name and email
    student = db.query(User.first_name, User.last_name, User.email).filter(
        User.id == enrollment.student_id
    ).first()
    if student:
        data.student_name = f"{student.last_name} {student.first_name}".strip()
        data.student_email = student.email

    # Get class name
    cls = db.query(Class.name).filter(Class.id == enrollment.class_id).first()
    if cls:
        data.class_name = cls.name

    return data


def _create_enrollment_and_invoice(
    db: Session,
    class_id: UUID,
    student_id: UUID,
    actor_id: UUID,
    notes: Optional[str] = None,
    invoice_note_prefix: str = "Hóa đơn đăng ký lớp",
) -> Tuple[ClassEnrollment, Invoice, Class]:
    """Create a pending enrollment, generate its tuition invoice, and increment class size."""
    # 1. Lock class row to guard seat capacity under concurrency
    class_obj = (
        db.query(Class)
        .filter(Class.id == class_id, Class.deleted_at.is_(None))
        .with_for_update()
        .first()
    )
    if not class_obj:
        raise HTTPException(status_code=404, detail="Không tìm thấy lớp học")

    # 2. Check if class status is OPEN
    if class_obj.status != ClassStatus.OPEN:
        raise HTTPException(
            status_code=400, detail="Lớp học không ở trạng thái mở đăng ký (OPEN)"
        )

    # 3. Check if current_students < max_students
    if class_obj.current_students >= class_obj.max_students:
        raise HTTPException(
            status_code=400, detail="Lớp học đã đạt sĩ số tối đa (đầy lớp)"
        )

    # 4. Check if student exists
    student_obj = (
        db.query(User)
        .filter(User.id == student_id, User.deleted_at.is_(None))
        .first()
    )
    if not student_obj:
        raise HTTPException(status_code=404, detail="Không tìm thấy học sinh")

    # 5. Check if already enrolled (active/pending_approval/completed/etc., ignoring dropped/rejected)
    existing = (
        db.query(ClassEnrollment)
        .filter(
            ClassEnrollment.class_id == class_id,
            ClassEnrollment.student_id == student_id,
            ClassEnrollment.deleted_at.is_(None),
            ClassEnrollment.status.notin_(
                [EnrollmentStatus.DROPPED, EnrollmentStatus.REJECTED]
            ),
        )
        .first()
    )
    if existing:
        raise HTTPException(
            status_code=400, detail="Học viên đã đăng ký lớp học này trước đó"
        )

    # 6. Create enrollment (pending payment, status active)
    enrollment = ClassEnrollment(
        class_id=class_id,
        student_id=student_id,
        payment_status=PaymentStatus.PENDING,
        status=EnrollmentStatus.ACTIVE,
        notes=notes,
        created_by=actor_id,
    )
    db.add(enrollment)
    db.flush()

    # 7. Create invoice (due 7 days from now or class start_date, whichever is sooner)
    due_date = datetime.now(timezone.utc) + timedelta(days=7)
    if class_obj.start_date:
        class_start_datetime = datetime.combine(
            class_obj.start_date, datetime.min.time(), tzinfo=timezone.utc
        )
        if class_start_datetime < due_date:
            due_date = class_start_datetime

    fee_decimal = Decimal(str(class_obj.fee_amount))
    invoice = Invoice(
        student_id=student_id,
        enrollment_id=enrollment.id,
        original_amount=fee_decimal,
        discount_amount=Decimal("0.0"),
        final_amount=fee_decimal,
        status=InvoiceStatus.PENDING,
        due_date=due_date,
        notes=f"{invoice_note_prefix} {class_obj.name}",
        created_by=actor_id,
    )
    db.add(invoice)

    # 8. Increment class current students
    class_obj.current_students = class_obj.current_students + 1

    db.commit()
    db.refresh(enrollment)
    db.refresh(invoice)
    cache_delete("cache:public:open_classes")
    return enrollment, invoice, class_obj


def _notify_admins_self_enrollment(
    db: Session,
    learner: User,
    class_obj: Class,
) -> None:
    try:
        admins = (
            db.query(User)
            .filter(
                User.role.in_([UserRole.OFFICE_ADMIN, UserRole.CENTER_ADMIN]),
                User.status == UserStatus.ACTIVE,
                User.deleted_at.is_(None),
            )
            .all()
        )
        learner_name = (
            f"{getattr(learner, 'last_name', '') or ''} "
            f"{getattr(learner, 'first_name', '') or ''}"
        ).strip() or getattr(learner, "email", "Học viên")
        for admin in admins:
            noti = NotificationCreate(
                user_id=admin.id,
                title="Yêu cầu ghi danh chờ duyệt",
                content=(
                    f"{learner_name} vừa gửi yêu cầu ghi danh lớp {class_obj.name}. "
                    "Vui lòng duyệt yêu cầu để phát hành hóa đơn học phí."
                ),
                priority=NotificationPriority.NORMAL,
                notification_type=NotificationType.SYSTEM_ALERT,
                channels=["in_app"],
                action_url="/admin/leads",
            )
            notification_service.send_notification_sync(db, noti)
    except Exception as exc:
        logger.warning("Failed sending self-enrollment admin notification: %s", exc)


def _notify_learner_enrollment_decision(
    db: Session,
    student_id: UUID,
    title: str,
    content: str,
    action_url: str,
) -> None:
    try:
        noti = NotificationCreate(
            user_id=student_id,
            title=title,
            content=content,
            priority=NotificationPriority.NORMAL,
            notification_type=NotificationType.SYSTEM_ALERT,
            channels=["in_app"],
            action_url=action_url,
        )
        notification_service.send_notification_sync(db, noti)
    except Exception as exc:
        logger.warning("Failed sending learner enrollment decision notification: %s", exc)


@router.get(
    "/classenrollments/me",
    response_model=ApiResponse[List[ClassEnrollmentResponse]],
    summary="List current learner's class enrollments",
    tags=["Class Enrollment"],
)
async def list_my_enrollments(
    db: Session = Depends(get_db),
    current_user: User = LearnerRole,
):
    enrollments = (
        db.query(ClassEnrollment)
        .filter(
            ClassEnrollment.student_id == current_user.id,
            ClassEnrollment.deleted_at.is_(None),
        )
        .order_by(ClassEnrollment.created_at.desc())
        .all()
    )
    items = [_enrich_enrollment(db, e) for e in enrollments]
    return ApiResponse(success=True, data=items, message="Thành công")


@router.post(
    "/classenrollments/self-enroll",
    response_model=ApiResponse[SelfEnrollmentResponse],
    status_code=201,
    summary="Learner submits a pending enrollment request (awaiting admin approval before invoice)",
    tags=["Class Enrollment"],
)
async def self_enroll_class(
    payload: SelfEnrollmentCreate,
    db: Session = Depends(get_db),
    current_user: User = LearnerRole,
):
    # Require a valid completed Placement Test for guest_student accounts
    if current_user.role == UserRole.GUEST_STUDENT:
        completed_placement = (
            db.query(AdaptiveQuizSession.id)
            .filter(
                AdaptiveQuizSession.user_id == current_user.id,
                AdaptiveQuizSession.purpose == AdaptiveSessionPurpose.PLACEMENT.value,
                AdaptiveQuizSession.status == AdaptiveSessionStatus.COMPLETED.value,
                AdaptiveQuizSession.items_administered > 0,
                AdaptiveQuizSession.deleted_at.is_(None),
            )
            .first()
        )
        if not completed_placement:
            raise APIException(
                status_code=400,
                code="PLACEMENT_REQUIRED",
                message=(
                    "Vui lòng hoàn thành bài kiểm tra xếp lớp đầu vào "
                    "trước khi gửi yêu cầu ghi danh."
                ),
            )

    class_obj = (
        db.query(Class)
        .filter(Class.id == payload.class_id, Class.deleted_at.is_(None))
        .first()
    )
    if not class_obj:
        raise HTTPException(status_code=404, detail="Không tìm thấy lớp học")
    if class_obj.status != ClassStatus.OPEN:
        raise HTTPException(
            status_code=400, detail="Lớp học không ở trạng thái mở đăng ký (OPEN)"
        )
    if class_obj.current_students >= class_obj.max_students:
        raise HTTPException(
            status_code=400, detail="Lớp học đã đạt sĩ số tối đa (đầy lớp)"
        )

    existing = (
        db.query(ClassEnrollment)
        .filter(
            ClassEnrollment.class_id == payload.class_id,
            ClassEnrollment.student_id == current_user.id,
            ClassEnrollment.deleted_at.is_(None),
            ClassEnrollment.status.notin_(
                [EnrollmentStatus.DROPPED, EnrollmentStatus.REJECTED]
            ),
        )
        .first()
    )
    if existing:
        if existing.status == EnrollmentStatus.PENDING_APPROVAL:
            raise HTTPException(
                status_code=400,
                detail="Bạn đã gửi yêu cầu ghi danh lớp này và đang chờ Học vụ duyệt",
            )
        raise HTTPException(
            status_code=400, detail="Học viên đã đăng ký lớp học này trước đó"
        )

    enrollment = ClassEnrollment(
        class_id=payload.class_id,
        student_id=current_user.id,
        payment_status=PaymentStatus.PENDING,
        status=EnrollmentStatus.PENDING_APPROVAL,
        notes=payload.notes,
        created_by=current_user.id,
    )
    db.add(enrollment)
    db.commit()
    db.refresh(enrollment)

    _notify_admins_self_enrollment(db, current_user, class_obj)

    resp = SelfEnrollmentResponse(
        enrollment=_enrich_enrollment(db, enrollment),
        invoice_id=None,
        final_amount=Decimal(str(class_obj.fee_amount)),
        due_date=None,
        status=EnrollmentStatus.PENDING_APPROVAL.value,
        payment_status=PaymentStatus.PENDING.value,
    )
    return ApiResponse(
        success=True,
        data=resp,
        message="Đã gửi yêu cầu ghi danh lớp học. Vui lòng chờ Học vụ duyệt để nhận hóa đơn học phí.",
    )


@router.post(
    "/classenrollments/{enrollment_id}/approve",
    response_model=ApiResponse[EnrollmentApproveResponse],
    summary="Admin approves a pending enrollment and generates tuition invoice",
    tags=["Class Enrollment"],
)
async def approve_enrollment(
    enrollment_id: UUID = Path(...),
    payload: Optional[EnrollmentApproveRequest] = None,
    db: Session = Depends(get_db),
    current_user: User = AdminUp,
):
    enrollment = (
        db.query(ClassEnrollment)
        .filter(
            ClassEnrollment.id == enrollment_id,
            ClassEnrollment.deleted_at.is_(None),
        )
        .first()
    )
    if not enrollment:
        raise HTTPException(status_code=404, detail="Không tìm thấy yêu cầu ghi danh")
    if enrollment.status != EnrollmentStatus.PENDING_APPROVAL:
        raise HTTPException(
            status_code=400,
            detail="Chỉ có thể duyệt yêu cầu đang ở trạng thái chờ duyệt (pending_approval)",
        )

    class_obj = (
        db.query(Class)
        .filter(Class.id == enrollment.class_id, Class.deleted_at.is_(None))
        .with_for_update()
        .first()
    )
    if not class_obj:
        raise HTTPException(status_code=404, detail="Không tìm thấy lớp học")
    if class_obj.status != ClassStatus.OPEN:
        raise HTTPException(
            status_code=400, detail="Lớp học không ở trạng thái mở đăng ký (OPEN)"
        )
    if class_obj.current_students >= class_obj.max_students:
        raise HTTPException(
            status_code=400, detail="Lớp học đã đạt sĩ số tối đa (đầy lớp)"
        )

    original_amount = Decimal(str(class_obj.fee_amount))
    discount_amount = (
        Decimal(str(payload.discount_amount))
        if payload and payload.discount_amount is not None
        else Decimal("0.0")
    )
    if discount_amount < 0 or discount_amount > original_amount:
        raise HTTPException(
            status_code=400,
            detail="Số tiền giảm giá phải từ 0 đến bằng học phí gốc",
        )
    final_amount = original_amount - discount_amount

    due_date = datetime.now(timezone.utc) + timedelta(days=7)
    if class_obj.start_date:
        class_start_datetime = datetime.combine(
            class_obj.start_date, datetime.min.time(), tzinfo=timezone.utc
        )
        if class_start_datetime < due_date:
            due_date = class_start_datetime

    enrollment.status = EnrollmentStatus.ACTIVE
    if payload and payload.notes and payload.notes.strip():
        enrollment.notes = (
            f"{enrollment.notes}\n[Duyệt]: {payload.notes.strip()}"
            if enrollment.notes
            else payload.notes.strip()
        )
    enrollment.updated_by = current_user.id

    invoice = Invoice(
        student_id=enrollment.student_id,
        enrollment_id=enrollment.id,
        original_amount=original_amount,
        discount_amount=discount_amount,
        final_amount=final_amount,
        status=InvoiceStatus.PENDING,
        due_date=due_date,
        notes=f"Hóa đơn sau duyệt ghi danh lớp {class_obj.name}",
        created_by=current_user.id,
    )
    db.add(invoice)
    class_obj.current_students = class_obj.current_students + 1

    db.commit()
    db.refresh(enrollment)
    db.refresh(invoice)
    cache_delete("cache:public:open_classes")

    _notify_learner_enrollment_decision(
        db=db,
        student_id=enrollment.student_id,
        title="Yêu cầu ghi danh đã được duyệt",
        content=(
            f"Yêu cầu ghi danh lớp {class_obj.name} đã được Học vụ phê duyệt. "
            f"Hóa đơn {final_amount:,.0f} đ đã sẵn sàng để bạn thanh toán."
        ),
        action_url="/student/finance/invoices",
    )

    resp = EnrollmentApproveResponse(
        enrollment=_enrich_enrollment(db, enrollment),
        invoice_id=invoice.id,
        final_amount=invoice.final_amount,
        due_date=invoice.due_date,
    )
    return ApiResponse(
        success=True,
        data=resp,
        message="Đã duyệt yêu cầu ghi danh và phát hành hóa đơn học phí.",
    )


@router.post(
    "/classenrollments/{enrollment_id}/reject",
    response_model=ApiResponse[ClassEnrollmentResponse],
    summary="Admin rejects a pending enrollment request",
    tags=["Class Enrollment"],
)
async def reject_enrollment(
    enrollment_id: UUID = Path(...),
    payload: Optional[EnrollmentRejectRequest] = None,
    db: Session = Depends(get_db),
    current_user: User = AdminUp,
):
    enrollment = (
        db.query(ClassEnrollment)
        .filter(
            ClassEnrollment.id == enrollment_id,
            ClassEnrollment.deleted_at.is_(None),
        )
        .first()
    )
    if not enrollment:
        raise HTTPException(status_code=404, detail="Không tìm thấy yêu cầu ghi danh")
    if enrollment.status != EnrollmentStatus.PENDING_APPROVAL:
        raise HTTPException(
            status_code=400,
            detail="Chỉ có thể từ chối yêu cầu đang ở trạng thái chờ duyệt (pending_approval)",
        )

    reason = payload.reason.strip() if payload and payload.reason else ""
    enrollment.status = EnrollmentStatus.REJECTED
    if reason:
        enrollment.notes = (
            f"{enrollment.notes}\n[Từ chối]: {reason}"
            if enrollment.notes
            else f"[Từ chối]: {reason}"
        )
    enrollment.updated_by = current_user.id

    db.commit()
    db.refresh(enrollment)

    cls = db.query(Class.name).filter(Class.id == enrollment.class_id).first()
    class_label = cls.name if cls else "lớp học"
    content = f"Yêu cầu ghi danh {class_label} chưa được phê duyệt."
    if reason:
        content = f"{content} Lý do: {reason}"
    _notify_learner_enrollment_decision(
        db=db,
        student_id=enrollment.student_id,
        title="Yêu cầu ghi danh chưa được phê duyệt",
        content=content,
        action_url="/dashboard",
    )

    return ApiResponse(
        success=True,
        data=_enrich_enrollment(db, enrollment),
        message="Đã từ chối yêu cầu ghi danh.",
    )


@router.get(
    "/classenrollments",
    response_model=PaginationResponse[ClassEnrollmentResponse],
    summary="List class enrollments",
    tags=["Class Enrollment"],
)
async def list_enrollments(
    class_id: Optional[UUID] = Query(None, description="Lọc theo lớp"),
    student_id: Optional[UUID] = Query(None, description="Lọc theo học sinh"),
    status: Optional[str] = Query(None, description="Lọc theo trạng thái (active, completed, dropped...)"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
    current_user: User = AdminUp,
):
    query = db.query(ClassEnrollment).filter(ClassEnrollment.deleted_at.is_(None))

    if class_id:
        query = query.filter(ClassEnrollment.class_id == class_id)
    if student_id:
        query = query.filter(ClassEnrollment.student_id == student_id)
    if status:
        query = query.filter(ClassEnrollment.status == status)

    total = query.count()
    enrollments = (
        query
        .order_by(ClassEnrollment.created_at.desc())
        .offset((page - 1) * limit)
        .limit(limit)
        .all()
    )

    items = [_enrich_enrollment(db, e) for e in enrollments]
    meta = PaginationMetadata(
        page=page, limit=limit, total=total,
        total_pages=math.ceil(total / limit) if limit else 0,
    )
    return PaginationResponse(success=True, data=items, meta=meta, message="Thành công")


@router.get(
    "/classenrollments/{enrollment_id}",
    response_model=ApiResponse[ClassEnrollmentResponse],
    summary="Get class enrollment detail",
    tags=["Class Enrollment"],
)
async def get_enrollment(
    enrollment_id: UUID = Path(...),
    db: Session = Depends(get_db),
    current_user: User = AdminUp,
):
    enrollment = db.query(ClassEnrollment).filter(
        ClassEnrollment.id == enrollment_id,
        ClassEnrollment.deleted_at.is_(None),
    ).first()
    if not enrollment:
        raise HTTPException(status_code=404, detail="Không tìm thấy đăng ký")

    item = _enrich_enrollment(db, enrollment)
    return ApiResponse(success=True, data=item, message="Thành công")


@router.post(
    "/classenrollments",
    response_model=ApiResponse[ClassEnrollmentResponse],
    status_code=201,
    summary="Create class enrollment with invoice",
    tags=["Class Enrollment"],
)
@router.post(
    "/classenrollments/",
    response_model=ApiResponse[ClassEnrollmentResponse],
    status_code=201,
    summary="Create class enrollment with invoice (trailing slash)",
    tags=["Class Enrollment"],
    include_in_schema=False,
)
async def create_enrollment(
    payload: ClassEnrollmentCreate,
    db: Session = Depends(get_db),
    current_user: User = AdminUp,
):
    enrollment, _invoice, _class_obj = _create_enrollment_and_invoice(
        db=db,
        class_id=payload.class_id,
        student_id=payload.student_id,
        actor_id=current_user.id,
        notes=payload.notes,
        invoice_note_prefix="Hóa đơn đăng ký lớp",
    )

    item = _enrich_enrollment(db, enrollment)
    return ApiResponse(success=True, data=item, message="Đăng ký lớp học thành công")
