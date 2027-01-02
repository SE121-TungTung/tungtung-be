import logging
from datetime import datetime, date, timedelta, timezone
from typing import Optional, List
from uuid import UUID
import uuid

from fastapi import HTTPException, status, BackgroundTasks, UploadFile
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload
from sqlalchemy import func, or_, select

from app.services.base import BaseService
from app.core.config import settings
from app.core.email_validators import normalize_and_validate_email
from app.core.exceptions import APIException
from app.core.search import build_multi_token_ilike_filter
from app.core.otp_store import OTP_TTL_SECONDS, password_setup_otp_store, registration_otp_store
from app.core.security import (
    verify_password,
    get_password_hash,
    create_password_reset_token,
    verify_password_reset_token,
)
from app.core.supabase_auth import verify_supabase_access_token
from app.dependencies import generate_strong_password, CommonQueryParams

from app.models.user import User, UserRole, UserStatus
from app.models.lead import Lead, LeadStatus
from app.models.audit_log import AuditAction
from app.models.notification import NotificationPriority, NotificationType
from app.models.academic import (
    Class,
    Course,
    ClassEnrollment,
    EnrollmentStatus,
    ClassStatus,
)
from app.models.test import TestAttempt, Test, AttemptStatus
from app.models.session_attendance import ClassSession, SessionStatus, AttendanceRecord

from app.schemas.system.user import (
    UserCreate,
    UserUpdate,
    UserPasswordUpdate,
    BulkImportRequest,
    UserResponse
)
from app.schemas.system.token import RegisterRequest
from app.schemas.base_schema import PaginationMetadata, PaginationResponse
from app.schemas.system.notification import NotificationCreate

from app.repositories.user import user_repository

from app.services.infra.email_service import email_service
from app.services.system.audit_log_service import audit_service
from app.services.system.notification_service import notification_service
from app.services.infra import cloudinary

logger = logging.getLogger(__name__)


