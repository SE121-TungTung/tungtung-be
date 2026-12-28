"""
Phase P2 ERP Operations & Data Locks Test Suite.

Covers:
- Student absence requests (create, duplicate/past block, unauthorized review, reject, approve -> EXCUSED)
- Personal attendance summary (rate, remaining allowed absences, certificate eligibility)
- Auto absent threshold alerts inside bulk_mark_attendance
- Session feedback (completed-only, upsert, summary anonymization) + 9th KPI auto-metric STUDENT_SATISFACTION
- Teacher salary confirm & salary dispute + dispute resolution with kpi_record_id=None
- Session journal updates & audit
- Make-up session scheduling (status validation, teacher/room conflict 409, linked creation)
- Center Admin Operations Overview aggregation math
- Closed KPIPeriod lock (update_metrics, calculate_record, support_calc_service.save_and_apply)
- Payroll lock on attendance (bulk_mark_attendance, admin_override_attendance, review_absence_request approve)
- Audited post-session admin attendance override
"""

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.core.exceptions import APIException
from app.models.academic import Class, ClassEnrollment, EnrollmentStatus, Room
from app.models.kpi import (
    ApprovalStatus,
    ContractType,
    DisputeStatus,
    KPIPeriod,
    KPIRecord,
    KpiDispute,
    Salary,
    SalaryStatus,
)
from app.models.session_attendance import (
    AbsenceRequest,
    AbsenceRequestStatus,
    AttendanceRecord,
    AttendanceStatus,
    ClassSession,
    SessionFeedback,
    SessionStatus,
)
from app.models.user import User, UserRole
from app.schemas.academic.attendance import (
    AbsenceRequestCreate,
    AbsenceRequestReview,
    AdminAttendanceOverrideRequest,
    AttendanceUpdateItem,
    BatchAttendanceRequest,
    SessionFeedbackCreate,
    SessionJournalUpdate,
)
from app.schemas.kpi.kpi import KpiDisputeResolveRequest, SupportCalcRequest, UpdateMetricsRequest
from app.schemas.schedule.schedule import MakeupSessionCreate
from app.services.academic.attendance_service import AttendanceService
from app.services.analytics.operations_service import OperationsOverviewService
from app.services.kpi.auto_metrics import AUTO_METRIC_CATALOG, compute_auto_metric
from app.services.kpi.calculation_service import KPICalculationService
from app.services.kpi.dispute_service import KpiDisputeService
from app.services.kpi.payroll_service import SalaryService
from app.services.kpi.record_service import KPIRecordService, ensure_period_open
from app.services.kpi.support_calc_service import SupportCalcService
from app.services.schedule.schedule_service import ScheduleService


def _mock_query(first_val=None, all_val=None, count_val=0, scalar_val=0):
    q = MagicMock()
    q.filter.return_value = q
    q.join.return_value = q
    q.outerjoin.return_value = q
    q.order_by.return_value = q
    q.group_by.return_value = q
    q.offset.return_value = q
    q.limit.return_value = q
    q.with_for_update.return_value = q
    q.first.return_value = first_val
    q.all.return_value = all_val if all_val is not None else []
    q.count.return_value = count_val
    q.scalar.return_value = scalar_val
    return q


def _make_user(role=UserRole.STUDENT, first="An", last="Nguyen"):
    return SimpleNamespace(id=uuid4(), role=role, first_name=first, last_name=last)


def _make_session(class_id=None, teacher_id=None, status=SessionStatus.SCHEDULED, session_date=None):
    return SimpleNamespace(
        id=uuid4(),
        class_id=class_id or uuid4(),
        teacher_id=teacher_id or uuid4(),
        substitute_teacher_id=None,
        room_id=uuid4(),
        session_date=session_date or (date.today() + timedelta(days=2)),
        start_time=time(18, 0),
        end_time=time(20, 0),
        time_slots=[1, 2],
        topic="Unit 1",
        status=status,
        attendance_taken=False,
        actual_start_time=None,
        actual_end_time=None,
        lesson_summary=None,
        homework_assigned=None,
        makeup_for_session_id=None,
    )


# ============================================================
# 1. Absence Requests & Auto-EXCUSED
# ============================================================

