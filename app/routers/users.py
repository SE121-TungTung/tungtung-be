from typing import List, Optional
from fastapi import APIRouter, Depends, status, Query, BackgroundTasks, UploadFile, File, Form
from sqlalchemy.orm import Session
from sqlalchemy import or_
from app.core.database import get_db
from app.core.search import build_multi_token_ilike_filter
from app.dependencies import get_current_active_user, get_current_admin_user, get_current_user, CommonQueryParams, require_any_role, require_role
from app.schemas.system.user import (
    UserResponse,
    UserCreate,
    UserUpdate,
    UserPasswordUpdate,
    PasswordSetupConfirm,
    PasswordSetupOtpResponse,
    GoogleLinkRequest,
    UserListResponse,
    BulkImportRequest,
    UserUpdateForm,
    ClassWithMembersResponse,
    TargetBandRequest,
    TeacherDirectoryItem,
)
from app.services.system.user_service import user_service
from app.models.user import User, UserRole, UserStatus
from app.models.academic import ClassEnrollment, Class
import json
from uuid import UUID
from app.models.session_attendance import ClassSession

from app.schemas.base_schema import ApiResponse, PaginationResponse
from app.core.route import ResponseWrapperRoute
from app.core.exceptions import APIException

router = APIRouter(route_class=ResponseWrapperRoute, prefix="/users", tags=["Users"])


@router.get("/me", response_model=ApiResponse[UserResponse])
async def read_user_me(
    current_user: User = Depends(get_current_active_user)
):
    """Get current user profile"""
    return ApiResponse(data=UserResponse.model_validate(current_user, from_attributes=True))


