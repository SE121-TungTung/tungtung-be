"""
KPI Dispute Service — Migrated to reference KPIRecord.
"""

from sqlalchemy.orm import Session
from uuid import UUID
from fastapi import HTTPException
from datetime import datetime, timedelta, timezone
from typing import List

from app.models.audit_log import AuditAction
from app.models.kpi import KpiDispute, KPIRecord, ApprovalStatus, DisputeStatus
from app.schemas.kpi.kpi import KpiDisputeCreate, KpiDisputeResolveRequest
from app.services.system.audit_log_service import audit_service


class KpiDisputeService:

    def create_dispute(
        self, db: Session, teacher_id: UUID, payload: KpiDisputeCreate
    ) -> KpiDispute:
        # Find the KPI record
        record = db.query(KPIRecord).filter(
            KPIRecord.id == payload.kpi_record_id,
            KPIRecord.staff_id == teacher_id,
        ).first()

        if not record:
            raise HTTPException(status_code=404, detail="Không tìm thấy dữ liệu KPI")

        # Only allow disputes on approved records
        if record.approval_status != ApprovalStatus.APPROVED:
            raise HTTPException(
                status_code=403,
                detail="Chỉ có thể khiếu nại KPI đã được duyệt"
            )

        # Deadline: 48h after approval
        if record.approved_at:
            approved_at = record.approved_at
            if approved_at.tzinfo is None:
                approved_at = approved_at.replace(tzinfo=timezone.utc)
            if datetime.now(timezone.utc) > approved_at + timedelta(hours=48):
                raise HTTPException(
                    status_code=403,
                    detail="Hết thời hạn khiếu nại (48h sau khi duyệt)"
                )

        # Check for existing pending dispute
        existing = db.query(KpiDispute).filter(
            KpiDispute.kpi_record_id == payload.kpi_record_id,
            KpiDispute.teacher_id == teacher_id,
            KpiDispute.status == DisputeStatus.PENDING,
        ).first()

        if existing:
            raise HTTPException(
                status_code=409,
                detail="Đã có khiếu nại đang xử lý cho KPI này"
            )

        dispute = KpiDispute(
            kpi_record_id=payload.kpi_record_id,
            teacher_id=teacher_id,
            reason=payload.reason,
            status=DisputeStatus.PENDING,
        )
        db.add(dispute)
        db.flush()

        audit_service.log(
            db=db,
            action=AuditAction.CREATE,
            table_name="kpi_disputes",
            record_id=dispute.id,
            user_id=teacher_id,
            new_values={
                "kpi_record_id": str(payload.kpi_record_id),
                "reason": payload.reason,
                "status": DisputeStatus.PENDING.value,
            },
        )

        db.commit()
        db.refresh(dispute)

        # Trigger notification to all active admins
        try:
            from app.services.system.notification_service import notification_service
            from app.schemas.system.notification import NotificationCreate
            from app.models.notification import NotificationType, NotificationPriority
            from app.models.user import User, UserRole, UserStatus

            teacher = db.query(User).filter(User.id == teacher_id).first()
            teacher_name = teacher.full_name if teacher else "Giáo viên"

            admins = db.query(User).filter(
                User.role.in_([UserRole.OFFICE_ADMIN, UserRole.CENTER_ADMIN, UserRole.SYSTEM_ADMIN]),
                User.status == UserStatus.ACTIVE
            ).all()

            for admin in admins:
                noti_info = NotificationCreate(
                    user_id=admin.id,
                    title="Khiếu nại KPI mới cần xử lý",
                    content=f"Giáo viên {teacher_name} đã gửi một khiếu nại KPI mới với lý do: {payload.reason}",
                    notification_type=NotificationType.SYSTEM_ALERT,
                    priority=NotificationPriority.HIGH,
                    action_url="/admin/kpi/disputes",
                    channels=["in_app"]
                )
                notification_service.send_notification_sync(db, noti_info)
        except Exception as e:
            # Safe catch to avoid blocking the API response
            print(f"Failed to send dispute creation notification: {e}")

        return dispute

    def resolve_dispute(
        self,
        db: Session,
        dispute_id: UUID,
        payload: KpiDisputeResolveRequest,
        admin_id: UUID,
    ) -> KpiDispute:
        dispute = (
            db.query(KpiDispute)
            .filter(KpiDispute.id == dispute_id)
            .with_for_update()
            .first()
        )
        if not dispute:
            raise HTTPException(status_code=404, detail="Không tìm thấy yêu cầu khiếu nại")

        if dispute.status != DisputeStatus.PENDING:
            raise HTTPException(
                status_code=400,
                detail="Chỉ có thể giải quyết các khiếu nại đang ở trạng thái chờ (PENDING)"
            )

        dispute.status = payload.status
        dispute.resolution_note = payload.resolution_note
        dispute.resolved_by = admin_id
        dispute.resolved_at = datetime.now(timezone.utc)

        recalculated_record_id = None
        if payload.status == DisputeStatus.RESOLVED and dispute.kpi_record_id:
            record = db.query(KPIRecord).filter(KPIRecord.id == dispute.kpi_record_id).first()
            if record:
                record.approval_status = ApprovalStatus.DRAFT
                recalculated_record_id = record.id

        audit_service.log(
            db=db,
            action=AuditAction.APPROVE if payload.status == DisputeStatus.RESOLVED else AuditAction.REJECT,
            table_name="kpi_disputes",
            record_id=dispute.id,
            user_id=admin_id,
            old_values={"status": DisputeStatus.PENDING.value},
            new_values={
                "status": payload.status.value,
                "resolution_note": payload.resolution_note,
                "kpi_record_id": str(dispute.kpi_record_id) if dispute.kpi_record_id else None,
            },
        )

        db.commit()
        db.refresh(dispute)

        if recalculated_record_id is not None:
            try:
                from app.services.kpi.calculation_service import kpi_calculation_service

                kpi_calculation_service.calculate_record(
                    db, recalculated_record_id, actor_id=admin_id, force_sync=False
                )
            except Exception as exc:
                print(f"Failed to recalculate KPI after dispute resolution: {exc}")

        # Trigger notification to teacher
        try:
            from app.services.system.notification_service import notification_service
            from app.schemas.system.notification import NotificationCreate
            from app.models.notification import NotificationType, NotificationPriority

            status_str = "chấp nhận" if payload.status == DisputeStatus.RESOLVED else "từ chối"
            is_salary_dispute = getattr(dispute, "dispute_type", "KPI") == "SALARY"
            dispute_label = "lương" if is_salary_dispute else "KPI"
            title = f"Khiếu nại {dispute_label} đã được giải quyết ({status_str.upper()})"
            content = f"Khiếu nại {dispute_label} của bạn đã được {status_str}. Phản hồi từ Admin: {payload.resolution_note}"
            if is_salary_dispute:
                salary_id = getattr(dispute, "salary_id", None)
                action_url = f"/teacher/salary/{salary_id}" if salary_id else "/teacher/salary"
            else:
                action_url = "/teacher/kpi"

            noti_info = NotificationCreate(
                user_id=dispute.teacher_id,
                title=title,
                content=content,
                notification_type=NotificationType.SYSTEM_ALERT,
                priority=NotificationPriority.HIGH,
                action_url=action_url,
                channels=["in_app"]
            )
            notification_service.send_notification_sync(db, noti_info)
        except Exception as e:
            # Safe catch to avoid blocking the API response
            print(f"Failed to send dispute resolution notification: {e}")

        return dispute

    def list_disputes(
        self, db: Session, status: DisputeStatus = None, teacher_id: UUID = None, page: int = 1, limit: int = 20
    ) -> tuple:
        from app.models.user import User
        from app.models.kpi import KPIPeriod, KPIRecord, Salary

        query = (
            db.query(KpiDispute, User, KPIPeriod, Salary)
            .join(User, User.id == KpiDispute.teacher_id)
            .outerjoin(KPIRecord, KPIRecord.id == KpiDispute.kpi_record_id)
            .outerjoin(KPIPeriod, KPIPeriod.id == KPIRecord.period_id)
            .outerjoin(Salary, Salary.id == KpiDispute.salary_id)
        )
        if status:
            query = query.filter(KpiDispute.status == status)
        if teacher_id:
            query = query.filter(KpiDispute.teacher_id == teacher_id)

        total = query.count()
        rows = (
            query.order_by(KpiDispute.created_at.desc())
            .offset((page - 1) * limit)
            .limit(limit)
            .all()
        )

        items = []
        for row in rows:
            dispute = row[0]
            user = row[1]
            period = row[2]
            salary = row[3] if len(row) > 3 else None
            period_label = period.name if period else (f"Lương {salary.period}" if salary else None)
            items.append({
                "id": dispute.id,
                "kpi_record_id": dispute.kpi_record_id,
                "salary_id": getattr(dispute, "salary_id", None),
                "dispute_type": getattr(dispute, "dispute_type", None) or "KPI",
                "teacher_id": dispute.teacher_id,
                "reason": dispute.reason,
                "status": dispute.status,
                "resolved_by": dispute.resolved_by,
                "resolution_note": dispute.resolution_note,
                "created_at": dispute.created_at,
                "resolved_at": dispute.resolved_at,
                "teacher_name": f"{user.first_name} {user.last_name}" if user else None,
                "period_name": period_label,
            })
        return items, total


kpi_dispute_service = KpiDisputeService()