def test_absence_request_create_blocks_past_and_non_scheduled():
    svc = AttendanceService()
    student_id = uuid4()

    completed = _make_session(status=SessionStatus.COMPLETED)
    db1 = MagicMock()
    db1.query.return_value = _mock_query(first_val=completed)
    with pytest.raises(APIException) as exc:
        svc.create_absence_request(db1, student_id, AbsenceRequestCreate(session_id=completed.id, reason="Bi om nang"))
    assert exc.value.code == "INVALID_SESSION_STATUS"

    past = _make_session(status=SessionStatus.SCHEDULED, session_date=date.today() - timedelta(days=3))
    db2 = MagicMock()
    db2.query.return_value = _mock_query(first_val=past)
    with pytest.raises(APIException) as exc2:
        svc.create_absence_request(db2, student_id, AbsenceRequestCreate(session_id=past.id, reason="Bi om nang"))
    assert exc2.value.code == "PAST_SESSION"


def test_absence_request_approve_upserts_excused_and_audits():
    svc = AttendanceService()
    teacher = _make_user(UserRole.TEACHER, "Minh", "Tran")
    student = _make_user(UserRole.STUDENT, "Lan", "Le")
    session = _make_session(teacher_id=teacher.id)
    clazz = SimpleNamespace(id=session.class_id, name="IELTS 6.5", teacher_id=teacher.id, ta_id=None)
    req = SimpleNamespace(
        id=uuid4(),
        student_id=student.id,
        session_id=session.id,
        class_id=session.class_id,
        reason="Bi cum 2 ngay",
        status=AbsenceRequestStatus.PENDING,
        reviewed_by=None,
        reviewed_at=None,
        review_note=None,
        created_at=datetime.now(timezone.utc),
    )

    db = MagicMock()
    db.query.side_effect = [
        _mock_query(first_val=req),      # lock AbsenceRequest
        _mock_query(first_val=session),  # ClassSession
        _mock_query(first_val=clazz),    # Class (teacher auth check)
        _mock_query(first_val=None),     # Salary payroll lock check (unlocked)
        _mock_query(first_val=None),     # Existing AttendanceRecord -> insert new EXCUSED
        _mock_query(first_val=student),  # _serialize_absence_request: User
        _mock_query(first_val=session),  # _serialize_absence_request: Session
        _mock_query(first_val=clazz),    # _serialize_absence_request: Class
    ]

    with patch("app.services.academic.attendance_service.audit_service.log") as mock_audit, \
         patch.object(svc, "update_enrollment_attendance_rate", return_value=1):
        res = svc.review_absence_request(
            db, req.id, teacher, AbsenceRequestReview(action="approve", review_note="Dong y")
        )

    assert req.status == AbsenceRequestStatus.APPROVED
    assert res.status == AbsenceRequestStatus.APPROVED
    added = [c.args[0] for c in db.add.call_args_list]
    excused_records = [o for o in added if isinstance(o, AttendanceRecord)]
    assert len(excused_records) == 1
    assert excused_records[0].status == AttendanceStatus.EXCUSED
    mock_audit.assert_called_once()


def test_absence_request_reject_and_unauthorized_reviewer():
    svc = AttendanceService()
    stranger = _make_user(UserRole.TEACHER, "Khac", "GV")
    session = _make_session(teacher_id=uuid4())
    clazz = SimpleNamespace(id=session.class_id, name="IELTS 6.5", teacher_id=session.teacher_id, ta_id=None)
    req = SimpleNamespace(
        id=uuid4(), student_id=uuid4(), session_id=session.id, class_id=session.class_id,
        reason="Ban viec gia dinh", status=AbsenceRequestStatus.PENDING,
        reviewed_by=None, reviewed_at=None, review_note=None, created_at=datetime.now(timezone.utc),
    )

    db_unauth = MagicMock()
    db_unauth.query.side_effect = [
        _mock_query(first_val=req),
        _mock_query(first_val=session),
        _mock_query(first_val=clazz),
    ]
    with pytest.raises(APIException) as exc:
        svc.review_absence_request(db_unauth, req.id, stranger, AbsenceRequestReview(action="reject"))
    assert exc.value.status_code == 403

    admin = _make_user(UserRole.CENTER_ADMIN, "Admin", "He")
    db_rej = MagicMock()
    db_rej.query.side_effect = [
        _mock_query(first_val=req),
        _mock_query(first_val=session),
        _mock_query(first_val=None),
        _mock_query(first_val=session),
        _mock_query(first_val=clazz),
    ]
    with patch("app.services.academic.attendance_service.audit_service.log"):
        res = svc.review_absence_request(
            db_rej, req.id, admin, AbsenceRequestReview(action="reject", review_note="Thieu minh chung")
        )
    assert res.status == AbsenceRequestStatus.REJECTED


