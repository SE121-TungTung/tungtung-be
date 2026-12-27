from datetime import datetime, time, timezone
from uuid import UUID

from sqlalchemy.orm import Session, joinedload

from app.core.exceptions import APIException
from app.models.audit_log import AuditAction
from app.models.session_attendance import ClassSession, SessionStatus
from app.models.substitution import SubstitutionRequest, SubstitutionStatus
from app.models.user import UserRole
from app.schemas.academic.substitution import SubstitutionRequestCreate
from app.services.schedule.models import times_overlap
from app.services.system.audit_log_service import audit_service


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


class SubstitutionService:
    def _check_substitute_conflict(
        self, db: Session, substitute_id: UUID, session: ClassSession
    ) -> None:
        """Raise 409 if substitute_id already teaches an overlapping session on the same date."""
        sess_start = getattr(session, "start_time", None)
        sess_end = getattr(session, "end_time", None)
        has_times = isinstance(sess_start, time) and isinstance(sess_end, time)
        req_slots = set(session.time_slots or [])
        if not has_times and not req_slots:
            return

        overlapping = (
            db.query(ClassSession)
            .filter(
                ClassSession.id != session.id,
                ClassSession.session_date == session.session_date,
                ClassSession.deleted_at.is_(None),
                ClassSession.status.notin_([SessionStatus.CANCELLED, SessionStatus.POSTPONED]),
                (
                    (
                        (ClassSession.teacher_id == substitute_id)
                        & ClassSession.substitute_teacher_id.is_(None)
                    )
                    | (ClassSession.substitute_teacher_id == substitute_id)
                ),
            )
            .all()
        )
        for other in overlapping:
            other_start = getattr(other, "start_time", None)
            other_end = getattr(other, "end_time", None)
            if has_times and isinstance(other_start, time) and isinstance(other_end, time):
                is_conflict = times_overlap(
                    sess_start,
                    sess_end,
                    other_start,
                    other_end,
                )
            else:
                is_conflict = bool(req_slots & set(other.time_slots or []))
            if is_conflict:
                raise APIException(
                    status_code=409,
                    code="TEACHER_SCHEDULE_CONFLICT",
                    message="Giáo viên dạy thay bị trùng lịch ở khung giờ này",
                )

    def create_request(
        self, db: Session, request_data: SubstitutionRequestCreate, current_user_id: UUID
    ) -> SubstitutionRequest:
        session = db.query(ClassSession).filter(ClassSession.id == request_data.class_session_id).first()
        if not session:
            raise APIException(status_code=404, code="SESSION_NOT_FOUND", message="Class session not found")

        if session.teacher_id != current_user_id:
            raise APIException(
                status_code=403,
                code="FORBIDDEN",
                message="You can only request substitution for your own sessions",
            )

        if session.status not in (SessionStatus.SCHEDULED, SessionStatus.IN_PROGRESS):
            raise APIException(
                status_code=400,
                code="SESSION_NOT_ACTIVE",
                message="Chỉ có thể yêu cầu dạy thế cho buổi học chưa kết thúc.",
            )

        if request_data.target_substitute_id == current_user_id:
            raise APIException(
                status_code=400,
                code="INVALID_SUBSTITUTE",
                message="Không thể tự chỉ định chính mình làm giáo viên dạy thay.",
            )

        existing_request = (
            db.query(SubstitutionRequest)
            .filter(
                SubstitutionRequest.class_session_id == request_data.class_session_id,
                SubstitutionRequest.status.in_(
                    [
                        SubstitutionStatus.PENDING,
                        SubstitutionStatus.ACCEPTED,
                        SubstitutionStatus.ADMIN_ASSIGNED,
                    ]
                ),
            )
            .first()
        )
        if existing_request:
            raise APIException(
                status_code=400,
                code="REQUEST_EXISTS",
                message="A pending or active substitution request already exists for this session",
            )

        if request_data.target_substitute_id:
            self._check_substitute_conflict(db, request_data.target_substitute_id, session)

        new_request = SubstitutionRequest(
            class_session_id=request_data.class_session_id,
            requesting_teacher_id=current_user_id,
            target_substitute_id=request_data.target_substitute_id,
            reason=request_data.reason,
            status=SubstitutionStatus.PENDING,
            created_by=current_user_id,
        )
        db.add(new_request)
        db.flush()

        audit_service.log(
            db=db,
            action=AuditAction.CREATE,
            table_name="substitution_requests",
            record_id=new_request.id,
            user_id=current_user_id,
            new_values={
                "class_session_id": str(request_data.class_session_id),
                "target_substitute_id": (
                    str(request_data.target_substitute_id) if request_data.target_substitute_id else None
                ),
                "status": SubstitutionStatus.PENDING.value,
                "reason": request_data.reason,
            },
        )
        db.commit()
        db.refresh(new_request)

        # --- SEND NOTIFICATIONS ---
        try:
            from app.models.notification import NotificationPriority, NotificationType
            from app.models.user import User
            from app.schemas.system.notification import NotificationCreate
            from app.services.system.notification_service import notification_service

            teacher = db.query(User).filter(User.id == current_user_id).first()
            teacher_name = f"{teacher.first_name} {teacher.last_name}" if teacher else "Giáo viên"
            class_name = session.session_class.name if session.session_class else "Lớp học"
            session_date_str = session.session_date.strftime("%d/%m/%Y")

            admins = (
                db.query(User)
                .filter(User.role == UserRole.CENTER_ADMIN, User.deleted_at.is_(None))
                .all()
            )
            for admin in admins:
                notification_service.send_notification_sync(
                    db,
                    NotificationCreate(
                        user_id=admin.id,
                        title="Yêu cầu dạy thế mới",
                        content=(
                            f"Giáo viên {teacher_name} đã gửi yêu cầu dạy thế cho buổi học "
                            f"ngày {session_date_str} (lớp {class_name})."
                        ),
                        notification_type=NotificationType.SYSTEM_ALERT,
                        priority=NotificationPriority.NORMAL,
                        action_url="/admin/schedule",
                    ),
                )

            if new_request.target_substitute_id:
                notification_service.send_notification_sync(
                    db,
                    NotificationCreate(
                        user_id=new_request.target_substitute_id,
                        title="Đề xuất dạy thế",
                        content=(
                            f"Bạn được đề xuất dạy thế cho giáo viên {teacher_name} "
                            f"vào ngày {session_date_str} (lớp {class_name})."
                        ),
                        notification_type=NotificationType.SYSTEM_ALERT,
                        priority=NotificationPriority.NORMAL,
                        action_url="/teacher/schedule",
                    ),
                )
        except Exception as ex:
            print(f"Error sending notifications: {ex}")

        return self._get_request_by_id(db, new_request.id)

    def _get_request_by_id(self, db: Session, request_id: UUID) -> SubstitutionRequest:
        return (
            db.query(SubstitutionRequest)
            .options(
                joinedload(SubstitutionRequest.requesting_teacher),
                joinedload(SubstitutionRequest.target_substitute),
                joinedload(SubstitutionRequest.session).joinedload(ClassSession.session_class),
            )
            .filter(SubstitutionRequest.id == request_id)
            .first()
        )

    def get_requests(self, db: Session, user_id: UUID, role: str):
        query = db.query(SubstitutionRequest).options(
            joinedload(SubstitutionRequest.requesting_teacher),
            joinedload(SubstitutionRequest.target_substitute),
            joinedload(SubstitutionRequest.session).joinedload(ClassSession.session_class),
        )
        if role == "teacher":
            query = query.filter(
                (SubstitutionRequest.requesting_teacher_id == user_id)
                | (SubstitutionRequest.target_substitute_id == user_id)
                | (SubstitutionRequest.target_substitute_id.is_(None))
            )
        elif role == "ta":
            query = query.filter(
                (SubstitutionRequest.requesting_teacher_id == user_id)
                | (SubstitutionRequest.target_substitute_id == user_id)
            )
        return query.order_by(SubstitutionRequest.created_at.desc()).all()

    def substitute_accept(
        self, db: Session, request_id: UUID, substitute_id: UUID
    ) -> SubstitutionRequest:
        req = (
            db.query(SubstitutionRequest)
            .filter(SubstitutionRequest.id == request_id)
            .with_for_update()
            .first()
        )
        if not req:
            raise APIException(status_code=404, code="REQUEST_NOT_FOUND", message="Substitution request not found")

        if req.requesting_teacher_id == substitute_id:
            raise APIException(
                status_code=400,
                code="INVALID_SUBSTITUTE",
                message="Bạn không thể tự nhận dạy thế cho chính mình.",
            )

        session = db.query(ClassSession).filter(ClassSession.id == req.class_session_id).first()
        if not session:
            raise APIException(status_code=404, code="SESSION_NOT_FOUND", message="Class session not found")

        old_status = req.status.value

        if req.status == SubstitutionStatus.PENDING:
            # Flow A: substitute accepts -> ACCEPTED (still REQUIRES admin approval!)
            if req.target_substitute_id and req.target_substitute_id != substitute_id:
                raise APIException(
                    status_code=403,
                    code="FORBIDDEN",
                    message="This request is targeted to another substitute",
                )
            self._check_substitute_conflict(db, substitute_id, session)
            req.status = SubstitutionStatus.ACCEPTED
            if not req.target_substitute_id:
                req.target_substitute_id = substitute_id
            req.updated_by = substitute_id

        elif req.status == SubstitutionStatus.ADMIN_ASSIGNED:
            # Flow B: admin already assigned & approved this substitute -> confirmation completes it!
            if req.target_substitute_id != substitute_id:
                raise APIException(
                    status_code=403,
                    code="FORBIDDEN",
                    message="This request is assigned to another substitute",
                )
            self._check_substitute_conflict(db, substitute_id, session)
            req.status = SubstitutionStatus.APPROVED
            req.updated_by = substitute_id
            session.substitute_teacher_id = substitute_id

        elif req.status == SubstitutionStatus.ACCEPTED:
            # Explicitly block double-accept privilege escalation
            raise APIException(
                status_code=400,
                code="AWAITING_ADMIN_APPROVAL",
                message="Yêu cầu đã được bạn nhận và đang chờ Admin phê duyệt",
            )
        else:
            raise APIException(
                status_code=400,
                code="INVALID_STATUS",
                message="Chỉ có thể nhận yêu cầu ở trạng thái PENDING hoặc ADMIN_ASSIGNED",
            )

        audit_service.log(
            db=db,
            action=AuditAction.UPDATE,
            table_name="substitution_requests",
            record_id=req.id,
            user_id=substitute_id,
            old_values={"status": old_status},
            new_values={
                "status": req.status.value,
                "target_substitute_id": str(req.target_substitute_id) if req.target_substitute_id else None,
            },
        )
        db.commit()
        db.refresh(req)

        # --- SEND NOTIFICATIONS ---
        try:
            from app.models.notification import NotificationPriority, NotificationType
            from app.models.user import User
            from app.schemas.system.notification import NotificationCreate
            from app.services.system.notification_service import notification_service

            sub_teacher = db.query(User).filter(User.id == substitute_id).first()
            sub_name = f"{sub_teacher.first_name} {sub_teacher.last_name}" if sub_teacher else "Giáo viên thế"
            class_name = session.session_class.name if session.session_class else "Lớp học"
            session_date_str = session.session_date.strftime("%d/%m/%Y")

            notification_service.send_notification_sync(
                db,
                NotificationCreate(
                    user_id=req.requesting_teacher_id,
                    title="Yêu cầu dạy thế được xác nhận",
                    content=(
                        f"Giáo viên {sub_name} đã xác nhận đồng ý dạy thế cho buổi học "
                        f"ngày {session_date_str} (lớp {class_name})."
                    ),
                    notification_type=NotificationType.SYSTEM_ALERT,
                    priority=NotificationPriority.NORMAL,
                    action_url=f"/teacher/classes/{session.class_id}",
                ),
            )

            admins = (
                db.query(User)
                .filter(User.role == UserRole.CENTER_ADMIN, User.deleted_at.is_(None))
                .all()
            )
            for admin in admins:
                notification_service.send_notification_sync(
                    db,
                    NotificationCreate(
                        user_id=admin.id,
                        title="GV thế đã nhận lớp",
                        content=(
                            f"Giáo viên {sub_name} đã nhận dạy thế cho lớp {class_name} "
                            f"vào ngày {session_date_str}."
                        ),
                        notification_type=NotificationType.SYSTEM_ALERT,
                        priority=NotificationPriority.NORMAL,
                        action_url="/admin/schedule",
                    ),
                )
        except Exception as ex:
            print(f"Error sending accept notifications: {ex}")

        return self._get_request_by_id(db, req.id)

    def substitute_decline(
        self, db: Session, request_id: UUID, substitute_id: UUID
    ) -> SubstitutionRequest:
        req = (
            db.query(SubstitutionRequest)
            .filter(SubstitutionRequest.id == request_id)
            .with_for_update()
            .first()
        )
        if not req:
            raise APIException(status_code=404, code="REQUEST_NOT_FOUND", message="Substitution request not found")

        if req.status not in [SubstitutionStatus.PENDING, SubstitutionStatus.ADMIN_ASSIGNED]:
            raise APIException(
                status_code=400,
                code="INVALID_STATUS",
                message="Can only decline PENDING or ADMIN_ASSIGNED requests",
            )

        if req.target_substitute_id != substitute_id:
            raise APIException(
                status_code=403,
                code="FORBIDDEN",
                message="You are not the target substitute for this request",
            )

        old_status = req.status.value
        req.status = SubstitutionStatus.DECLINED
        req.updated_by = substitute_id

        audit_service.log(
            db=db,
            action=AuditAction.REJECT,
            table_name="substitution_requests",
            record_id=req.id,
            user_id=substitute_id,
            old_values={"status": old_status},
            new_values={"status": SubstitutionStatus.DECLINED.value},
        )
        db.commit()
        db.refresh(req)

        try:
            from app.models.notification import NotificationPriority, NotificationType
            from app.models.user import User
            from app.schemas.system.notification import NotificationCreate
            from app.services.system.notification_service import notification_service

            sub_teacher = db.query(User).filter(User.id == substitute_id).first()
            sub_name = f"{sub_teacher.first_name} {sub_teacher.last_name}" if sub_teacher else "Giáo viên thế"
            session = db.query(ClassSession).filter(ClassSession.id == req.class_session_id).first()
            class_name = session.session_class.name if session and session.session_class else "Lớp học"
            session_date_str = session.session_date.strftime("%d/%m/%Y") if session else ""

            notification_service.send_notification_sync(
                db,
                NotificationCreate(
                    user_id=req.requesting_teacher_id,
                    title="Đề xuất dạy thế bị từ chối",
                    content=(
                        f"Giáo viên {sub_name} đã từ chối đề xuất dạy thế cho buổi học "
                        f"ngày {session_date_str} (lớp {class_name})."
                    ),
                    notification_type=NotificationType.SYSTEM_ALERT,
                    priority=NotificationPriority.NORMAL,
                    action_url=f"/teacher/classes/{session.class_id}" if session else None,
                ),
            )
        except Exception as ex:
            print(f"Error sending decline notifications: {ex}")

        return self._get_request_by_id(db, req.id)

    def admin_approve(
        self,
        db: Session,
        request_id: UUID,
        admin_id: UUID,
        target_substitute_id: UUID = None,
        admin_note: str = None,
    ) -> SubstitutionRequest:
        req = (
            db.query(SubstitutionRequest)
            .filter(SubstitutionRequest.id == request_id)
            .with_for_update()
            .first()
        )
        if not req:
            raise APIException(status_code=404, code="REQUEST_NOT_FOUND", message="Substitution request not found")

        session = db.query(ClassSession).filter(ClassSession.id == req.class_session_id).first()
        if not session:
            raise APIException(status_code=404, code="SESSION_NOT_FOUND", message="Class session not found")

        old_status = req.status.value

        if req.status == SubstitutionStatus.ACCEPTED:
            # Flow A: substitute already accepted -> admin grants final approval
            if not req.target_substitute_id:
                raise APIException(
                    status_code=400,
                    code="SUBSTITUTE_REQUIRED",
                    message="Thiếu giáo viên dạy thay",
                )
            self._check_substitute_conflict(db, req.target_substitute_id, session)
            req.status = SubstitutionStatus.APPROVED
            req.resolved_by = admin_id
            req.resolved_at = _now_utc()
            req.admin_note = admin_note
            req.updated_by = admin_id
            session.substitute_teacher_id = req.target_substitute_id

        elif req.status == SubstitutionStatus.PENDING:
            # Flow B: admin assigns substitute -> ADMIN_ASSIGNED (awaits substitute confirmation)
            if target_substitute_id:
                req.target_substitute_id = target_substitute_id
            if not req.target_substitute_id:
                raise APIException(
                    status_code=400,
                    code="SUBSTITUTE_REQUIRED",
                    message="Please assign a substitute teacher first",
                )
            if req.target_substitute_id == req.requesting_teacher_id:
                raise APIException(
                    status_code=400,
                    code="INVALID_SUBSTITUTE",
                    message="Không thể chỉ định chính giáo viên xin nghỉ làm người dạy thay.",
                )
            self._check_substitute_conflict(db, req.target_substitute_id, session)
            req.status = SubstitutionStatus.ADMIN_ASSIGNED
            req.resolved_by = admin_id
            req.resolved_at = _now_utc()
            req.admin_note = admin_note
            req.updated_by = admin_id
        else:
            raise APIException(
                status_code=400,
                code="INVALID_STATUS",
                message="Request must be PENDING or ACCEPTED to approve",
            )

        audit_service.log(
            db=db,
            action=AuditAction.APPROVE,
            table_name="substitution_requests",
            record_id=req.id,
            user_id=admin_id,
            old_values={"status": old_status},
            new_values={
                "status": req.status.value,
                "target_substitute_id": str(req.target_substitute_id) if req.target_substitute_id else None,
                "admin_note": admin_note,
            },
        )
        db.commit()
        db.refresh(req)

        try:
            from app.models.notification import NotificationPriority, NotificationType
            from app.schemas.system.notification import NotificationCreate
            from app.services.system.notification_service import notification_service

            class_name = session.session_class.name if session.session_class else "Lớp học"
            session_date_str = session.session_date.strftime("%d/%m/%Y")

            if req.status == SubstitutionStatus.APPROVED:
                notification_service.send_notification_sync(
                    db,
                    NotificationCreate(
                        user_id=req.requesting_teacher_id,
                        title="Yêu cầu dạy thế được Admin phê duyệt",
                        content=(
                            f"Admin đã phê duyệt yêu cầu dạy thế vào ngày {session_date_str} "
                            f"(lớp {class_name}). Lịch dạy đã được cập nhật."
                        ),
                        notification_type=NotificationType.SYSTEM_ALERT,
                        priority=NotificationPriority.NORMAL,
                        action_url=f"/teacher/classes/{session.class_id}",
                    ),
                )
                if req.target_substitute_id:
                    notification_service.send_notification_sync(
                        db,
                        NotificationCreate(
                            user_id=req.target_substitute_id,
                            title="Được phê duyệt dạy thế",
                            content=(
                                f"Admin đã phê duyệt bạn dạy thế cho buổi học ngày {session_date_str} "
                                f"(lớp {class_name}). Lịch dạy đã cập nhật."
                            ),
                            notification_type=NotificationType.SYSTEM_ALERT,
                            priority=NotificationPriority.NORMAL,
                            action_url="/teacher/schedule",
                        ),
                    )
            elif req.status == SubstitutionStatus.ADMIN_ASSIGNED and req.target_substitute_id:
                notification_service.send_notification_sync(
                    db,
                    NotificationCreate(
                        user_id=req.target_substitute_id,
                        title="Đề xuất dạy thế được chỉ định từ Admin",
                        content=(
                            f"Admin đã chỉ định bạn dạy thế vào ngày {session_date_str} "
                            f"(lớp {class_name}). Vui lòng xác nhận đồng ý."
                        ),
                        notification_type=NotificationType.SYSTEM_ALERT,
                        priority=NotificationPriority.NORMAL,
                        action_url="/teacher/schedule",
                    ),
                )
        except Exception as ex:
            print(f"Error sending approve notifications: {ex}")

        return self._get_request_by_id(db, req.id)

    def admin_reject(
        self, db: Session, request_id: UUID, admin_id: UUID, admin_note: str = None
    ) -> SubstitutionRequest:
        req = (
            db.query(SubstitutionRequest)
            .filter(SubstitutionRequest.id == request_id)
            .with_for_update()
            .first()
        )
        if not req:
            raise APIException(status_code=404, code="REQUEST_NOT_FOUND", message="Substitution request not found")

        if req.status not in [
            SubstitutionStatus.PENDING,
            SubstitutionStatus.ACCEPTED,
            SubstitutionStatus.ADMIN_ASSIGNED,
        ]:
            raise APIException(
                status_code=400,
                code="INVALID_STATUS",
                message="Can only reject PENDING, ACCEPTED, or ADMIN_ASSIGNED requests",
            )

        old_status = req.status.value
        req.status = SubstitutionStatus.REJECTED
        req.resolved_by = admin_id
        req.resolved_at = _now_utc()
        req.admin_note = admin_note
        req.updated_by = admin_id

        audit_service.log(
            db=db,
            action=AuditAction.REJECT,
            table_name="substitution_requests",
            record_id=req.id,
            user_id=admin_id,
            old_values={"status": old_status},
            new_values={"status": SubstitutionStatus.REJECTED.value, "admin_note": admin_note},
        )
        db.commit()
        db.refresh(req)

        try:
            from app.models.notification import NotificationPriority, NotificationType
            from app.schemas.system.notification import NotificationCreate
            from app.services.system.notification_service import notification_service

            session = db.query(ClassSession).filter(ClassSession.id == req.class_session_id).first()
            class_name = session.session_class.name if session and session.session_class else "Lớp học"
            session_date_str = session.session_date.strftime("%d/%m/%Y") if session else ""

            notification_service.send_notification_sync(
                db,
                NotificationCreate(
                    user_id=req.requesting_teacher_id,
                    title="Yêu cầu dạy thế bị Admin từ chối",
                    content=(
                        f"Admin đã từ chối yêu cầu dạy thế vào ngày {session_date_str} "
                        f"(lớp {class_name}). Ghi chú: {admin_note or ''}"
                    ),
                    notification_type=NotificationType.SYSTEM_ALERT,
                    priority=NotificationPriority.NORMAL,
                    action_url=f"/teacher/classes/{session.class_id}" if session else None,
                ),
            )
            if req.target_substitute_id:
                notification_service.send_notification_sync(
                    db,
                    NotificationCreate(
                        user_id=req.target_substitute_id,
                        title="Yêu cầu dạy thế bị Admin từ chối",
                        content=(
                            f"Admin đã từ chối yêu cầu dạy thế vào ngày {session_date_str} "
                            f"(lớp {class_name}). Ghi chú: {admin_note or ''}"
                        ),
                        notification_type=NotificationType.SYSTEM_ALERT,
                        priority=NotificationPriority.NORMAL,
                        action_url=None,
                    ),
                )
        except Exception as ex:
            print(f"Error sending reject notifications: {ex}")

        return self._get_request_by_id(db, req.id)

    def cancel_request(
        self,
        db: Session,
        request_id: UUID,
        actor_id: UUID,
        is_admin: bool = False,
    ) -> SubstitutionRequest:
        """Requester (or admin) cancels an active substitution request before final approval."""
        req = (
            db.query(SubstitutionRequest)
            .filter(SubstitutionRequest.id == request_id)
            .with_for_update()
            .first()
        )
        if not req:
            raise APIException(status_code=404, code="REQUEST_NOT_FOUND", message="Substitution request not found")

        if req.requesting_teacher_id != actor_id and not is_admin:
            raise APIException(
                status_code=403,
                code="FORBIDDEN",
                message="Chỉ người gửi yêu cầu hoặc Admin mới có thể hủy yêu cầu dạy thế",
            )

        if req.status not in [
            SubstitutionStatus.PENDING,
            SubstitutionStatus.ACCEPTED,
            SubstitutionStatus.ADMIN_ASSIGNED,
        ]:
            raise APIException(
                status_code=400,
                code="INVALID_STATUS",
                message="Chỉ có thể hủy yêu cầu chưa hoàn tất phê duyệt",
            )

        old_status = req.status.value
        req.status = SubstitutionStatus.CANCELLED
        req.updated_by = actor_id

        audit_service.log(
            db=db,
            action=AuditAction.UPDATE,
            table_name="substitution_requests",
            record_id=req.id,
            user_id=actor_id,
            old_values={"status": old_status},
            new_values={"status": SubstitutionStatus.CANCELLED.value},
        )
        db.commit()
        db.refresh(req)
        return self._get_request_by_id(db, req.id)


substitution_service = SubstitutionService()
