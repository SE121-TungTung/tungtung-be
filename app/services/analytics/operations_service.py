"""
Center Admin Operations Overview Service (Phase P2).

Aggregates closed-loop ERP metrics for a selected month (YYYY-MM) and optional KPIPeriod:
- session completion/cancellation rates
- attendance health & alert classes
- teacher workload hours (regular + substitute)
- KPI score distribution
- payroll cost vs paid tuition revenue
- live pending action queues
"""

import calendar
from datetime import date, datetime, time, timezone
from typing import Any, Dict, List, Optional
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models.academic import Class, ClassEnrollment, EnrollmentStatus
from app.models.finance import Invoice, InvoiceStatus
from app.models.kpi import (
    ApprovalStatus,
    DisputeStatus,
    KPIPeriod,
    KPIRecord,
    KpiDispute,
    Salary,
)
from app.models.session_attendance import (
    AbsenceRequest,
    AbsenceRequestStatus,
    AttendanceRecord,
    AttendanceStatus,
    ClassSession,
    SessionStatus,
)
from app.models.substitution import SubstitutionRequest, SubstitutionStatus
from app.models.user import User
from app.services.system.system_setting_service import system_setting_service

APP_TZ = ZoneInfo("Asia/Ho_Chi_Minh")


def _session_hours(start_t: Optional[time], end_t: Optional[time]) -> float:
    if not start_t or not end_t:
        return 0.0
    dt1 = datetime.combine(date(2000, 1, 1), start_t)
    dt2 = datetime.combine(date(2000, 1, 1), end_t)
    return round(max(0.0, (dt2 - dt1).total_seconds()) / 3600.0, 2)


def _month_bounds(month: Optional[str]) -> tuple[str, date, date]:
    if month and len(month) == 7 and month[4] == "-":
        year = int(month[:4])
        mon = int(month[5:7])
        period_str = month
    else:
        now_local = datetime.now(timezone.utc).astimezone(APP_TZ)
        year, mon = now_local.year, now_local.month
        period_str = f"{year:04d}-{mon:02d}"
    last_day = calendar.monthrange(year, mon)[1]
    return period_str, date(year, mon, 1), date(year, mon, last_day)