def test_absence_request_duplicate_blocked():
    svc = AttendanceService()
    session = _make_session()
    enroll = SimpleNamespace(id=uuid4())
    existing = SimpleNamespace(id=uuid4(), status=AbsenceRequestStatus.PENDING)
    db = MagicMock()
    db.query.side_effect = [
        _mock_query(first_val=session),
        _mock_query(first_val=enroll),
        _mock_query(first_val=existing),
    ]
    with pytest.raises(APIException) as exc:
        svc.create_absence_request(db, uuid4(), AbsenceRequestCreate(session_id=session.id, reason="Trung lich thi"))
    assert exc.value.code == "DUPLICATE_ABSENCE_REQUEST"


# ============================================================
# 2. Personal Attendance Summary & Auto Absent Alerts
# ============================================================

def test_student_personal_attendance_summary():
    svc = AttendanceService()
    class_id = uuid4()
    student_id = uuid4()
    clazz = SimpleNamespace(id=class_id, name="TOEIC 650")
    enroll = SimpleNamespace(id=uuid4())
    db = MagicMock()
    db.query.side_effect = [
        _mock_query(first_val=clazz),
        _mock_query(first_val=enroll),
        _mock_query(count_val=20),  # total_sessions -> 20% = max 4 allowed absences
    ]
    with patch.object(svc, "_get_config", return_value={
        "min_rate_percent": 80.0,
        "grace_period_min": 5,
        "early_checkin_min": 15,
        "alert_absence_count": 3,
    }), patch.object(svc, "_count_by_status", return_value={
        AttendanceStatus.PRESENT: 7,
        AttendanceStatus.LATE: 1,
        AttendanceStatus.ABSENT: 2,
        AttendanceStatus.EXCUSED: 1,
    }):
        res = svc.get_student_class_summary(db, class_id, student_id)

    assert res.attendance_rate == 80.0
    assert res.remaining_allowed_absences == 2  # max 4 - 2 absent
    assert res.certificate_eligible is True
    assert res.excused_count == 1


def test_emit_absent_threshold_alerts():
    svc = AttendanceService()
    session = _make_session()
    student_id = uuid4()
    admin_id = uuid4()
    clazz = SimpleNamespace(id=session.class_id, name="IELTS Foundation", teacher_id=session.teacher_id)
    admin = SimpleNamespace(id=admin_id)
    student = _make_user(UserRole.STUDENT, "Nam", "Pham")

    db = MagicMock()
    db.query.side_effect = [
        _mock_query(first_val=clazz),
        _mock_query(all_val=[admin]),
        _mock_query(first_val=student),
    ]
    items = [AttendanceUpdateItem(student_id=student_id, status=AttendanceStatus.ABSENT)]

    with patch.object(svc, "_get_config", return_value={"alert_absence_count": 3}), \
         patch.object(svc, "_count_by_status", return_value={AttendanceStatus.ABSENT: 3}), \
         patch("app.services.system.notification_service.notification_service.send_notification_sync") as mock_noti:
        svc._emit_absent_threshold_alerts(db, session, items)

    assert mock_noti.call_count == 3  # student + teacher + admin


# ============================================================
# 3. Session Feedback & 9th Auto-Metric STUDENT_SATISFACTION
# ============================================================