class UserService(BaseService):
    def __init__(self):
        super().__init__(user_repository)
        self.repository = user_repository
    
    _CENTER_ADMIN_MANAGED_ROLES = frozenset({
        UserRole.OFFICE_ADMIN,
        UserRole.TEACHER,
        UserRole.TA,
        UserRole.STUDENT,
        UserRole.GUEST,
        UserRole.GUEST_STUDENT,
    })
    _OFFICE_ADMIN_MANAGED_ROLES = frozenset({
        UserRole.TEACHER,
        UserRole.TA,
        UserRole.STUDENT,
        UserRole.GUEST,
        UserRole.GUEST_STUDENT,
    })

    def assert_can_manage_user(
        self,
        actor: User,
        target_role: UserRole,
        target_user_id: Optional[uuid.UUID] = None,
        action: str = "update",
    ) -> None:
        """Enforce hierarchical RBAC rules for user CRUD actions."""
        if actor.role == UserRole.SYSTEM_ADMIN:
            if action == "delete" and target_user_id is not None and target_user_id == actor.id:
                raise APIException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    code="CANNOT_DELETE_SELF",
                    message="Không thể tự xóa tài khoản đang đăng nhập.",
                )
            return

        if actor.role == UserRole.CENTER_ADMIN:
            if action == "update" and target_user_id is not None and target_user_id == actor.id:
                return
            if action == "delete" and target_user_id is not None and target_user_id == actor.id:
                raise APIException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    code="CANNOT_DELETE_SELF",
                    message="Không thể tự xóa tài khoản đang đăng nhập.",
                )
            if target_role in self._CENTER_ADMIN_MANAGED_ROLES:
                return
            raise APIException(
                status_code=status.HTTP_403_FORBIDDEN,
                code="INSUFFICIENT_ROLE_HIERARCHY",
                message="Quản lý trung tâm không có quyền tạo, chỉnh sửa hoặc xóa tài khoản Quản trị cấp cao.",
            )

        if actor.role == UserRole.OFFICE_ADMIN:
            if action == "update" and target_user_id is not None and target_user_id == actor.id:
                return
            if action in ("create", "update") and target_role in self._OFFICE_ADMIN_MANAGED_ROLES:
                return
            raise APIException(
                status_code=status.HTTP_403_FORBIDDEN,
                code="INSUFFICIENT_ROLE_HIERARCHY",
                message="Admin văn phòng không có quyền thao tác trên nhóm tài khoản quản trị.",
            )

        raise APIException(
            status_code=status.HTTP_403_FORBIDDEN,
            code="FORBIDDEN",
            message="Bạn không có quyền thực hiện thao tác này.",
        )

    async def create_user(self, db: Session, user_create: UserCreate, created_by: Optional[uuid.UUID] = None, default_class_id: Optional[uuid.UUID] = None, background_tasks: BackgroundTasks = None, actor: Optional[User] = None) -> User:
        try:
            if actor is not None:
                self.assert_can_manage_user(actor, user_create.role, action="create")

            # Check if a non-deleted user already exists
            existing_user = self.repository.get_by_email(db, user_create.email)
            if existing_user:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Email already registered"
                )

            # If there's a soft-deleted user with the same email, proceed to
            # create a new user with a new identity and leave the old row alone.
            deleted_conflict = db.query(User).filter(User.email == user_create.email, User.deleted_at.isnot(None)).first()
            if deleted_conflict:
                logger.info(
                    "Creating new user with email %s while a soft-deleted user exists (id=%s). Keeping old record.",
                    user_create.email,
                    deleted_conflict.id
                )
            
            password = generate_strong_password()
            print(f"Generated password for {user_create.email}: {password}")

            user_data = user_create.model_dump()
            user_data["password_hash"] = get_password_hash(password)
            user_data["created_by"] = created_by
            user_data["updated_by"] = created_by
            
            new_user = self.repository.create_user(db, user_data, default_class_id=default_class_id)
            
            full_name = f"{new_user.first_name} {new_user.last_name}"

            if background_tasks:
                background_tasks.add_task(
                    email_service.send_account_creation_email,
                    new_user.email,
                    full_name,
                    password,
                    new_user.role.value
                )
            
            audit_service.log(
                db=db,
                user_id=created_by,
                action=AuditAction.CREATE,
                table_name="users",
                record_id=new_user.id,
                old_values=None,
                new_values={
                    "email": new_user.email,
                    "role": new_user.role.value,
                    "status": new_user.status,
                    "created_by": str(created_by) if created_by else None
                }
            )

            await notification_service.send_notification(
                db=db,
                noti_info=NotificationCreate(
                    user_id=new_user.id,
                    title="Tài khoản đã được tạo",
                    content="Tài khoản của bạn đã được tạo thành công. Vui lòng kiểm tra email để nhận thông tin đăng nhập.",
                    notification_type=NotificationType.SYSTEM_ALERT,
                    priority=NotificationPriority.NORMAL,
                    action_url="/login"
                )
            )
            db.commit()
            return new_user
        except Exception as e:
            raise e
        
    async def bulk_create_users(self, db: Session, request: BulkImportRequest, created_by: Optional[uuid.UUID] = None, actor: Optional[User] = None) -> List[User]:
        """Bulk create users, generate password and send email for each."""
        if actor is not None:
            for user_data_in in request.users:
                self.assert_can_manage_user(actor, user_data_in.role, action="create")

        created_users = []
         
        # Lặp qua danh sách users từ request.users
        for user_data_in in request.users: # <-- Lặp trên request.users
            try:
                # 1. Check if user already exists
                existing_user = self.repository.get_by_email(db, user_data_in.email)
                if existing_user:
                    print(f"User {user_data_in.email} skipped: Already registered.")
                    continue

                # 2. TẠO VÀ KIỂM TRA MẬT KHẨU
                raw_password = generate_strong_password()
                hashed_password = get_password_hash(raw_password)
                print(f"Generated password for {user_data_in.email}: {raw_password}")

                # Dùng jsonable_encoder để chuyển đổi Pydantic sang Dict
                user_data = user_data_in.model_dump(
                    exclude_unset=True, 
                    exclude={'class_id'}
                )
                user_data.update({
                    "password_hash": hashed_password,
                    "must_change_password": True, 
                    "created_by": created_by,
                    "updated_by": created_by
                })
                
                # 3. TẠO USER
                new_user = self.repository.create_user(db, user_data, default_class_id=user_data_in.class_id)
                created_users.append(new_user)
                
                # 4. GỬI EMAIL
                full_name = f"{new_user.first_name} {new_user.last_name}"
                await email_service.send_account_creation_email(new_user.email, full_name, raw_password, new_user.role)
                audit_service.log(
                    db=db,
                    user_id=created_by,
                    action=AuditAction.CREATE,
                    table_name="users",
                    record_id=new_user.id,
                    old_values=None,
                    new_values={
                        "email": new_user.email,
                        "role": new_user.role.value,
                        "status": new_user.status,
                        "created_by": str(created_by) if created_by else None
                    }
                )
                await notification_service.send_notification(
                    db=db,
                    noti_info=NotificationCreate(
                        user_id=new_user.id,
                        title="Tài khoản đã được tạo",
                        content="Tài khoản của bạn đã được tạo. Vui lòng kiểm tra email để nhận mật khẩu đăng nhập.",
                        notification_type=NotificationType.SYSTEM_ALERT,
                        priority=NotificationPriority.NORMAL,
                        action_url="/login"
                    )
                )
            except Exception as e:
                print(f"Error creating user {user_data_in.email}: {e}")
                # Tiếp tục vòng lặp

        db.commit()
        return created_users
    
    async def create_guest_user(self, db: Session) -> User:
        """
        Tạo tài khoản Guest tạm thời (không cần đăng ký).
        - email: guest_{uuid8}@temp.tungtung.local
        - role: GUEST, status: ACTIVE
        - preferences.guest_expires_at: now + 30 ngày (dùng cho cron xóa)
        - Không gửi email, không yêu cầu thay đổi mật khẩu
        """
        uid = str(uuid.uuid4())[:8]
        temp_email = f"guest_{uid}@temp.tungtung.local"
        raw_password = generate_strong_password(16)
        expires_at = (datetime.utcnow() + timedelta(days=30)).isoformat()

        user_data = {
            "email": temp_email,
            "password_hash": get_password_hash(raw_password),
            "role": UserRole.GUEST,
            "status": UserStatus.ACTIVE,
            "first_name": "Guest",
            "last_name": uid,
            "is_first_login": False,
            "must_change_password": False,
            "preferences": {"guest_expires_at": expires_at},
        }

        new_user = self.repository.create_user(db, user_data, default_class_id=None)
        db.commit()
        db.refresh(new_user)
        return new_user

    @staticmethod
    def _split_full_name(full_name: str) -> tuple[str, str]:
        """Split full name into non-empty (first_name, last_name) compatible with User schema (<= 100 chars)."""
        cleaned = " ".join((full_name or "").strip().split())
        if not cleaned:
            return "User", "-"

        parts = cleaned.split(" ", 1)
        if len(parts) > 1:
            first_name = parts[1][:100].strip()
            last_name = parts[0][:100].strip()
            return first_name or last_name or "User", last_name or "-"

        single = cleaned[:100].strip() or "User"
        return single, "-"

    async def request_registration_otp(self, db: Session, email: str, full_name: str) -> dict:
        """Issue and email a 6-digit registration OTP unless EMAIL_VERIFICATION_MODE is bypass."""
        normalized_email = normalize_and_validate_email(email)
        if self.repository.get_by_email(db, normalized_email):
            raise APIException(
                status_code=status.HTTP_409_CONFLICT,
                code="EMAIL_ALREADY_REGISTERED",
                message="Email này đã được đăng ký. Vui lòng đăng nhập.",
            )

        mode = (settings.EMAIL_VERIFICATION_MODE or "sandbox").strip().lower()
        if mode == "bypass":
            return {
                "sent": False,
                "sandbox_mode": False,
                "mode": "bypass",
                "expires_in_seconds": 0,
            }

        otp_code = await registration_otp_store.issue_otp(normalized_email)
        try:
            sent = await email_service.send_registration_otp_email(
                email=normalized_email,
                full_name=full_name.strip(),
                otp_code=otp_code,
                expires_minutes=OTP_TTL_SECONDS // 60,
            )
        except Exception:
            await registration_otp_store.revoke_otp(normalized_email)
            raise

        if not sent:
            await registration_otp_store.revoke_otp(normalized_email)
            raise APIException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                code="EMAIL_DELIVERY_FAILED",
                message="Không thể gửi email mã xác thực OTP lúc này. Vui lòng thử lại sau.",
            )

        return {
            "sent": True,
            "sandbox_mode": mode == "sandbox",
            "mode": mode,
            "expires_in_seconds": OTP_TTL_SECONDS,
        }

    async def register_guest_student(self, db: Session, payload: RegisterRequest) -> User:
        """Self-register a new GUEST_STUDENT account, verify OTP if enabled, and claim guest attempts."""
        normalized_email = normalize_and_validate_email(payload.email)
        if self.repository.get_by_email(db, normalized_email):
            raise APIException(
                status_code=status.HTTP_409_CONFLICT,
                code="EMAIL_ALREADY_REGISTERED",
                message="Email này đã được đăng ký. Vui lòng đăng nhập.",
            )

        mode = (settings.EMAIL_VERIFICATION_MODE or "sandbox").strip().lower()
        requires_otp = mode != "bypass"
        if requires_otp:
            if not payload.otp_code:
                raise APIException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    code="OTP_REQUIRED",
                    message="Vui lòng nhập mã OTP xác thực email.",
                )
            await registration_otp_store.verify_otp(normalized_email, payload.otp_code)

        first_name, last_name = self._split_full_name(payload.full_name)
        user_data = {
            "email": normalized_email,
            "first_name": first_name,
            "last_name": last_name,
            "phone": payload.phone,
            "password_hash": get_password_hash(payload.password),
            "role": UserRole.GUEST_STUDENT,
            "status": UserStatus.ACTIVE,
            "auth_provider": "local",
            "is_first_login": False,
            "must_change_password": False,
        }
        try:
            user = self.repository.create_user(db, user_data, default_class_id=None)

            db.add(
                Lead(
                    full_name=payload.full_name.strip()[:200],
                    email=normalized_email,
                    phone=payload.phone,
                    user_id=user.id,
                    guest_session_id=payload.guest_session_id,
                    source="self_register",
                    status=LeadStatus.NEW,
                )
            )
            self.claim_guest_attempts(db, user.id, payload.guest_session_id, commit=False)
            db.commit()
        except IntegrityError:
            db.rollback()
            if self.repository.get_by_email(db, normalized_email):
                raise APIException(
                    status_code=status.HTTP_409_CONFLICT,
                    code="EMAIL_ALREADY_REGISTERED",
                    message="Email này đã được đăng ký. Vui lòng đăng nhập.",
                )
            raise

        if requires_otp:
            await registration_otp_store.consume_otp(normalized_email)

        db.refresh(user)
        return user

    async def authenticate_supabase_oauth(
        self,
        db: Session,
        supabase_access_token: str,
        guest_session_id: Optional[str] = None,
    ) -> User:
        """Verify Supabase Google OAuth token, resolve or provision User + Lead, and claim guest attempts."""
        claims = await verify_supabase_access_token(supabase_access_token)

        def _apply_existing_oauth_login(existing_user: User) -> User:
            is_active = (
                existing_user.status == UserStatus.ACTIVE
                or getattr(existing_user.status, "value", None) == UserStatus.ACTIVE.value
            )
            if not is_active:
                raise APIException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    code="ACCOUNT_INACTIVE",
                    message="Account is not active",
                )
            if not existing_user.supabase_uid:
                existing_user.supabase_uid = claims.sub
            existing_user.last_login = datetime.now(timezone.utc)
            existing_user.failed_login_attempts = 0
            self.claim_guest_attempts(db, existing_user.id, guest_session_id, commit=False)
            db.commit()
            db.refresh(existing_user)
            return existing_user

        user_by_uid = self.repository.get_by_supabase_uid(db, claims.sub)
        user_by_email = None if user_by_uid else self.repository.get_by_email(db, claims.email)
        user = user_by_uid or user_by_email

        if user:
            if (
                user_by_email is not None
                and not user.supabase_uid
                and (getattr(user, "preferences", None) or {}).get("oauth_google_unlinked")
            ):
                raise APIException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    code="GOOGLE_LINK_DISABLED",
                    message="Tài khoản này đã hủy liên kết Google. Vui lòng đăng nhập bằng mật khẩu và liên kết lại trong Hồ sơ.",
                )
            return _apply_existing_oauth_login(user)

        display_name = (claims.full_name or claims.email.split("@", 1)[0]).strip()[:200]
        first_name, last_name = self._split_full_name(display_name)
        user_data = {
            "email": claims.email,
            "password_hash": None,
            "supabase_uid": claims.sub,
            "auth_provider": "google",
            "avatar_url": claims.avatar_url,
            "first_name": first_name,
            "last_name": last_name,
            "role": UserRole.GUEST_STUDENT,
            "status": UserStatus.ACTIVE,
            "is_first_login": False,
            "must_change_password": False,
            "last_login": datetime.now(timezone.utc),
        }
        try:
            user = self.repository.create_user(db, user_data, default_class_id=None)
            db.add(
                Lead(
                    full_name=display_name or f"{first_name} {last_name}".strip(),
                    email=claims.email,
                    user_id=user.id,
                    guest_session_id=guest_session_id,
                    source="oauth_supabase",
                    status=LeadStatus.NEW,
                )
            )
            self.claim_guest_attempts(db, user.id, guest_session_id, commit=False)
            db.commit()
            db.refresh(user)
            return user
        except IntegrityError:
            db.rollback()
            existing_user = (
                self.repository.get_by_supabase_uid(db, claims.sub)
                or self.repository.get_by_email(db, claims.email)
            )
            if not existing_user:
                raise
            logger.info(
                "Resolved concurrent Supabase OAuth provisioning race for email=%s",
                claims.email,
            )
            return _apply_existing_oauth_login(existing_user)

    def claim_guest_attempts(
        self,
        db: Session,
        user_id: uuid.UUID,
        guest_session_id: Optional[str],
        commit: bool = True,
    ) -> int:
        """Link anonymous guest TestAttempt records to an authenticated user."""
        if not guest_session_id:
            return 0

        guest_attempts = (
            db.query(TestAttempt)
            .filter(
                TestAttempt.guest_session_id == guest_session_id,
                TestAttempt.student_id.is_(None),
            )
            .order_by(TestAttempt.started_at.asc(), TestAttempt.created_at.asc())
            .all()
        )
        if not guest_attempts:
            return 0

        test_ids = list({attempt.test_id for attempt in guest_attempts})
        max_rows = (
            db.query(
                TestAttempt.test_id,
                func.max(TestAttempt.attempt_number),
            )
            .filter(
                TestAttempt.student_id == user_id,
                TestAttempt.test_id.in_(test_ids),
            )
            .group_by(TestAttempt.test_id)
            .all()
        )
        next_attempt_by_test = {
            test_id: int(max_num or 0) + 1
            for test_id, max_num in max_rows
        }

        for attempt in guest_attempts:
            next_num = next_attempt_by_test.get(attempt.test_id, 1)
            attempt.student_id = user_id
            attempt.attempt_number = next_num
            next_attempt_by_test[attempt.test_id] = next_num + 1

        db.flush()
        if commit:
            db.commit()
        return len(guest_attempts)

    def authenticate_user_sync(self, db: Session, email: str, password: str) -> Optional[User]:
        existing = self.repository.get_by_email(db, email)
        if (
            existing
            and existing.password_hash is None
            and (
                existing.status == UserStatus.ACTIVE
                or getattr(existing.status, "value", None) == UserStatus.ACTIVE.value
            )
        ):
            raise APIException(
                status_code=status.HTTP_400_BAD_REQUEST,
                code="OAUTH_ONLY_ACCOUNT",
                message="Tài khoản này đăng nhập bằng Google. Vui lòng tiếp tục với Google hoặc dùng Quên mật khẩu để thiết lập mật khẩu.",
            )

        user = self.repository.authenticate(db, email, password)
        if not user:
            return None

        # Update last login
        user.last_login = datetime.now()
        user.failed_login_attempts = 0

        audit_service.log(
            db=db,
            user_id=user.id,
            action=AuditAction.LOGIN,
            table_name="users",
            record_id=user.id,
            old_values=None,
            new_values={
                "last_login": user.last_login.isoformat()
            }
        )
        db.commit()
        return user

    async def authenticate_user(self, db: Session, email: str, password: str) -> Optional[User]:
        return self.authenticate_user_sync(db, email, password)
    
    async def get_user_by_email(self, db: Session, email: str) -> Optional[User]:
        return self.repository.get_by_email(db, email)
    
    async def get_list_user(
        self,
        commons: CommonQueryParams,
        role: Optional[UserRole],
        search: Optional[str],
        db: Session,
        current_user: User,
        sort_by: Optional[str] = "created_at",
        sort_order: Optional[str] = "desc",
    ) -> PaginationResponse:

        query = db.query(User).filter(User.deleted_at.is_(None))

        if search:
            search_filter = build_multi_token_ilike_filter(
                search,
                [User.first_name, User.last_name, User.email, User.phone],
            )
            if search_filter is not None:
                query = query.filter(search_filter)

        if role:
            query = query.filter(User.role == role)

        sort_map = {
            "createdAt": User.created_at,
            "created_at": User.created_at,
            "firstName": User.first_name,
            "first_name": User.first_name,
            "email": User.email,
            "role": User.role,
            "status": User.status,
        }
        order_col = sort_map.get(sort_by or "created_at", User.created_at)
        if (sort_order or "desc").lower() == "asc":
            query = query.order_by(order_col.asc(), User.id.asc())
        else:
            query = query.order_by(order_col.desc(), User.id.asc())

        total = query.count()

        users = query.offset(commons.skip).limit(commons.limit).all()

        user_responses = [UserResponse.model_validate(user) for user in users]
        total_pages = (total + commons.limit - 1) // commons.limit
        meta = PaginationMetadata(
            page=commons.page,
            limit=commons.limit,
            total=total,
            total_pages=total_pages
        )
        
        return PaginationResponse(
            data=user_responses, 
            meta=meta
        )
    
    async def update_user(self, db: Session, user_id: uuid.UUID, user_update: UserUpdate, avatar_file: Optional[UploadFile], id_updated_by, actor: Optional[User] = None) -> User:
        user = await self.get(db, user_id)
        if not user:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="User not found"
            )
        if actor is not None and actor.id != user.id:
            self.assert_can_manage_user(actor, user.role, target_user_id=user.id, action="update")
        
        if avatar_file:
            try:
                # Gọi File Service để upload lên Cloudinary
                upload_result = await cloudinary.upload_and_save_metadata(
                    db=db, 
                    uploaded_file=avatar_file, 
                    user_id=user_id,
                    folder="user_avatars"
                )
                
                avatar_url = upload_result.file_path 

                # Tùy chọn: Xóa avatar cũ khỏi Cloudinary nếu cần
                # if user.avatar_url:
                #     file_service.delete_file_by_url(user.avatar_url) 
                
                update_data = user_update.model_dump(exclude_unset=True)
                update_data['avatar_url'] = avatar_url
                
            except HTTPException as e:
                raise HTTPException(status_code=400, detail=f"Failed to upload avatar: {e.detail}")
        
        else:
            update_data = user_update.model_dump(exclude_unset=True)
        update_data["updated_by"] = id_updated_by
        
        old_values = {
            "first_name": user.first_name,
            "last_name": user.last_name,
            "avatar_url": user.avatar_url,
            "status": user.status
        }
        audit_service.log(
            db=db,
            user_id=id_updated_by,
            action=AuditAction.UPDATE,
            table_name="users",
            record_id=user.id,
            old_values=old_values,
            new_values=update_data
        )

        if "status" in update_data or "role" in update_data:
            await notification_service.send_notification(
                db=db,
                noti_info=NotificationCreate(
                    user_id=user.id,
                    title="Thông tin tài khoản đã được cập nhật",
                    content="Quản trị viên đã cập nhật trạng thái hoặc quyền của tài khoản bạn.",
                    notification_type=NotificationType.SYSTEM_ALERT,
                    priority=NotificationPriority.NORMAL,
                    action_url="/profile"
                )
            )


        updated_user = self.repository.update(db, db_obj=user, obj_in=update_data)

        # Two-way sync: if teacher_type / contract_type changed and a custom payroll override exists, keep contract_type aligned
        if "teacher_type" in update_data or "contract_type" in update_data:
            from app.models.kpi import TeacherPayrollConfig
            from app.services.kpi.payroll_service import derive_payroll_contract_type

            payroll_cfg = (
                db.query(TeacherPayrollConfig)
                .filter(TeacherPayrollConfig.teacher_id == updated_user.id)
                .first()
            )
            if payroll_cfg is not None:
                derived_contract = derive_payroll_contract_type(updated_user)
                if payroll_cfg.contract_type != derived_contract:
                    payroll_cfg.contract_type = derived_contract
                    db.commit()

        return updated_user

    async def delete_user(self, db: Session, user_id: uuid.UUID, actor: User) -> None:
        user = (
            db.query(User)
            .filter(User.id == user_id, User.deleted_at.is_(None))
            .first()
        )
        if not user:
            raise APIException(
                status_code=status.HTTP_404_NOT_FOUND,
                code="USER_NOT_FOUND",
                message="Không tìm thấy người dùng.",
            )
        self.assert_can_manage_user(actor, user.role, target_user_id=user.id, action="delete")

        old_values = {
            "email": user.email,
            "role": user.role.value,
            "status": user.status.value if hasattr(user.status, "value") else str(user.status),
        }
        user.deleted_at = datetime.now(timezone.utc)
        user.status = UserStatus.INACTIVE
        user.updated_by = actor.id

        audit_service.log(
            db=db,
            user_id=actor.id,
            action=AuditAction.DELETE,
            table_name="users",
            record_id=user.id,
            old_values=old_values,
            new_values={"status": UserStatus.INACTIVE.value, "deleted_at": user.deleted_at.isoformat()},
        )
        db.commit()
    
    async def change_password(self, db: Session, user: User, password_update: UserPasswordUpdate) -> User:
        if not user.password_hash:
            raise APIException(
                status_code=status.HTTP_400_BAD_REQUEST,
                code="OAUTH_ONLY_ACCOUNT",
                message="Tài khoản này đăng nhập bằng Google và chưa có mật khẩu. Vui lòng dùng Quên mật khẩu để thiết lập mật khẩu.",
            )
        # Verify current password
        if not verify_password(password_update.current_password, user.password_hash):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Incorrect current password"
            )
        
        updated_user = self.repository.update_password(db, user, password_update.new_password)
        db.commit()
        return updated_user

    async def request_password_setup_otp(self, db: Session, user: User) -> dict:
        """Issue and send OTP for an OAuth-only account to set its initial password."""
        if user.password_hash:
            raise APIException(
                status_code=status.HTTP_400_BAD_REQUEST,
                code="PASSWORD_ALREADY_SET",
                message="Tài khoản đã có mật khẩu. Vui lòng dùng chức năng Đổi mật khẩu.",
            )
        otp = await password_setup_otp_store.issue_otp(user.email)
        try:
            sent = await email_service.send_password_setup_otp_email(
                email=user.email,
                full_name=f"{user.first_name} {user.last_name}".strip(),
                otp_code=otp,
                expires_minutes=OTP_TTL_SECONDS // 60,
            )
        except Exception:
            await password_setup_otp_store.revoke_otp(user.email)
            raise
        if not sent:
            await password_setup_otp_store.revoke_otp(user.email)
            raise APIException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                code="EMAIL_DELIVERY_FAILED",
                message="Không thể gửi email mã xác thực lúc này. Vui lòng thử lại sau.",
            )
        return {"sent": True, "expires_in_seconds": OTP_TTL_SECONDS}

    async def confirm_password_setup(
        self,
        db: Session,
        user: User,
        otp_code: str,
        new_password: str,
    ) -> User:
        """Verify OTP and set initial password on an OAuth-only account."""
        if user.password_hash:
            raise APIException(
                status_code=status.HTTP_400_BAD_REQUEST,
                code="PASSWORD_ALREADY_SET",
                message="Tài khoản đã có mật khẩu. Vui lòng dùng chức năng Đổi mật khẩu.",
            )
        await password_setup_otp_store.verify_otp(user.email, otp_code)
        updated = self.repository.update_password(db, user, new_password)
        db.commit()
        await password_setup_otp_store.consume_otp(user.email)
        db.refresh(updated)
        return updated

    async def link_google_account(
        self,
        db: Session,
        user: User,
        supabase_access_token: str,
    ) -> User:
        """Link a verified Google OAuth identity to the current authenticated user."""
        claims = await verify_supabase_access_token(supabase_access_token)
        owner = self.repository.get_by_supabase_uid(db, claims.sub)
        if owner and owner.id != user.id:
            raise APIException(
                status_code=status.HTTP_409_CONFLICT,
                code="GOOGLE_ALREADY_LINKED",
                message="Tài khoản Google này đã được liên kết với một tài khoản TungTung khác.",
            )
        if user.supabase_uid and user.supabase_uid != claims.sub:
            raise APIException(
                status_code=status.HTTP_409_CONFLICT,
                code="GOOGLE_LINK_CONFLICT",
                message="Tài khoản của bạn đang liên kết với một Google khác. Vui lòng hủy liên kết trước.",
            )
        email_owner = self.repository.get_by_email(db, claims.email)
        if email_owner and email_owner.id != user.id:
            raise APIException(
                status_code=status.HTTP_409_CONFLICT,
                code="GOOGLE_EMAIL_IN_USE",
                message="Email Google này đang thuộc về một tài khoản TungTung khác.",
            )
        user.supabase_uid = claims.sub
        prefs = dict(user.preferences or {})
        prefs.pop("oauth_google_unlinked", None)
        user.preferences = prefs
        db.commit()
        db.refresh(user)
        return user

    async def unlink_google_account(self, db: Session, user: User) -> User:
        """Unlink Google OAuth identity from the current user if a local password exists."""
        if not user.supabase_uid:
            raise APIException(
                status_code=status.HTTP_400_BAD_REQUEST,
                code="GOOGLE_NOT_LINKED",
                message="Tài khoản chưa liên kết Google.",
            )
        if not user.password_hash:
            raise APIException(
                status_code=status.HTTP_400_BAD_REQUEST,
                code="PASSWORD_REQUIRED_BEFORE_UNLINK",
                message="Vui lòng đặt mật khẩu trước khi hủy liên kết Google để tránh mất quyền truy cập.",
            )
        user.supabase_uid = None
        user.preferences = {**(user.preferences or {}), "oauth_google_unlinked": True}
        db.commit()
        db.refresh(user)
        return user
    
    async def request_password_reset(self, db: Session, email: str) -> bool:
        """Request password reset - send email with token"""
        user = self.repository.get_by_email(db, email)
        
        # Don't reveal if user exists or not for security
        if not user:
            # Still return success to prevent email enumeration
            return False
        
        # Create reset token without committing until email delivery succeeds
        reset_token = create_password_reset_token(user.email, db, commit=False)
        
        try:
            sent = await email_service.send_password_reset_email(
                email=user.email,
                username=f"{user.first_name} {user.last_name}",
                reset_token=reset_token
            )
        except Exception:
            db.rollback()
            raise

        if not sent:
            db.rollback()
            raise APIException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                code="EMAIL_DELIVERY_FAILED",
                message="Không thể gửi email đặt lại mật khẩu lúc này. Vui lòng thử lại sau.",
            )

        db.commit()
        return True
    
    async def reset_password(
        self, 
        db: Session, 
        token: str, 
        new_password: str
    ) -> User:
        """Reset password using token"""
        # Verify token and mark it used in the same transaction
        email = verify_password_reset_token(token, db, mark_used=True)
        if not email:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid or expired reset token"
            )
        
        # Get user
        user = self.repository.get_by_email(db, email)
        if not user:
            db.rollback()
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="User not found"
            )
        
        # Update password
        user.password_hash = get_password_hash(new_password)
        user.must_change_password = False
        user.is_first_login = False
        user.updated_at = datetime.now(timezone.utc)

        await notification_service.send_notification(
            db=db,
            noti_info=NotificationCreate(
                user_id=user.id,
                title="Mật khẩu đã được thay đổi",
                content="Mật khẩu tài khoản của bạn vừa được thay đổi thành công. Nếu không phải bạn thực hiện, hãy liên hệ hỗ trợ ngay.",
                notification_type=NotificationType.SYSTEM_ALERT,
                priority=NotificationPriority.HIGH,
                action_url="/change-password"
            )
        )

        db.commit()
        db.refresh(user)
        
        return user
    
    async def logout(self, refresh_token: Optional[str] = None) -> bool:
        """Logout the current user. If a refresh token is provided, revoke it so it cannot be used to obtain new access tokens.
        Note: This uses an in-memory revocation list; in production consider persisting revocations (Redis/DB)."""
        from app.core.security import revoke_refresh_token

        if refresh_token:
            revoked = revoke_refresh_token(refresh_token)
            if not revoked:
                # Invalid refresh token provided
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid refresh token")
            return True

        # If no refresh token provided, there's nothing to revoke on server side.
        # Clients should delete tokens locally (e.g., from cookies/localStorage).
        return True
    
    async def get_users_by_role(self, db: Session, role: UserRole, skip: int = 0, limit: int = 100) -> List[User]:
        return self.repository.get_users_by_role(db, role, skip, limit)
    
    async def search_users(self, db: Session, query: str, skip: int = 0, limit: int = 100) -> List[User]:
        return self.repository.search_users(db, query, skip, limit)
    
    async def get_all(self, db: Session, skip: int = 0, limit: int = 100) -> List[User]:
        return self.repository.get_all(db, skip, limit)
    
    def get_my_classes(self, db: Session, current_user: User):
        class_ids: set = set()

        # Student
        enrollments = (
            db.query(ClassEnrollment)
            .filter(
                ClassEnrollment.student_id == current_user.id,
                ClassEnrollment.deleted_at.is_(None)
            )
            .all()
        )

        for enrollment in enrollments:
            class_ids.add(enrollment.class_id)

        # Teacher (main, substitute, or TA)
        from app.services.academic.class_status import (
            compute_effective_class_status,
            teacher_class_membership_filter,
        )

        teaching_classes = (
            db.query(Class)
            .filter(
                teacher_class_membership_filter(current_user.id),
                Class.deleted_at.is_(None)
            )
            .all()
        )

        for class_ in teaching_classes:
            class_ids.add(class_.id)

        if not class_ids:
            return []
        
        classes = (
            db.query(Class)
            .options(
                joinedload(Class.course),
                joinedload(Class.room)
            )
            .filter(
                Class.id.in_(list(class_ids)),
                Class.deleted_at.is_(None)
            )
            .all()
        )

        result = []

        today = date.today()
        for class_ in classes:
            classmates = (
                db.query(User)
                .join(ClassEnrollment, ClassEnrollment.student_id == User.id)
                .filter(
                    ClassEnrollment.class_id == class_.id,
                    User.deleted_at.is_(None),
                    ClassEnrollment.deleted_at.is_(None)
                )
                .all()
            )

            sessions = (
                db.query(ClassSession)
                .filter(ClassSession.class_id == class_.id)
                .order_by(ClassSession.session_date, ClassSession.start_time)
                .all()
            )

            # If current user is a student, check which sessions they checked in
            checked_in_session_ids = set()
            if current_user.role == UserRole.STUDENT:
                records = (
                    db.query(AttendanceRecord.session_id)
                    .filter(
                        AttendanceRecord.student_id == current_user.id,
                        AttendanceRecord.session_id.in_([s.id for s in sessions])
                    )
                    .all()
                )
                checked_in_session_ids = {r[0] for r in records}

            for s in sessions:
                s.student_checked_in = (s.id in checked_in_session_ids) if current_user.role == UserRole.STUDENT else None

            result.append({
                "id": class_.id,
                "name": class_.name,
                "start_date": class_.start_date,
                "end_date": class_.end_date,
                "status": class_.status,
                "effective_status": compute_effective_class_status(
                    class_.status, class_.start_date, class_.end_date, today=today
                ),
                "course_name": class_.course.name if class_.course else None,
                "room_name": class_.room.name if class_.room else None,
                "teacher": {
                    "id": class_.teacher.id if class_.teacher else None,
                    "full_name": (
                        f"{class_.teacher.first_name} {class_.teacher.last_name}"
                        if class_.teacher else None
                    ),
                    "email": class_.teacher.email if class_.teacher else None,
                    "avatar_url": class_.teacher.avatar_url if class_.teacher and class_.teacher.avatar_url else None
                },
                "students": [
                    {
                        "id": student.id,
                        "full_name": f"{student.first_name} {student.last_name}",
                        "email": student.email,
                        "avatar_url": student.avatar_url if student.avatar_url else None
                    }
                    for student in classmates if student.id != current_user.id
                ],
                "sessions": sessions
            })

        return result
    
    def get_user_overview(self, db: Session, current_user: User) -> dict:
        role = current_user.role
        today = date.today()

        if role == UserRole.STUDENT:
            return self._get_student_stats(db, current_user.id, today)
        elif role in [UserRole.TEACHER, UserRole.TA]:
            return self._get_teacher_stats(db, current_user.id, today)
        elif role in [UserRole.OFFICE_ADMIN, UserRole.CENTER_ADMIN]:
            return self._get_center_admin_stats(db, today)
        elif role == UserRole.SYSTEM_ADMIN:
            return self._get_system_admin_stats(db)
        
        return {}

    _OPERATIONAL_CLASS_STATUSES = (
        ClassStatus.ACTIVE,
        ClassStatus.ONGOING,
        ClassStatus.OPEN,
    )

    def _get_student_stats(self, db: Session, student_id: UUID, today: date) -> dict:
        active_courses_count = (
            db.query(ClassEnrollment)
            .filter(ClassEnrollment.student_id == student_id, ClassEnrollment.status == EnrollmentStatus.ACTIVE)
            .count()
        )

        upcoming_sessions_count = (
            db.query(ClassSession)
            .join(Class, ClassSession.class_id == Class.id)
            .join(ClassEnrollment, ClassEnrollment.class_id == Class.id)
            .filter(
                ClassEnrollment.student_id == student_id,
                ClassEnrollment.status == EnrollmentStatus.ACTIVE,
                ClassSession.session_date >= today,
                ClassSession.status == SessionStatus.SCHEDULED
            )
            .count()
        )

        attempts_query = db.query(TestAttempt.total_score).filter(
            TestAttempt.student_id == student_id,
            TestAttempt.status == AttemptStatus.GRADED
        )
        tests_taken = attempts_query.count()
        
        total_score = sum(a[0] for a in attempts_query.all() if a[0] is not None)
        avg_score = round(total_score / tests_taken, 2) if tests_taken > 0 else 0.0

        return {
            "role": "student",
            "active_courses": active_courses_count,
            "upcoming_sessions_count": upcoming_sessions_count,
            "tests_taken": tests_taken,
            "average_test_score": avg_score
        }

    def _get_teacher_stats(self, db: Session, teacher_id: UUID, today: date) -> dict:
        from app.services.academic.class_status import (
            active_class_on_date_filter,
            completed_class_on_date_filter,
            teacher_class_membership_filter,
            upcoming_class_on_date_filter,
        )

        assigned_class_filter = teacher_class_membership_filter(teacher_id)

        teacher_class_ids_stmt = select(Class.id).where(
            assigned_class_filter,
            Class.deleted_at.is_(None),
        )

        active_classes_count = (
            db.query(Class)
            .filter(
                assigned_class_filter,
                Class.deleted_at.is_(None),
                active_class_on_date_filter(today),
            )
            .count()
        )

        upcoming_classes_count = (
            db.query(Class)
            .filter(
                assigned_class_filter,
                Class.deleted_at.is_(None),
                upcoming_class_on_date_filter(today),
            )
            .count()
        )

        completed_classes_count = (
            db.query(Class)
            .filter(
                assigned_class_filter,
                Class.deleted_at.is_(None),
                completed_class_on_date_filter(today),
            )
            .count()
        )

        total_students = (
            db.query(ClassEnrollment.student_id)
            .join(Class, ClassEnrollment.class_id == Class.id)
            .filter(
                assigned_class_filter,
                Class.deleted_at.is_(None),
                active_class_on_date_filter(today),
                ClassEnrollment.status == EnrollmentStatus.ACTIVE,
            )
            .distinct()
            .count()
        )

        sessions_today = (
            db.query(ClassSession)
            .join(Class, ClassSession.class_id == Class.id)
            .filter(
                or_(
                    ClassSession.teacher_id == teacher_id,
                    Class.ta_id == teacher_id,
                ),
                Class.deleted_at.is_(None),
                ClassSession.session_date == today,
                ClassSession.status != SessionStatus.CANCELLED,
            )
            .count()
        )
        
        pending_grading = (
            db.query(TestAttempt)
            .join(Test, TestAttempt.test_id == Test.id)
            .filter(
                or_(
                    Test.created_by == teacher_id,
                    Test.class_id.in_(teacher_class_ids_stmt),
                ),
                Test.class_id.isnot(None),
                Test.deleted_at.is_(None),
                TestAttempt.deleted_at.is_(None),
                TestAttempt.status == AttemptStatus.SUBMITTED,
            )
            .count()
        )

        from app.models.kpi import KPIRecord, Salary

        latest_kpi = (
            db.query(KPIRecord)
            .options(joinedload(KPIRecord.period))
            .filter(KPIRecord.staff_id == teacher_id)
            .order_by(KPIRecord.updated_at.desc())
            .first()
        )
        latest_salary = (
            db.query(Salary)
            .filter(Salary.teacher_id == teacher_id)
            .order_by(Salary.period.desc())
            .first()
        )

        return {
            "role": "teacher",
            "active_classes": active_classes_count,
            "upcoming_classes": upcoming_classes_count,
            "completed_classes": completed_classes_count,
            "total_students": total_students,
            "sessions_today": sessions_today,
            "pending_grading_count": pending_grading,
            "latest_kpi_score": (
                round(float(latest_kpi.total_score) * 100, 1)
                if latest_kpi and latest_kpi.total_score is not None
                else None
            ),
            "latest_kpi_status": (
                latest_kpi.approval_status.value
                if latest_kpi and latest_kpi.approval_status
                else None
            ),
            "latest_kpi_period": (
                latest_kpi.period.name
                if latest_kpi and latest_kpi.period
                else None
            ),
            "latest_kpi_bonus": (
                float(latest_kpi.bonus_amount)
                if latest_kpi and latest_kpi.bonus_amount is not None
                else None
            ),
            "latest_salary_net": (
                float(latest_salary.net_salary)
                if latest_salary and latest_salary.net_salary is not None
                else None
            ),
            "latest_salary_status": (
                latest_salary.status.value
                if latest_salary and latest_salary.status
                else None
            ),
            "latest_salary_period": (
                latest_salary.period if latest_salary else None
            ),
        }

    def _get_center_admin_stats(self, db: Session, today: date) -> dict:

        total_students = db.query(User).filter(
            User.role == UserRole.STUDENT,
            User.status == UserStatus.ACTIVE,
            User.deleted_at.is_(None),
        ).count()

        total_teachers = db.query(User).filter(
            User.role == UserRole.TEACHER,
            User.status == UserStatus.ACTIVE,
            User.deleted_at.is_(None),
        ).count()

        active_classes = db.query(Class).filter(
            Class.status.in_(self._OPERATIONAL_CLASS_STATUSES),
            Class.deleted_at.is_(None),
        ).count()

        sessions_today = db.query(ClassSession).join(Class).filter(
            Class.deleted_at.is_(None),
            ClassSession.session_date == today,
            ClassSession.status != SessionStatus.CANCELLED,
        ).count()

        return {
            "role": "center_admin",
            "total_students": total_students,
            "total_teachers": total_teachers,
            "active_classes": active_classes,
            "sessions_today_count": sessions_today
        }

    def _get_system_admin_stats(self, db: Session) -> dict:
        total_users = db.query(User).filter(
            User.deleted_at.is_(None)
        ).count()
        total_courses = db.query(Course).filter(
            Course.deleted_at.is_(None)
        ).count()
        active_classes = db.query(Class).filter(
            Class.status.in_(self._OPERATIONAL_CLASS_STATUSES),
            Class.deleted_at.is_(None),
        ).count()
        
        users_by_role = (
            db.query(User.role, func.count(User.id))
            .filter(User.deleted_at.is_(None))
            .group_by(User.role)
            .all()
        )
        user_distribution = {role.value: count for role, count in users_by_role}

        return {
            "role": "system_admin",
            "total_users": total_users,
            "total_courses": total_courses,
            "total_active_classes": active_classes,
            "user_distribution": user_distribution
        }
      

# Initialize service instance
user_service = UserService()