@router.get("/me/quotas", response_model=ApiResponse[dict])
async def read_my_quotas(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    """Get daily and resource quota usage for the authenticated user across all roles."""
    from app.services.system.quota_service import get_all_user_quotas

    return ApiResponse(data=await get_all_user_quotas(db=db, current_user=current_user))

@router.put("/me", response_model=ApiResponse[UserResponse])
async def update_me(
    first_name: str | None = Form(None),
    last_name: str | None = Form(None),
    phone: str | None = Form(None),
    address: str | None = Form(None),
    emergency_contact: str | None = Form(None),
    preferences: str | None = Form(None),
    avatar_file: UploadFile | None = File(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    user_update = UserUpdate(
        first_name=first_name,
        last_name=last_name,
        phone=phone,
        address=address,
        emergency_contact=json.loads(emergency_contact) if emergency_contact else None,
        preferences=json.loads(preferences) if preferences else None,
    )

    data = await user_service.update_user(
        db=db,
        user_id=current_user.id,
        user_update=user_update,
        avatar_file=avatar_file,
        id_updated_by=current_user.id
    )

    # Invalidate recommendation cache
    from app.core.redis import redis_manager
    from datetime import datetime, timezone
    if redis_manager.redis_client:
        try:
            today = datetime.now(timezone.utc).date().isoformat()
            cache_key = f"rec:{current_user.id}:{today}"
            await redis_manager.redis_client.delete(cache_key)
        except Exception as e:
            pass

    # Soft-delete today's recommendation log in the DB so it gets regenerated
    try:
        from app.models.recommendation import RecommendationLog
        now_utc = datetime.now(timezone.utc)
        today_start = now_utc.replace(hour=0, minute=0, second=0, microsecond=0)
        stale_logs = db.query(RecommendationLog).filter(
            RecommendationLog.student_id == current_user.id,
            RecommendationLog.generated_at >= today_start,
            RecommendationLog.deleted_at.is_(None),
        ).all()
        for row in stale_logs:
            row.deleted_at = now_utc
        db.commit()
    except Exception:
        db.rollback()

    return ApiResponse(data=UserResponse.model_validate(data, from_attributes=True))

@router.post("/me/change-password", response_model=ApiResponse[str])
async def change_password(
    password_update: UserPasswordUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user)
):
    """Change current user password"""
    await user_service.change_password(db, current_user, password_update)
    return ApiResponse(data="Password changed successfully")


@router.post("/me/password-setup/request-otp", response_model=ApiResponse[PasswordSetupOtpResponse])
async def request_password_setup_otp(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    """Send OTP to current Google-authenticated user's email to set an initial password."""
    result = await user_service.request_password_setup_otp(db, current_user)
    return ApiResponse(data=PasswordSetupOtpResponse(**result))


@router.post("/me/password-setup", response_model=ApiResponse[UserResponse])
async def confirm_password_setup(
    payload: PasswordSetupConfirm,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    """Set initial password for an OAuth-only account after verifying OTP."""
    updated = await user_service.confirm_password_setup(
        db,
        current_user,
        payload.otp_code,
        payload.new_password,
    )
    return ApiResponse(
        data=UserResponse.model_validate(updated, from_attributes=True),
        message="Thiết lập mật khẩu thành công.",
    )


@router.post("/me/oauth/google/link", response_model=ApiResponse[UserResponse])
async def link_google_account(
    payload: GoogleLinkRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    """Link a verified Google OAuth identity to the current account."""
    updated = await user_service.link_google_account(
        db,
        current_user,
        payload.supabase_access_token,
    )
    return ApiResponse(
        data=UserResponse.model_validate(updated, from_attributes=True),
        message="Liên kết tài khoản Google thành công.",
    )


@router.delete("/me/oauth/google/link", response_model=ApiResponse[UserResponse])
async def unlink_google_account(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    """Unlink Google OAuth identity from the current account (requires local password)."""
    updated = await user_service.unlink_google_account(db, current_user)
    return ApiResponse(
        data=UserResponse.model_validate(updated, from_attributes=True),
        message="Đã hủy liên kết tài khoản Google.",
    )

@router.put("/me/target-band", response_model=ApiResponse[UserResponse])
async def update_target_band(
    payload: TargetBandRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user)
):
    """
    Student cập nhật target band score hoặc CEFR level.
    Lưu vào users.preferences JSONB và ghi nhận Audit Log (old_values / new_values).
    """
    from app.services.system.audit_log_service import audit_service
    from app.models.audit_log import AuditAction

    old_prefs = dict(current_user.preferences or {})
    old_target = {
        "target_band": old_prefs.get("target_band"),
        "target_cefr": old_prefs.get("target_cefr"),
    }

    prefs = dict(current_user.preferences or {})
    if payload.target_band is not None:
        if payload.target_band < 0.0 or payload.target_band > 9.0 or (round(payload.target_band * 2) != payload.target_band * 2):
            raise APIException(
                status_code=400,
                code="INVALID_TARGET_BAND",
                message="Điểm mục tiêu IELTS (target_band) phải nằm trong khoảng 0.0 – 9.0 với bước nhảy 0.5.",
            )
        prefs["target_band"] = float(payload.target_band)
    if payload.target_cefr is not None:
        prefs["target_cefr"] = payload.target_cefr

    # Ensure SQLAlchemy detects the mutation
    from sqlalchemy.orm.attributes import flag_modified
    current_user.preferences = prefs
    flag_modified(current_user, "preferences")

    audit_service.log(
        db=db,
        action=AuditAction.UPDATE,
        table_name="users",
        record_id=current_user.id,
        user_id=current_user.id,
        old_values=old_target,
        new_values={
            "target_band": prefs.get("target_band"),
            "target_cefr": prefs.get("target_cefr"),
        },
    )

    db.commit()
    db.refresh(current_user)

    # Invalidate recommendation cache
    from app.core.redis import redis_manager
    from datetime import datetime, timezone
    if redis_manager.redis_client:
        try:
            today = datetime.now(timezone.utc).date().isoformat()
            cache_key = f"rec:{current_user.id}:{today}"
            await redis_manager.redis_client.delete(cache_key)
        except Exception as e:
            pass

    # Soft-delete today's recommendation log in the DB so it gets regenerated
    try:
        from app.models.recommendation import RecommendationLog
        now_utc = datetime.now(timezone.utc)
        today_start = now_utc.replace(hour=0, minute=0, second=0, microsecond=0)
        stale_logs = db.query(RecommendationLog).filter(
            RecommendationLog.student_id == current_user.id,
            RecommendationLog.generated_at >= today_start,
            RecommendationLog.deleted_at.is_(None),
        ).all()
        for row in stale_logs:
            row.deleted_at = now_utc
        db.commit()
    except Exception:
        db.rollback()

    return ApiResponse(data=UserResponse.model_validate(current_user, from_attributes=True))

@router.post("", response_model=ApiResponse[UserResponse])
async def create_user(
    user_create: UserCreate,
    background_tasks: BackgroundTasks,
    default_class_id: Optional[UUID] = Query(
        None, 
        description="ID của lớp học mà sinh viên sẽ được tự động gán vào (Enrollment ban đầu)"
    ),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_any_role(UserRole.SYSTEM_ADMIN, UserRole.CENTER_ADMIN, UserRole.OFFICE_ADMIN))
):
    """Create new user (hierarchical admin RBAC)"""
    data = await user_service.create_user(db, user_create, current_user.id, default_class_id=default_class_id, background_tasks=background_tasks, actor=current_user)
    return ApiResponse(data=UserResponse.model_validate(data, from_attributes=True))

@router.post("/bulk", response_model=ApiResponse[List[UserResponse]], status_code=status.HTTP_201_CREATED)
async def bulk_create_users(
    request: BulkImportRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_any_role(UserRole.SYSTEM_ADMIN, UserRole.CENTER_ADMIN))
):
    """Bulk create users from a list with auto-generated passwords and email notifications (admin only)."""
    data = await user_service.bulk_create_users(db, request, current_user.id, actor=current_user)
    return ApiResponse(data=[UserResponse.model_validate(item, from_attributes=True) for item in data])

@router.get("", response_model=PaginationResponse[UserResponse])
async def list_users(
    commons: CommonQueryParams = Depends(),
    role: Optional[UserRole] = Query(None, description="Filter by user role"),
    search: Optional[str] = Query(None, description="Search in name and email"),
    sort_by: Optional[str] = Query("created_at", description="Sort field"),
    sort_order: Optional[str] = Query("desc", description="Sort order: asc or desc"),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_any_role(UserRole.SYSTEM_ADMIN, UserRole.CENTER_ADMIN, UserRole.OFFICE_ADMIN))
):
    """List users with filters (admin only)"""
    data = await user_service.get_list_user(
        commons=commons,
        role=role,
        search=search,
        db=db,
        current_user=current_user,
        sort_by=sort_by,
        sort_order=sort_order,
    )
    return data

@router.get("/overview", response_model=ApiResponse[dict])
async def get_user_overview(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user)
):
    """Get user overview statistics (adapts to student, teacher, or admin)"""
    data = user_service.get_user_overview(db, current_user=current_user)
    return ApiResponse(data=data)

@router.get("/teachers", response_model=ApiResponse[List[TeacherDirectoryItem]])
async def list_teacher_directory(
    search: Optional[str] = Query(None, description="Search teachers by name or email"),
    limit: int = Query(100, ge=1, le=200),
    db: Session = Depends(get_db),
    current_user: User = Depends(
        require_any_role(
            UserRole.TEACHER,
            UserRole.TA,
            UserRole.OFFICE_ADMIN,
            UserRole.CENTER_ADMIN,
            UserRole.SYSTEM_ADMIN,
        )
    ),
):
    """Minimal active teacher directory for teaching workflows (e.g. substitution requests)."""
    query = db.query(User).filter(
        User.deleted_at.is_(None),
        User.role == UserRole.TEACHER,
        User.status == UserStatus.ACTIVE,
    )
    if search:
        search_filter = build_multi_token_ilike_filter(
            search,
            [User.first_name, User.last_name, User.email, User.phone],
        )
        if search_filter is not None:
            query = query.filter(search_filter)
    teachers = (
        query.order_by(User.first_name, User.last_name)
        .limit(limit)
        .all()
    )
    return ApiResponse(
        data=[TeacherDirectoryItem.model_validate(u, from_attributes=True) for u in teachers]
    )

@router.get("/{user_id}", response_model=ApiResponse[UserResponse])
async def get_user(
    user_id: UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_any_role(UserRole.SYSTEM_ADMIN, UserRole.CENTER_ADMIN, UserRole.OFFICE_ADMIN))
):
    """Get user by ID (admin only)"""
    user = await user_service.get(db, user_id)
    if not user:
        raise APIException(
            status_code=404,
            code="USER_NOT_FOUND",
            message="User not found"
        )
    return ApiResponse(data=UserResponse.model_validate(user, from_attributes=True))