def test_session_feedback_and_anonymized_summary():
    svc = AttendanceService()
    session = _make_session(status=SessionStatus.SCHEDULED)
    student = _make_user(UserRole.STUDENT, "Hoa", "Vu")

    db_not_done = MagicMock()
    db_not_done.query.return_value = _mock_query(first_val=session)
    with pytest.raises(APIException) as exc:
        svc.submit_session_feedback(db_not_done, session.id, student.id, SessionFeedbackCreate(rating=5))
    assert exc.value.code == "SESSION_NOT_COMPLETED"

    session.status = SessionStatus.COMPLETED
    db_ok = MagicMock()
    db_ok.query.side_effect = [
        _mock_query(first_val=session),
        _mock_query(first_val=SimpleNamespace(id=uuid4())),  # enrollment
        _mock_query(first_val=None),  # no existing feedback
    ]
    db_ok.refresh.side_effect = lambda obj: setattr(obj, "id", uuid4())
    res = svc.submit_session_feedback(
        db_ok, session.id, student.id, SessionFeedbackCreate(rating=5, comment="Bai giang de hieu")
    )
    assert res["rating"] == 5

    # Summary hides student identity for teacher
    fb1 = SimpleNamespace(id=uuid4(), student_id=student.id, rating=4, comment="Tot", created_at=datetime.now(timezone.utc))
    fb2 = SimpleNamespace(id=uuid4(), student_id=uuid4(), rating=5, comment="Tuyet voi", created_at=datetime.now(timezone.utc))
    db_sum = MagicMock()
    db_sum.query.side_effect = [
        _mock_query(first_val=session),
        _mock_query(all_val=[fb1, fb2]),
    ]
    teacher = _make_user(UserRole.TEACHER, "Minh", "Tran")
    summary = svc.get_session_feedback_summary(db_sum, session.id, teacher)
    assert summary.average_rating == 4.5
    assert summary.total_responses == 2
    assert summary.comments[0].student_name.startswith("Học viên ẩn danh")


def test_student_satisfaction_auto_metric():
    assert "STUDENT_SATISFACTION" in AUTO_METRIC_CATALOG
    db = MagicMock()
    db.query.return_value = _mock_query(all_val=[(5,), (4,), (5,)])
    val, evidence = compute_auto_metric(
        db, "STUDENT_SATISFACTION", uuid4(), date(2026, 12, 1), date(2026, 12, 31), UserRole.TEACHER
    )
    assert val == Decimal("4.67")
    assert evidence["denominator"] == 3
    assert evidence["source"] == "STUDENT_SATISFACTION"

    db_empty = MagicMock()
    db_empty.query.return_value = _mock_query(all_val=[])
    val_none, _ = compute_auto_metric(
        db_empty, "STUDENT_SATISFACTION", uuid4(), date(2026, 12, 1), date(2026, 12, 31), UserRole.TEACHER
    )
    assert val_none is None


# ============================================================
# 4. Salary Confirm & Salary Dispute Resolution
# ============================================================

def test_salary_confirm_and_dispute_and_resolve():
    svc = SalaryService()
    teacher_id = uuid4()
    other_id = uuid4()
    salary = SimpleNamespace(
        id=uuid4(),
        teacher_id=teacher_id,
        period="2026-12",
        contract_type=ContractType.FULL_TIME,
        lesson_count=20,
        base_salary_calc=Decimal("10000000"),
        kpi_bonus_calc=Decimal("1000000"),
        fixed_allowance=Decimal("500000"),
        total_adjustments=Decimal("0"),
        net_salary=Decimal("11500000"),
        status=SalaryStatus.APPROVED,
        approved_by=uuid4(),
        approved_at=datetime.now(timezone.utc),
        teacher_confirmed_at=None,
        bonus_from_kpi_period_id=None,
    )

    # Non-owner blocked
    db_other = MagicMock()
    db_other.query.return_value = _mock_query(first_val=salary)
    with pytest.raises(HTTPException) as exc:
        svc.confirm_salary(db_other, salary.id, other_id)
    assert exc.value.status_code == 403

    # Owner confirms
    db_ok = MagicMock()
    db_ok.query.side_effect = [
        _mock_query(first_val=salary),
        _mock_query(all_val=[]),  # enrich teachers
        _mock_query(all_val=[]),  # enrich adjustments
        _mock_query(all_val=[]),  # enrich open disputes
    ]
    with patch("app.services.kpi.payroll_service.audit_service.log"):
        confirmed = svc.confirm_salary(db_ok, salary.id, teacher_id)
    assert salary.teacher_confirmed_at is not None
    assert confirmed.teacher_confirmed_at is not None

    # Create salary dispute
    db_disp = MagicMock()
    db_disp.query.side_effect = [
        _mock_query(first_val=salary),
        _mock_query(first_val=None),  # no duplicate pending dispute
        _mock_query(first_val=_make_user(UserRole.TEACHER)),
        _mock_query(all_val=[]),  # admins
    ]
    db_disp.refresh.side_effect = lambda obj: setattr(obj, "id", uuid4())
    with patch("app.services.kpi.payroll_service.audit_service.log"):
        dispute = svc.create_salary_dispute(db_disp, salary.id, teacher_id, "Thieu 2 buoi day thay trong thang 12")
    assert dispute.dispute_type == "SALARY"
    assert dispute.kpi_record_id is None
    assert dispute.salary_id == salary.id

    # Resolve salary dispute without crashing on kpi_record_id=None
    disp_svc = KpiDisputeService()
    db_res = MagicMock()
    db_res.query.return_value = _mock_query(first_val=dispute)
    with patch("app.services.kpi.dispute_service.audit_service.log"), \
         patch("app.services.kpi.calculation_service.kpi_calculation_service.calculate_record") as mock_recalc:
        resolved = disp_svc.resolve_dispute(
            db_res,
            dispute.id,
            KpiDisputeResolveRequest(status=DisputeStatus.RESOLVED, resolution_note="Da dieu chinh ky sau"),
            uuid4(),
        )
    assert resolved.status == DisputeStatus.RESOLVED
    mock_recalc.assert_not_called()