class OperationsOverviewService:
    def get_operations_overview(
        self,
        db: Session,
        month: Optional[str] = None,
        period_id: Optional[UUID] = None,
    ) -> Dict[str, Any]:
        period_str, month_start, month_end = _month_bounds(month)
        min_rate = float(
            system_setting_service.get_setting_float(db, "attendance.min_rate_percent", 80.0)
        )
        alert_absences = int(
            system_setting_service.get_setting_int(db, "attendance.alert_absence_count", 3)
        )

        # 1. Session metrics
        sessions = (
            db.query(ClassSession)
            .filter(
                ClassSession.session_date >= month_start,
                ClassSession.session_date <= month_end,
                ClassSession.deleted_at.is_(None),
            )
            .all()
        )
        status_counts: Dict[str, int] = {
            "scheduled": 0,
            "in_progress": 0,
            "completed": 0,
            "cancelled": 0,
            "postponed": 0,
        }
        for s in sessions:
            key = s.status.value if s.status else "scheduled"
            status_counts[key] = status_counts.get(key, 0) + 1

        total_sessions = len(sessions)
        completion_rate = (
            round(status_counts["completed"] / total_sessions * 100.0, 1)
            if total_sessions > 0
            else 0.0
        )
        cancellation_rate = (
            round(status_counts["cancelled"] / total_sessions * 100.0, 1)
            if total_sessions > 0
            else 0.0
        )

        # 2. Attendance overview & alert classes
        session_ids = [s.id for s in sessions]
        session_class_map = {s.id: s.class_id for s in sessions}
        present_late = 0
        absent_total = 0
        class_counts: Dict[UUID, Dict[str, int]] = {}
        student_absent_counts: Dict[UUID, int] = {}

        if session_ids:
            att_rows = (
                db.query(
                    AttendanceRecord.session_id,
                    AttendanceRecord.student_id,
                    AttendanceRecord.status,
                )
                .filter(AttendanceRecord.session_id.in_(session_ids))
                .all()
            )
            for sess_id, stu_id, att_status in att_rows:
                cid = session_class_map.get(sess_id)
                if cid:
                    bucket = class_counts.setdefault(cid, {"attended": 0, "absent": 0, "excused": 0})
                else:
                    bucket = None

                if att_status in (AttendanceStatus.PRESENT, AttendanceStatus.LATE):
                    present_late += 1
                    if bucket is not None:
                        bucket["attended"] += 1
                elif att_status == AttendanceStatus.ABSENT:
                    absent_total += 1
                    student_absent_counts[stu_id] = student_absent_counts.get(stu_id, 0) + 1
                    if bucket is not None:
                        bucket["absent"] += 1
                elif att_status == AttendanceStatus.EXCUSED:
                    if bucket is not None:
                        bucket["excused"] += 1

        att_denom = present_late + absent_total
        avg_attendance_rate = round(present_late / att_denom * 100.0, 1) if att_denom > 0 else 0.0

        alert_classes: List[Dict[str, Any]] = []
        if class_counts:
            class_rows = db.query(Class.id, Class.name).filter(Class.id.in_(list(class_counts.keys()))).all()
            class_name_map = {r[0]: r[1] for r in class_rows}
            for cid, bucket in class_counts.items():
                denom = bucket["attended"] + bucket["absent"]
                rate = round(bucket["attended"] / denom * 100.0, 1) if denom > 0 else 100.0
                if rate < min_rate:
                    alert_classes.append({
                        "class_id": str(cid),
                        "class_name": class_name_map.get(cid, "Lớp học"),
                        "attendance_rate": rate,
                        "attended_count": bucket["attended"],
                        "absent_count": bucket["absent"],
                        "min_required_rate": min_rate,
                    })
            alert_classes.sort(key=lambda x: x["attendance_rate"])

        low_attendance_students_count = sum(
            1 for cnt in student_absent_counts.values() if cnt >= alert_absences
        )

        # 3. Teacher workload (regular vs substitute)
        workload_map: Dict[UUID, Dict[str, Any]] = {}
        for s in sessions:
            if s.status in (SessionStatus.CANCELLED, SessionStatus.POSTPONED):
                continue
            hrs = _session_hours(s.start_time, s.end_time)
            is_sub = s.substitute_teacher_id is not None
            effective_tid = s.substitute_teacher_id if is_sub else s.teacher_id
            if not effective_tid:
                continue
            entry = workload_map.setdefault(
                effective_tid,
                {
                    "teacher_id": str(effective_tid),
                    "teacher_name": "Giáo viên",
                    "regular_hours": 0.0,
                    "substitute_hours": 0.0,
                    "total_hours": 0.0,
                    "sessions_count": 0,
                },
            )
            if is_sub:
                entry["substitute_hours"] = round(entry["substitute_hours"] + hrs, 2)
            else:
                entry["regular_hours"] = round(entry["regular_hours"] + hrs, 2)
            entry["total_hours"] = round(entry["regular_hours"] + entry["substitute_hours"], 2)
            entry["sessions_count"] += 1

        if workload_map:
            teacher_rows = (
                db.query(User.id, User.first_name, User.last_name)
                .filter(User.id.in_(list(workload_map.keys())))
                .all()
            )
            for tid, fn, ln in teacher_rows:
                if tid in workload_map:
                    workload_map[tid]["teacher_name"] = f"{ln or ''} {fn or ''}".strip() or "Giáo viên"

        teacher_workload = sorted(
            workload_map.values(), key=lambda x: x["total_hours"], reverse=True
        )

        # 4. KPI distribution
        target_period = None
        if period_id:
            target_period = db.query(KPIPeriod).filter(KPIPeriod.id == period_id).first()
        else:
            target_period = (
                db.query(KPIPeriod)
                .filter(KPIPeriod.start_date <= month_end, KPIPeriod.end_date >= month_start)
                .order_by(KPIPeriod.start_date.desc())
                .first()
            )
            if not target_period:
                target_period = (
                    db.query(KPIPeriod)
                    .filter(KPIPeriod.is_active.is_(True))
                    .order_by(KPIPeriod.start_date.desc())
                    .first()
                )

        buckets = {"<60": 0, "60-74": 0, "75-89": 0, "90+": 0}
        kpi_scores: List[float] = []
        if target_period:
            kpi_records = (
                db.query(KPIRecord.total_score)
                .filter(KPIRecord.period_id == target_period.id)
                .all()
            )
            for (sc,) in kpi_records:
                if sc is None:
                    continue
                val = float(sc)
                # Normalize if stored as 0..1 ratio vs 0..100
                pct = val * 100.0 if val <= 1.5 else val
                kpi_scores.append(round(pct, 1))
                if pct < 60:
                    buckets["<60"] += 1
                elif pct < 75:
                    buckets["60-74"] += 1
                elif pct < 90:
                    buckets["75-89"] += 1
                else:
                    buckets["90+"] += 1

        kpi_distribution = {
            "period_id": str(target_period.id) if target_period else None,
            "period_name": target_period.name if target_period else None,
            "total_records": len(kpi_scores),
            "avg_score": round(sum(kpi_scores) / len(kpi_scores), 1) if kpi_scores else None,
            "buckets": [
                {"range": "< 60", "count": buckets["<60"]},
                {"range": "60 - 74", "count": buckets["60-74"]},
                {"range": "75 - 89", "count": buckets["75-89"]},
                {"range": "90+", "count": buckets["90+"]},
            ],
        }

        # 5. Payroll vs paid tuition revenue
        payroll_total_raw = (
            db.query(func.coalesce(func.sum(Salary.net_salary), 0))
            .filter(Salary.period == period_str)
            .scalar()
        )
        payroll_total = float(payroll_total_raw or 0)

        month_start_dt = datetime.combine(month_start, time.min, tzinfo=APP_TZ).astimezone(timezone.utc)
        month_end_dt = datetime.combine(month_end, time.max, tzinfo=APP_TZ).astimezone(timezone.utc)
        revenue_total_raw = (
            db.query(func.coalesce(func.sum(Invoice.final_amount), 0))
            .filter(
                Invoice.status == InvoiceStatus.PAID,
                Invoice.created_at >= month_start_dt,
                Invoice.created_at <= month_end_dt,
                Invoice.deleted_at.is_(None),
            )
            .scalar()
        )
        revenue_total = float(revenue_total_raw or 0)
        payroll_to_revenue_ratio = (
            round(payroll_total / revenue_total * 100.0, 1) if revenue_total > 0 else None
        )

        finance_payroll_comparison = {
            "month": period_str,
            "total_payroll_cost": payroll_total,
            "total_tuition_revenue": revenue_total,
            "payroll_to_revenue_ratio": payroll_to_revenue_ratio,
        }

        # 6. Pending action queues
        pending_substitutions = (
            db.query(SubstitutionRequest)
            .filter(
                SubstitutionRequest.status.in_(
                    [
                        SubstitutionStatus.PENDING,
                        SubstitutionStatus.ACCEPTED,
                        SubstitutionStatus.ADMIN_ASSIGNED,
                    ]
                ),
                SubstitutionRequest.deleted_at.is_(None),
            )
            .count()
        )
        pending_kpi_disputes = (
            db.query(KpiDispute)
            .filter(KpiDispute.status == DisputeStatus.PENDING)
            .count()
        )
        pending_kpi_approvals = (
            db.query(KPIRecord)
            .filter(
                KPIRecord.approval_status.in_(
                    [ApprovalStatus.DRAFT, ApprovalStatus.SUBMITTED]
                )
            )
            .count()
        )
        pending_absence_requests = (
            db.query(AbsenceRequest)
            .filter(
                AbsenceRequest.status == AbsenceRequestStatus.PENDING,
                AbsenceRequest.deleted_at.is_(None),
            )
            .count()
        )

        return {
            "month": period_str,
            "session_metrics": {
                "total_sessions": total_sessions,
                "status_counts": status_counts,
                "completion_rate": completion_rate,
                "cancellation_rate": cancellation_rate,
            },
            "attendance_overview": {
                "average_attendance_rate": avg_attendance_rate,
                "min_required_rate": min_rate,
                "alert_absence_count": alert_absences,
                "low_attendance_students_count": low_attendance_students_count,
                "alert_classes": alert_classes,
            },
            "teacher_workload": teacher_workload,
            "kpi_distribution": kpi_distribution,
            "finance_payroll_comparison": finance_payroll_comparison,
            "pending_queues": {
                "pending_substitutions": int(pending_substitutions or 0),
                "pending_kpi_disputes": int(pending_kpi_disputes or 0),
                "pending_kpi_approvals": int(pending_kpi_approvals or 0),
                "pending_absence_requests": int(pending_absence_requests or 0),
            },
        }


operations_overview_service = OperationsOverviewService()