@router.get("/me/classes", response_model=ApiResponse[List[ClassWithMembersResponse]])
async def get_my_classes(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    """
    Lấy danh sách lớp mà user hiện tại tham gia
    """
    data = user_service.get_my_classes(db=db, current_user=current_user)
    return ApiResponse(data=[ClassWithMembersResponse.model_validate(item, from_attributes=True) for item in data])

@router.put("/{user_id}", response_model=ApiResponse[UserResponse])
async def update_user(
    user_id: UUID,
    update_form: UserUpdateForm = Depends(),
    avatar_file: Optional[UploadFile] = File(None, description="Avatar image file"),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_any_role(UserRole.SYSTEM_ADMIN, UserRole.CENTER_ADMIN, UserRole.OFFICE_ADMIN))
):
    """Update user (hierarchical admin RBAC)"""
    user_update = update_form.to_update_schema(UserUpdate)
    data = await user_service.update_user(db, user_id, user_update, avatar_file, id_updated_by=current_user.id, actor=current_user)
    return ApiResponse(data=UserResponse.model_validate(data, from_attributes=True))


@router.delete("/{user_id}", response_model=ApiResponse[str])
async def delete_user(
    user_id: UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_any_role(UserRole.SYSTEM_ADMIN, UserRole.CENTER_ADMIN))
):
    """Soft-delete user (hierarchical admin RBAC)"""
    await user_service.delete_user(db, user_id, actor=current_user)
    return ApiResponse(data="Deleted successfully", message="Đã xóa người dùng thành công.")