# ============================================================
# 5. Session Journal & Make-up Session Scheduling
# ============================================================

def test_session_journal_update():
    svc = AttendanceService()
    teacher = _make_user(UserRole.TEACHER)
    session = _make_session(teacher_id=teacher.id)
    clazz = SimpleNamespace(id=session.class_id, teacher_id=teacher.id, ta_id=None)
    db = MagicMock()
    db.query.side_effect = [
        _mock_query(first_val=session),
        _mock_query(first_val=clazz),
    ]
    with patch("app.services.academic.attendance_service.audit_service.log") as mock_audit:
        res = svc.update_session_journal(
            db,
            session.id,
            teacher,
            SessionJournalUpdate(lesson_summary="Grammar past simple", homework_assigned="Workbook p.12"),
        )
    assert res["lesson_summary"] == "Grammar past simple"
    assert res["homework_assigned"] == "Workbook p.12"
    mock_audit.assert_called_once()


def test_makeup_session_conflicts_and_creation():
    sched_svc = ScheduleService(MagicMock(), MagicMock(), MagicMock(), MagicMock())
    orig = _make_session(status=SessionStatus.CANCELLED)
    payload = MakeupSessionCreate(
        session_date=date.today() + timedelta(days=5),
        start_time=time(18, 0),
        end_time=time(20, 0),
        room_id=uuid4(),
    )

    # Teacher conflict -> 409
    db_conflict = MagicMock()
    db_conflict.query.side_effect = [
        _mock_query(first_val=orig),
        _mock_query(first_val=SimpleNamespace(id=uuid4())),  # teacher conflict
    ]
    with pytest.raises(HTTPException) as exc:
        sched_svc.create_makeup_session(db_conflict, orig.id, payload)
    assert exc.value.status_code == 409

    # Success
    room = SimpleNamespace(id=payload.room_id, capacity=20)
    db_ok = MagicMock()
    db_ok.query.side_effect = [
        _mock_query(first_val=orig),
        _mock_query(first_val=None),  # no teacher conflict
        _mock_query(first_val=room),  # room exists
        _mock_query(first_val=None),  # no room conflict
        _mock_query(count_val=10),    # enrolled count <= capacity
        _mock_query(all_val=[]),      # notify students
    ]
    db_ok.refresh.side_effect = lambda obj: setattr(obj, "id", uuid4())
    with patch("app.services.system.audit_log_service.audit_service.log"):
        res = sched_svc.create_makeup_session(db_ok, orig.id, payload, actor_id=uuid4())
    assert res["makeup_for_session_id"] == str(orig.id)
    assert res["status"] == "scheduled"


# ============================================================
# 6. Center Admin Operations Overview
# ============================================================

def test_operations_overview_aggregation():
    svc = OperationsOverviewService()
    cid = uuid4()
    tid = uuid4()
    s1 = SimpleNamespace(
        id=uuid4(), class_id=cid, teacher_id=tid, substitute_teacher_id=None,
        start_time=time(8, 0), end_time=time(10, 0), status=SessionStatus.COMPLETED,
    )
    s2 = SimpleNamespace(
        id=uuid4(), class_id=cid, teacher_id=uuid4(), substitute_teacher_id=tid,
        start_time=time(14, 0), end_time=time(16, 0), status=SessionStatus.SCHEDULED,
    )
    s3 = SimpleNamespace(
        id=uuid4(), class_id=cid, teacher_id=tid, substitute_teacher_id=None,
        start_time=time(18, 0), end_time=time(20, 0), status=SessionStatus.CANCELLED,
    )
    period = SimpleNamespace(id=uuid4(), name="Thang 12/2026")
    db = MagicMock()
    db.query.side_effect = [
        _mock_query(all_val=[s1, s2, s3]),                                # ClassSession
        _mock_query(all_val=[
            (s1.id, uuid4(), AttendanceStatus.PRESENT),
            (s1.id, uuid4(), AttendanceStatus.ABSENT),
            (s1.id, uuid4(), AttendanceStatus.ABSENT),
        ]),                                                               # AttendanceRecord
        _mock_query(all_val=[(cid, "IELTS A")]),                          # Class names
        _mock_query(all_val=[(tid, "An", "Nguyen")]),                     # User teacher names
        _mock_query(first_val=period),                                    # KPIPeriod
        _mock_query(all_val=[(Decimal("85.0"),), (Decimal("55.0"),)]),    # KPIRecord scores
        _mock_query(scalar_val=Decimal("20000000")),                      # Salary sum
        _mock_query(scalar_val=Decimal("80000000")),                      # Invoice sum
        _mock_query(count_val=2),                                         # pending substitutions
        _mock_query(count_val=1),                                         # pending disputes
        _mock_query(count_val=4),                                         # pending kpi approvals
        _mock_query(count_val=3),                                         # pending absence requests
    ]
    with patch("app.services.analytics.operations_service.system_setting_service.get_setting_float", return_value=80.0), \
         patch("app.services.analytics.operations_service.system_setting_service.get_setting_int", return_value=3):
        out = svc.get_operations_overview(db, month="2026-12")

    assert out["session_metrics"]["total_sessions"] == 3
    assert out["session_metrics"]["completion_rate"] == 33.3
    assert out["session_metrics"]["cancellation_rate"] == 33.3
    assert out["attendance_overview"]["average_attendance_rate"] == 33.3
    assert len(out["attendance_overview"]["alert_classes"]) == 1
    assert out["teacher_workload"][0]["regular_hours"] == 2.0
    assert out["teacher_workload"][0]["substitute_hours"] == 2.0
    assert out["finance_payroll_comparison"]["payroll_to_revenue_ratio"] == 25.0
    assert out["kpi_distribution"]["avg_score"] == 70.0
    assert out["pending_queues"] == {
        "pending_substitutions": 2,
        "pending_kpi_disputes": 1,
        "pending_kpi_approvals": 4,
        "pending_absence_requests": 3,
    }


# ============================================================
# 7. Data Locks & Admin Attendance Override
# ============================================================

def test_closed_kpi_period_blocks_edits_and_recalc():
    closed_period = SimpleNamespace(id=uuid4(), is_active=False)
    record = SimpleNamespace(id=uuid4(), period_id=closed_period.id, template_id=uuid4(), staff_id=uuid4(), approval_status=ApprovalStatus.DRAFT)

    db_open = MagicMock()
    db_open.query.return_value = _mock_query(first_val=closed_period)
    with pytest.raises(HTTPException) as exc:
        ensure_period_open(db_open, closed_period.id)
    assert exc.value.status_code == 400

    # KPIRecordService.update_metrics
    rec_svc = KPIRecordService()
    db_rec = MagicMock()
    db_rec.query.side_effect = [_mock_query(first_val=record), _mock_query(first_val=closed_period)]
    with pytest.raises(HTTPException) as exc2:
        rec_svc.update_metrics(db_rec, record.id, UpdateMetricsRequest(metrics=[]))
    assert exc2.value.status_code == 400

    # KPICalculationService.calculate_record
    calc_svc = KPICalculationService()
    db_calc = MagicMock()
    db_calc.query.side_effect = [
        _mock_query(first_val=record),
        _mock_query(first_val=SimpleNamespace(id=record.template_id)),
        _mock_query(first_val=closed_period),
    ]
    with pytest.raises(ValueError, match="đã đóng"):
        calc_svc.calculate_record(db_calc, record.id)

    # SupportCalcService.save_and_apply
    sup_svc = SupportCalcService()
    db_sup = MagicMock()
    db_sup.query.side_effect = [_mock_query(first_val=record), _mock_query(first_val=closed_period)]
    with pytest.raises(HTTPException) as exc3:
        sup_svc.save_and_apply(
            db_sup,
            record.id,
            SupportCalcRequest(
                class_size=10, max_score=10, avg_threshold=5, above_avg_count=5, high_threshold=8, above_high_count=2
            ),
        )
    assert exc3.value.status_code == 400


def test_payroll_lock_and_admin_override_attendance():
    svc = AttendanceService()
    session = _make_session(status=SessionStatus.COMPLETED)
    locked_salary = SimpleNamespace(id=uuid4(), status=SalaryStatus.APPROVED)

    # Locked payroll blocks admin override
    db_locked = MagicMock()
    db_locked.query.side_effect = [
        _mock_query(first_val=session),
        _mock_query(first_val=locked_salary),
    ]
    with pytest.raises(APIException) as exc:
        svc.admin_override_attendance(
            db_locked,
            session.id,
            AdminAttendanceOverrideRequest(
                student_id=uuid4(), status=AttendanceStatus.PRESENT, reason="Hoc vien co mat quen quet QR"
            ),
            admin_id=uuid4(),
        )
    assert exc.value.code == "PAYROLL_LOCKED"

    # Unlocked payroll allows admin override on COMPLETED session with audit log
    existing_att = SimpleNamespace(id=uuid4(), status=AttendanceStatus.ABSENT, notes=None, check_in_time=None, marked_by=None)
    db_ok = MagicMock()
    db_ok.query.side_effect = [
        _mock_query(first_val=session),
        _mock_query(first_val=None),  # unlocked
        _mock_query(first_val=existing_att),
    ]
    with patch("app.services.academic.attendance_service.audit_service.log") as mock_audit:
        res = svc.admin_override_attendance(
            db_ok,
            session.id,
            AdminAttendanceOverrideRequest(
                student_id=uuid4(), status=AttendanceStatus.EXCUSED, reason="Da xac nhan giay benh vien"
            ),
            admin_id=uuid4(),
        )
    assert res["old_status"] == "absent"
    assert res["new_status"] == "excused"
    assert existing_att.status == AttendanceStatus.EXCUSED
    mock_audit.assert_called_once()


# ============================================================
# 8. UAT Hardening Regression Tests
# ============================================================

def test_student_satisfaction_unit_matches_metric_unit_enum():
    from app.models.kpi import MetricUnit

    entry = AUTO_METRIC_CATALOG["STUDENT_SATISFACTION"]
    assert entry["unit"] == MetricUnit.SCORE.value


def test_absent_threshold_alerts_route_teacher_to_class_page():
    svc = AttendanceService()
    session = _make_session()
    student_id = uuid4()
    admin = SimpleNamespace(id=uuid4())
    clazz = SimpleNamespace(id=session.class_id, name="IELTS A", teacher_id=session.teacher_id)
    student = _make_user(UserRole.STUDENT, "Nam", "Le")

    db = MagicMock()
    db.query.side_effect = [
        _mock_query(first_val=clazz),
        _mock_query(all_val=[admin]),
        _mock_query(first_val=student),
    ]
    items = [AttendanceUpdateItem(student_id=student_id, status=AttendanceStatus.ABSENT)]

    with patch.object(svc, "_get_config", return_value={"alert_absence_count": 3}), \
         patch.object(svc, "_count_by_status", return_value={AttendanceStatus.ABSENT: 3}), \
         patch("app.services.system.notification_service.notification_service.send_notification_sync") as mock_noti:
        svc._emit_absent_threshold_alerts(db, session, items)

    sent = {c.args[1].user_id: c.args[1].action_url for c in mock_noti.call_args_list}
    assert sent[admin.id] == "/admin/operations"
    assert sent[student_id] == "/student/class"
    assert sent[session.teacher_id] == f"/teacher/classes/{session.class_id}"


def test_salary_dispute_resolution_routes_to_salary_detail():
    disp_svc = KpiDisputeService()
    salary_id = uuid4()
    dispute = SimpleNamespace(
        id=uuid4(),
        kpi_record_id=None,
        salary_id=salary_id,
        dispute_type="SALARY",
        teacher_id=uuid4(),
        reason="Missing substitute pay",
        status=DisputeStatus.PENDING,
        resolution_note=None,
        resolved_by=None,
        resolved_at=None,
    )
    db = MagicMock()
    db.query.return_value = _mock_query(first_val=dispute)
    with patch("app.services.kpi.dispute_service.audit_service.log"), \
         patch("app.services.system.notification_service.notification_service.send_notification_sync") as mock_noti:
        disp_svc.resolve_dispute(
            db,
            dispute.id,
            KpiDisputeResolveRequest(status=DisputeStatus.RESOLVED, resolution_note="Da dieu chinh luong"),
            uuid4(),
        )
    assert mock_noti.call_args.args[1].action_url == f"/teacher/salary/{salary_id}"


def test_payroll_does_not_double_pay_substitute_hours_for_part_time():
    from app.models.kpi import JobStatus, TeacherPayrollConfig
    from app.services.kpi.payroll_service import PayrollRunService

    run_svc = PayrollRunService()
    run = SimpleNamespace(id=uuid4(), period="2026-12", status=JobStatus.PENDING, error_log=None, finished_at=None, total_processed=0)
    kpi_period = SimpleNamespace(id=uuid4(), start_date=date(2026, 12, 1), end_date=date(2026, 12, 31))
    teacher_id = uuid4()
    kpi_rec = SimpleNamespace(
        id=uuid4(), staff_id=teacher_id, period_id=kpi_period.id,
        approval_status=ApprovalStatus.APPROVED, teaching_hours=Decimal("10.0"), bonus_amount=Decimal("0"),
    )
    cfg = SimpleNamespace(
        teacher_id=teacher_id, contract_type=ContractType.PART_TIME,
        base_salary=Decimal("0"), lesson_rate=Decimal("200000"), fixed_allowance=Decimal("0"),
    )
    reg_session = SimpleNamespace(start_time=time(8, 0), end_time=time(10, 0))  # 2h regular

    added = []
    db = MagicMock()
    db.add.side_effect = lambda obj: added.append(obj)
    db.flush.side_effect = lambda: [setattr(o, "id", uuid4()) for o in added if getattr(o, "id", None) is None]
    db.query.side_effect = [
        _mock_query(first_val=run),                 # PayrollRun
        _mock_query(first_val=kpi_period),          # KPIPeriod
        _mock_query(all_val=[kpi_rec]),             # KPIRecord list
        _mock_query(first_val=cfg),                 # TeacherPayrollConfig
        _mock_query(first_val=None),                # existing Salary
        _mock_query(all_val=[reg_session]),         # monthly regular sessions (2h)
        _mock_query(count_val=1),                   # monthly substitute sessions (1 session)
        _mock_query(first_val=None),                # already_paid bonus
        _mock_query(first_val=None),                # admin fallback for sub adj
    ]

    with patch("app.core.database.SessionLocal", return_value=db), \
         patch("app.services.kpi.payroll_service.audit_service.log"), \
         patch("app.services.system.system_setting_service.system_setting_service.get_setting_float", return_value=1.0):
        run_svc._process_payroll(run.id, "2026-12", actor_id=uuid4())

    salaries = [o for o in added if isinstance(o, Salary)]
    assert len(salaries) == 1
    # Regular 2h * 200k = 400k; sub 1 * 200k = 200k; net = 600k (NOT 10h*200k + 200k!)
    assert salaries[0].base_salary_calc == Decimal("400000.00")
    assert salaries[0].total_adjustments == Decimal("200000")
    assert salaries[0].net_salary == Decimal("600000.00")


def test_delete_session_endpoint_is_awaited():
    import inspect
    from app.routers.schedule import delete_session

    src = inspect.getsource(delete_session)
    assert "await schedule_service.delete_session" in src


def test_auto_schedule_apply_injects_current_user():
    import inspect
    from app.routers.auto_schedule import apply_auto_proposal

    sig = inspect.signature(apply_auto_proposal)
    assert "current_user" in sig.parameters
