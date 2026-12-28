"""P0 ERP hardening & full branch coverage tests.

Covers:
1. Substitution state machine (create validations, Flow A, Flow B, double-accept blocked,
   conflict check, decline, reject, cancel)
2. Attendance session lifecycle + local SVG QR generation + auto-close + self/global QR check-in
3. Schedule weekly linkage (scheduled/in_progress/completed, is_substitute, substituted_by_name)
4. Payroll hardening (RBAC, approve lock + UTC + audit, pay lock + wallet + tx + audit,
   add_adjustment allowance/deduction, update_config, cross-year KPI period lookup,
   DRAFT re-run without db.case error, APPROVED no duplicate sub-pay, precheck)
5. Dispute hardening (48h naive/aware, non-APPROVED 403, duplicate 409, resolve RESOLVED/REJECTED)
"""

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.core.exceptions import APIException
from app.models.audit_log import AuditAction
from app.models.kpi import (
    AdjustmentType,
    ApprovalStatus,
    ContractType,
    DisputeStatus,
    JobStatus,
    SalaryStatus,
)
from app.models.session_attendance import AttendanceStatus, SessionStatus
from app.models.substitution import SubstitutionStatus
from app.models.user import UserRole
from app.schemas.academic.attendance import AttendanceUpdateItem, BatchAttendanceRequest
from app.schemas.academic.substitution import SubstitutionRequestCreate
from app.schemas.kpi.kpi import (
    KpiDisputeCreate,
    KpiDisputeResolveRequest,
    SalaryAdjustmentCreate,
    TeacherPayrollConfigUpdate,
)
from app.services.academic.attendance_service import (
    APP_TZ,
    _now_utc,
    _render_qr_svg_data_uri,
    _session_dt,
    attendance_service,
)
from app.services.academic.substitution_service import substitution_service
from app.services.kpi.dispute_service import kpi_dispute_service
from app.services.kpi.payroll_service import (
    payroll_run_service,
    salary_service,
    teacher_payroll_config_service,
)
from app.services.schedule.schedule_service import ScheduleService


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_query_mock(first_val=None, all_val=None, count_val=0, scalar_val=0):
    q = MagicMock()
    q.filter.return_value = q
    q.join.return_value = q
    q.outerjoin.return_value = q
    q.options.return_value = q
    q.order_by.return_value = q
    q.with_for_update.return_value = q
    q.first.return_value = first_val
    q.all.return_value = all_val if all_val is not None else []
    q.count.return_value = count_val
    q.scalar.return_value = scalar_val
    q.delete.return_value = 0
    return q


def _make_salary(**overrides):
    base = dict(
        id=uuid4(),
        teacher_id=uuid4(),
        period="2026-12",
        contract_type=ContractType.FULL_TIME,
        lesson_count=20,
        base_salary_calc=Decimal("10000000"),
        kpi_bonus_calc=Decimal("2000000"),
        fixed_allowance=Decimal("500000"),
        total_adjustments=Decimal("0"),
        net_salary=Decimal("12500000"),
        status=SalaryStatus.DRAFT,
        approved_by=None,
        approved_at=None,
        bonus_from_kpi_period_id=None,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


# ---------------------------------------------------------------------------
# 1. Substitution State Machine Tests
# ---------------------------------------------------------------------------

class TestSubstitutionStateMachine:
    def test_create_request_404_when_session_missing(self):
        db = MagicMock()
        db.query.return_value = _make_query_mock(first_val=None)
        payload = SubstitutionRequestCreate(class_session_id=uuid4(), reason="Bận")
        with pytest.raises(APIException) as exc:
            substitution_service.create_request(db, payload, uuid4())
        assert exc.value.status_code == 404

    def test_create_request_403_when_not_owner(self):
        session = SimpleNamespace(
            id=uuid4(), teacher_id=uuid4(), status=SessionStatus.SCHEDULED, time_slots=[1]
        )
        db = MagicMock()
        db.query.return_value = _make_query_mock(first_val=session)
        payload = SubstitutionRequestCreate(class_session_id=session.id, reason="Bận")
        with pytest.raises(APIException) as exc:
            substitution_service.create_request(db, payload, uuid4())
        assert exc.value.status_code == 403

    def test_create_request_400_when_session_completed(self):
        owner = uuid4()
        session = SimpleNamespace(
            id=uuid4(), teacher_id=owner, status=SessionStatus.COMPLETED, time_slots=[1]
        )
        db = MagicMock()
        db.query.return_value = _make_query_mock(first_val=session)
        payload = SubstitutionRequestCreate(class_session_id=session.id, reason="Bận")
        with pytest.raises(APIException) as exc:
            substitution_service.create_request(db, payload, owner)
        assert exc.value.status_code == 400
        assert exc.value.code == "SESSION_NOT_ACTIVE"

    def test_create_request_400_when_self_substitute(self):
        owner = uuid4()
        session = SimpleNamespace(
            id=uuid4(), teacher_id=owner, status=SessionStatus.SCHEDULED, time_slots=[1]
        )
        db = MagicMock()
        db.query.return_value = _make_query_mock(first_val=session)
        payload = SubstitutionRequestCreate(
            class_session_id=session.id, target_substitute_id=owner, reason="Bận"
        )
        with pytest.raises(APIException) as exc:
            substitution_service.create_request(db, payload, owner)
        assert exc.value.status_code == 400
        assert exc.value.code == "INVALID_SUBSTITUTE"

    def test_create_request_400_when_duplicate_active_request(self):
        owner = uuid4()
        session = SimpleNamespace(
            id=uuid4(), teacher_id=owner, status=SessionStatus.SCHEDULED, time_slots=[1]
        )
        db = MagicMock()
        db.query.side_effect = [
            _make_query_mock(first_val=session),
            _make_query_mock(first_val=SimpleNamespace(id=uuid4())),
        ]
        payload = SubstitutionRequestCreate(class_session_id=session.id, reason="Bận")
        with pytest.raises(APIException) as exc:
            substitution_service.create_request(db, payload, owner)
        assert exc.value.status_code == 400
        assert exc.value.code == "REQUEST_EXISTS"

    def test_create_open_request_happy_path(self):
        owner = uuid4()
        session = SimpleNamespace(
            id=uuid4(),
            teacher_id=owner,
            status=SessionStatus.SCHEDULED,
            session_date=date.today() + timedelta(days=2),
            time_slots=[1],
            session_class=SimpleNamespace(name="IEL-01"),
        )
        db = MagicMock()
        db.query.side_effect = [
            _make_query_mock(first_val=session),
            _make_query_mock(first_val=None),
            _make_query_mock(first_val=SimpleNamespace(first_name="GV", last_name="A")),
            _make_query_mock(all_val=[]),
        ]
        payload = SubstitutionRequestCreate(class_session_id=session.id, reason="Công tác")
        with patch.object(substitution_service, "_get_request_by_id", side_effect=lambda _d, _i: SimpleNamespace(id=_i, status=SubstitutionStatus.PENDING)):
            with patch("app.services.academic.substitution_service.audit_service.log") as mock_audit:
                res = substitution_service.create_request(db, payload, owner)
        assert res.status == SubstitutionStatus.PENDING
        assert mock_audit.called

    def test_flow_a_full_path_accept_then_admin_approve(self):
        req_id = uuid4()
        session_id = uuid4()
        requester_id = uuid4()
        sub_id = uuid4()
        admin_id = uuid4()

        sub_req = SimpleNamespace(
            id=req_id,
            class_session_id=session_id,
            requesting_teacher_id=requester_id,
            target_substitute_id=None,
            status=SubstitutionStatus.PENDING,
            resolved_by=None,
            resolved_at=None,
            admin_note=None,
            updated_by=None,
        )
        session = SimpleNamespace(
            id=session_id,
            class_id=uuid4(),
            session_date=date.today() + timedelta(days=1),
            time_slots=[1, 2],
            substitute_teacher_id=None,
            session_class=SimpleNamespace(name="IEL-02"),
        )

        db = MagicMock()
        db.query.side_effect = [
            _make_query_mock(first_val=sub_req),
            _make_query_mock(first_val=session),
            _make_query_mock(all_val=[]),  # conflict check
            _make_query_mock(first_val=SimpleNamespace(first_name="Sub", last_name="GV")),
            _make_query_mock(all_val=[]),  # admins
        ]
        with patch.object(substitution_service, "_get_request_by_id", return_value=sub_req):
            with patch("app.services.academic.substitution_service.audit_service.log"):
                with patch("app.services.system.notification_service.notification_service.send_notification_sync"):
                    substitution_service.substitute_accept(db, req_id, sub_id)

        assert sub_req.status == SubstitutionStatus.ACCEPTED
        assert sub_req.target_substitute_id == sub_id
        assert session.substitute_teacher_id is None

        # Admin approves ACCEPTED -> APPROVED and updates session
        db.query.side_effect = [
            _make_query_mock(first_val=sub_req),
            _make_query_mock(first_val=session),
            _make_query_mock(all_val=[]),
        ]
        with patch.object(substitution_service, "_get_request_by_id", return_value=sub_req):
            with patch("app.services.academic.substitution_service.audit_service.log") as mock_audit:
                with patch("app.services.system.notification_service.notification_service.send_notification_sync"):
                    substitution_service.admin_approve(db, req_id, admin_id, admin_note="OK")

        assert sub_req.status == SubstitutionStatus.APPROVED
        assert session.substitute_teacher_id == sub_id
        assert mock_audit.call_args.kwargs["action"] == AuditAction.APPROVE

    def test_double_accept_cannot_bypass_admin(self):
        req_id = uuid4()
        session_id = uuid4()
        sub_id = uuid4()
        sub_req = SimpleNamespace(
            id=req_id,
            class_session_id=session_id,
            requesting_teacher_id=uuid4(),
            target_substitute_id=sub_id,
            status=SubstitutionStatus.ACCEPTED,
            updated_by=None,
        )
        session = SimpleNamespace(
            id=session_id,
            session_date=date.today() + timedelta(days=1),
            time_slots=[1, 2],
            substitute_teacher_id=None,
        )
        db = MagicMock()
        db.query.side_effect = [
            _make_query_mock(first_val=sub_req),
            _make_query_mock(first_val=session),
        ]
        with pytest.raises(APIException) as exc:
            substitution_service.substitute_accept(db, req_id, sub_id)
        assert exc.value.status_code == 400
        assert exc.value.code == "AWAITING_ADMIN_APPROVAL"
        assert sub_req.status == SubstitutionStatus.ACCEPTED
        assert session.substitute_teacher_id is None

    def test_flow_b_admin_assign_then_substitute_confirm(self):
        req_id = uuid4()
        session_id = uuid4()
        requester_id = uuid4()
        sub_id = uuid4()
        admin_id = uuid4()

        sub_req = SimpleNamespace(
            id=req_id,
            class_session_id=session_id,
            requesting_teacher_id=requester_id,
            target_substitute_id=None,
            status=SubstitutionStatus.PENDING,
            resolved_by=None,
            resolved_at=None,
            admin_note=None,
            updated_by=None,
        )
        session = SimpleNamespace(
            id=session_id,
            class_id=uuid4(),
            session_date=date.today() + timedelta(days=2),
            start_time=time(8, 0),
            end_time=time(9, 30),
            time_slots=[1],
            substitute_teacher_id=None,
            session_class=SimpleNamespace(name="IELTS-01"),
        )
        db = MagicMock()
        db.query.side_effect = [
            _make_query_mock(first_val=sub_req),
            _make_query_mock(first_val=session),
            _make_query_mock(all_val=[]),
        ]
        with patch.object(substitution_service, "_get_request_by_id", return_value=sub_req):
            with patch("app.services.academic.substitution_service.audit_service.log") as mock_audit:
                with patch("app.services.system.notification_service.notification_service.send_notification_sync"):
                    substitution_service.admin_approve(db, req_id, admin_id, target_substitute_id=sub_id)
        assert sub_req.status == SubstitutionStatus.ADMIN_ASSIGNED
        assert session.substitute_teacher_id is None
        assert mock_audit.call_args.kwargs["action"] == AuditAction.APPROVE

        db.query.side_effect = [
            _make_query_mock(first_val=sub_req),
            _make_query_mock(first_val=session),
            _make_query_mock(all_val=[]),
            _make_query_mock(first_val=SimpleNamespace(first_name="Sub", last_name="GV")),
            _make_query_mock(all_val=[]),
        ]
        with patch.object(substitution_service, "_get_request_by_id", return_value=sub_req):
            with patch("app.services.academic.substitution_service.audit_service.log"):
                with patch("app.services.system.notification_service.notification_service.send_notification_sync"):
                    substitution_service.substitute_accept(db, req_id, sub_id)
        assert sub_req.status == SubstitutionStatus.APPROVED
        assert session.substitute_teacher_id == sub_id

    def test_conflict_check_blocks_overlapping_substitute(self):
        requester_id = uuid4()
        sub_id = uuid4()
        session = SimpleNamespace(
            id=uuid4(),
            teacher_id=requester_id,
            session_date=date.today() + timedelta(days=1),
            time_slots=[1, 2],
            status=SessionStatus.SCHEDULED,
        )
        conflicting_session = SimpleNamespace(id=uuid4(), time_slots=[2, 3])
        db = MagicMock()
        db.query.side_effect = [
            _make_query_mock(first_val=session),
            _make_query_mock(first_val=None),
            _make_query_mock(all_val=[conflicting_session]),
        ]
        payload = SubstitutionRequestCreate(
            class_session_id=session.id, target_substitute_id=sub_id, reason="Bận họp"
        )
        with pytest.raises(APIException) as exc:
            substitution_service.create_request(db, payload, requester_id)
        assert exc.value.status_code == 409
        assert exc.value.code == "TEACHER_SCHEDULE_CONFLICT"

    def test_substitute_decline_permissions_and_status(self):
        sub_id = uuid4()
        req = SimpleNamespace(
            id=uuid4(),
            class_session_id=uuid4(),
            requesting_teacher_id=uuid4(),
            target_substitute_id=sub_id,
            status=SubstitutionStatus.ADMIN_ASSIGNED,
            updated_by=None,
        )
        db = MagicMock()
        db.query.return_value = _make_query_mock(first_val=req)
        with pytest.raises(APIException) as exc:
            substitution_service.substitute_decline(db, req.id, uuid4())
        assert exc.value.status_code == 403

        db.query.side_effect = [
            _make_query_mock(first_val=req),
            _make_query_mock(first_val=SimpleNamespace(first_name="A", last_name="B")),
            _make_query_mock(first_val=None),
        ]
        with patch.object(substitution_service, "_get_request_by_id", return_value=req):
            with patch("app.services.academic.substitution_service.audit_service.log") as mock_audit:
                with patch("app.services.system.notification_service.notification_service.send_notification_sync"):
                    substitution_service.substitute_decline(db, req.id, sub_id)
        assert req.status == SubstitutionStatus.DECLINED
        assert mock_audit.call_args.kwargs["action"] == AuditAction.REJECT

    def test_admin_reject_works_from_active_and_blocks_approved(self):
        admin_id = uuid4()
        approved_req = SimpleNamespace(id=uuid4(), status=SubstitutionStatus.APPROVED)
        db = MagicMock()
        db.query.return_value = _make_query_mock(first_val=approved_req)
        with pytest.raises(APIException) as exc:
            substitution_service.admin_reject(db, approved_req.id, admin_id)
        assert exc.value.status_code == 400

        req = SimpleNamespace(
            id=uuid4(),
            class_session_id=uuid4(),
            requesting_teacher_id=uuid4(),
            target_substitute_id=uuid4(),
            status=SubstitutionStatus.ADMIN_ASSIGNED,
            resolved_by=None,
            resolved_at=None,
            admin_note=None,
            updated_by=None,
        )
        db.query.side_effect = [
            _make_query_mock(first_val=req),
            _make_query_mock(first_val=None),
        ]
        with patch.object(substitution_service, "_get_request_by_id", return_value=req):
            with patch("app.services.academic.substitution_service.audit_service.log") as mock_audit:
                with patch("app.services.system.notification_service.notification_service.send_notification_sync"):
                    substitution_service.admin_reject(db, req.id, admin_id, admin_note="Không đủ ĐK")
        assert req.status == SubstitutionStatus.REJECTED
        assert mock_audit.call_args.kwargs["action"] == AuditAction.REJECT

    def test_cancel_request_rbac_and_status(self):
        requester_id = uuid4()
        req = SimpleNamespace(
            id=uuid4(),
            requesting_teacher_id=requester_id,
            status=SubstitutionStatus.PENDING,
            updated_by=None,
        )
        db = MagicMock()
        db.query.return_value = _make_query_mock(first_val=req)
        with pytest.raises(APIException) as exc:
            substitution_service.cancel_request(db, req.id, uuid4(), is_admin=False)
        assert exc.value.status_code == 403

        with patch.object(substitution_service, "_get_request_by_id", return_value=req):
            with patch("app.services.academic.substitution_service.audit_service.log") as mock_audit:
                substitution_service.cancel_request(db, req.id, requester_id)
        assert req.status == SubstitutionStatus.CANCELLED
        assert mock_audit.called

        with pytest.raises(APIException) as exc2:
            substitution_service.cancel_request(db, req.id, requester_id)
        assert exc2.value.status_code == 400

        # Admin can cancel an active request
        req2 = SimpleNamespace(
            id=uuid4(),
            requesting_teacher_id=requester_id,
            status=SubstitutionStatus.ACCEPTED,
            updated_by=None,
        )
        db.query.return_value = _make_query_mock(first_val=req2)
        with patch.object(substitution_service, "_get_request_by_id", return_value=req2):
            with patch("app.services.academic.substitution_service.audit_service.log"):
                substitution_service.cancel_request(db, req2.id, uuid4(), is_admin=True)
        assert req2.status == SubstitutionStatus.CANCELLED


# ---------------------------------------------------------------------------
# 2. Attendance Session Lifecycle & Local QR SVG
# ---------------------------------------------------------------------------

class TestAttendanceLifecycleAndQR:
    def test_local_qr_svg_generation(self):
        uri = _render_qr_svg_data_uri("sample-token-123")
        assert uri.startswith("data:image/svg+xml;base64,")
        assert len(uri) > 500

    def test_start_session_transitions_and_guards(self):
        teacher_id = uuid4()
        session = SimpleNamespace(
            id=uuid4(),
            teacher_id=teacher_id,
            substitute_teacher_id=None,
            status=SessionStatus.SCHEDULED,
            actual_start_time=None,
            actual_end_time=None,
            attendance_taken=False,
        )
        db = MagicMock()
        db.query.return_value = _make_query_mock(first_val=session)

        # Non-owner blocked
        with pytest.raises(APIException) as exc:
            attendance_service.start_session(db, session.id, uuid4(), actor_role=UserRole.TEACHER)
        assert exc.value.status_code == 403

        # Valid transition
        with patch("app.services.academic.attendance_service.audit_service.log") as mock_audit:
            res = attendance_service.start_session(db, session.id, teacher_id, actor_role=UserRole.TEACHER)
        assert res.status == "in_progress"
        assert session.actual_start_time is not None
        assert mock_audit.called

        # Idempotent on IN_PROGRESS
        res2 = attendance_service.start_session(db, session.id, teacher_id, actor_role=UserRole.TEACHER)
        assert res2.status == "in_progress"

        # Invalid from COMPLETED
        session.status = SessionStatus.COMPLETED
        with pytest.raises(APIException) as exc2:
            attendance_service.start_session(db, session.id, teacher_id, actor_role=UserRole.TEACHER)
        assert exc2.value.status_code == 400

    def test_complete_session_transitions_and_guards(self):
        teacher_id = uuid4()
        now_local = _now_utc().astimezone(APP_TZ)
        start_time = (now_local - timedelta(minutes=30)).time().replace(microsecond=0)
        if start_time >= now_local.time():
            pytest.skip("Near midnight wraparound")
        cfg = {
            "min_rate_percent": 80.0,
            "grace_period_min": 5,
            "early_checkin_min": 15,
            "alert_absence_count": 3,
        }
        session = SimpleNamespace(
            id=uuid4(),
            class_id=uuid4(),
            teacher_id=teacher_id,
            substitute_teacher_id=None,
            session_date=now_local.date(),
            start_time=start_time,
            status=SessionStatus.IN_PROGRESS,
            actual_start_time=None,
            actual_end_time=None,
            attendance_taken=True,
        )
        db = MagicMock()
        db.query.return_value = _make_query_mock(first_val=session)
        with patch.object(attendance_service, "_get_config", return_value=cfg):
            with patch("app.services.academic.attendance_service.audit_service.log") as mock_audit:
                with patch.object(attendance_service, "update_enrollment_attendance_rate", return_value=1):
                    res = attendance_service.complete_session(db, session.id, teacher_id, actor_role=UserRole.TEACHER)
        assert res.status == "completed"
        assert session.actual_end_time is not None
        assert session.actual_start_time is not None
        assert mock_audit.called

        # Idempotent
        res2 = attendance_service.complete_session(db, session.id, teacher_id, actor_role=UserRole.TEACHER)
        assert res2.status == "completed"

        # Blocked on CANCELLED
        session.status = SessionStatus.CANCELLED
        with pytest.raises(APIException) as exc:
            attendance_service.complete_session(db, session.id, teacher_id, actor_role=UserRole.TEACHER)
        assert exc.value.status_code == 400

    def test_generate_qr_auto_starts_admin_allowed_and_ended_blocked(self):
        teacher_id = uuid4()
        now_local = _now_utc().astimezone(APP_TZ)
        future_end = (now_local + timedelta(hours=1)).time().replace(microsecond=0)
        if future_end <= now_local.time():
            pytest.skip("Near midnight wraparound")

        session = SimpleNamespace(
            id=uuid4(),
            teacher_id=teacher_id,
            substitute_teacher_id=None,
            session_date=now_local.date(),
            start_time=now_local.time().replace(microsecond=0),
            end_time=future_end,
            status=SessionStatus.SCHEDULED,
            actual_start_time=None,
            qr_token=None,
            qr_expires_at=None,
        )
        db = MagicMock()
        db.query.return_value = _make_query_mock(first_val=session)

        # Non-owner non-admin blocked
        with pytest.raises(APIException) as exc:
            attendance_service.generate_qr_token(db, session.id, uuid4(), is_admin=False)
        assert exc.value.status_code == 403

        # Admin allowed + auto-starts session
        with patch("app.services.academic.attendance_service.audit_service.log") as mock_audit:
            res = attendance_service.generate_qr_token(db, session.id, uuid4(), is_admin=True)
        assert session.status == SessionStatus.IN_PROGRESS
        assert session.actual_start_time.tzinfo is not None
        assert len(res.qr_token) <= 64
        assert res.qr_svg_data_uri.startswith("data:image/svg+xml;base64,")
        assert res.session_status == "in_progress"
        assert mock_audit.called

        # Past end_time blocked
        yesterday = now_local.date() - timedelta(days=1)
        expired_session = SimpleNamespace(
            id=uuid4(),
            teacher_id=teacher_id,
            substitute_teacher_id=None,
            session_date=yesterday,
            start_time=time(8, 0),
            end_time=time(9, 30),
            status=SessionStatus.SCHEDULED,
        )
        db.query.return_value = _make_query_mock(first_val=expired_session)
        with pytest.raises(APIException) as exc2:
            attendance_service.generate_qr_token(db, expired_session.id, teacher_id)
        assert exc2.value.status_code == 400
        assert exc2.value.code == "SESSION_ENDED"

    def test_bulk_mark_attendance_auto_late_minutes_and_complete(self):
        marker_id = uuid4()
        student_id = uuid4()
        now_local = _now_utc().astimezone(APP_TZ)
        start_time = (now_local - timedelta(minutes=20)).time().replace(microsecond=0)
        if start_time >= now_local.time():
            pytest.skip("Near midnight wraparound")

        session = SimpleNamespace(
            id=uuid4(),
            class_id=uuid4(),
            teacher_id=marker_id,
            session_date=now_local.date(),
            start_time=start_time,
            end_time=now_local.time().replace(microsecond=0),
            status=SessionStatus.SCHEDULED,
            attendance_taken=False,
            actual_start_time=None,
            actual_end_time=None,
        )
        added = []
        db = MagicMock()
        db.add.side_effect = lambda obj: added.append(obj)
        db.query.side_effect = [
            _make_query_mock(first_val=session),
            _make_query_mock(first_val=None),
            _make_query_mock(first_val=None),
        ]
        payload = BatchAttendanceRequest(
            items=[AttendanceUpdateItem(student_id=student_id, status=AttendanceStatus.LATE, late_minutes=0)],
            mark_completed=True,
        )
        cfg = {
            "min_rate_percent": 80.0,
            "grace_period_min": 5,
            "early_checkin_min": 15,
            "alert_absence_count": 3,
        }
        with patch.object(attendance_service, "_get_config", return_value=cfg):
            with patch("app.services.academic.attendance_service.audit_service.log"):
                with patch.object(attendance_service, "update_enrollment_attendance_rate", return_value=1):
                    attendance_service.bulk_mark_attendance(db, session.id, payload, marker_id)

        assert session.attendance_taken is True
        assert session.status == SessionStatus.COMPLETED
        assert session.actual_end_time is not None
        assert len(added) == 1
        assert added[0].late_minutes >= 19

        # Blocked on COMPLETED
        db.query.side_effect = [_make_query_mock(first_val=session)]
        with pytest.raises(APIException) as exc:
            attendance_service.bulk_mark_attendance(db, session.id, payload, marker_id)
        assert exc.value.status_code == 400

    def test_teacher_open_window_blocks_future_session_and_allows_admin(self):
        teacher_id = uuid4()
        admin_id = uuid4()
        student_id = uuid4()
        now_local = _now_utc().astimezone(APP_TZ)
        future_start_dt = now_local + timedelta(hours=3)
        future_end_dt = future_start_dt + timedelta(hours=1)
        cfg = {
            "min_rate_percent": 80.0,
            "grace_period_min": 5,
            "early_checkin_min": 15,
            "alert_absence_count": 3,
        }

        def _make_future_session():
            return SimpleNamespace(
                id=uuid4(),
                class_id=uuid4(),
                teacher_id=teacher_id,
                substitute_teacher_id=None,
                session_date=future_start_dt.date(),
                start_time=future_start_dt.time().replace(microsecond=0),
                end_time=future_end_dt.time().replace(microsecond=0),
                status=SessionStatus.SCHEDULED,
                actual_start_time=None,
                actual_end_time=None,
                attendance_taken=False,
                qr_token=None,
                qr_expires_at=None,
            )

        payload = BatchAttendanceRequest(
            items=[AttendanceUpdateItem(student_id=student_id, status=AttendanceStatus.PRESENT, late_minutes=0)],
            mark_completed=False,
        )

        with patch.object(attendance_service, "_get_config", return_value=cfg):
            # Teacher blocked on all 4 endpoints
            s1 = _make_future_session()
            db = MagicMock()
            db.query.return_value = _make_query_mock(first_val=s1)
            with pytest.raises(APIException) as e_start:
                attendance_service.start_session(db, s1.id, teacher_id, actor_role=UserRole.TEACHER)
            assert e_start.value.status_code == 400
            assert e_start.value.code == "SESSION_NOT_OPEN_YET"

            s2 = _make_future_session()
            db.query.return_value = _make_query_mock(first_val=s2)
            with pytest.raises(APIException) as e_qr:
                attendance_service.generate_qr_token(db, s2.id, teacher_id, is_admin=False)
            assert e_qr.value.status_code == 400
            assert e_qr.value.code == "SESSION_NOT_OPEN_YET"

            s3 = _make_future_session()
            db.query.return_value = _make_query_mock(first_val=s3)
            with pytest.raises(APIException) as e_mark:
                attendance_service.bulk_mark_attendance(db, s3.id, payload, teacher_id, is_admin=False)
            assert e_mark.value.status_code == 400
            assert e_mark.value.code == "SESSION_NOT_OPEN_YET"

            s4 = _make_future_session()
            db.query.return_value = _make_query_mock(first_val=s4)
            with pytest.raises(APIException) as e_comp:
                attendance_service.complete_session(db, s4.id, teacher_id, actor_role=UserRole.TEACHER)
            assert e_comp.value.status_code == 400
            assert e_comp.value.code == "SESSION_NOT_STARTED_YET"

            # Admin allowed on all 4 endpoints
            with patch("app.services.academic.attendance_service.audit_service.log"):
                with patch.object(attendance_service, "update_enrollment_attendance_rate", return_value=1):
                    s_adm1 = _make_future_session()
                    db.query.return_value = _make_query_mock(first_val=s_adm1)
                    r1 = attendance_service.start_session(db, s_adm1.id, admin_id, actor_role=UserRole.CENTER_ADMIN)
                    assert r1.status == "in_progress"

                    s_adm2 = _make_future_session()
                    db.query.return_value = _make_query_mock(first_val=s_adm2)
                    r2 = attendance_service.generate_qr_token(db, s_adm2.id, admin_id, is_admin=True)
                    assert r2.session_status == "in_progress"

                    s_adm3 = _make_future_session()
                    db.query.side_effect = [
                        _make_query_mock(first_val=s_adm3),
                        _make_query_mock(first_val=None),
                        _make_query_mock(first_val=None),
                    ]
                    attendance_service.bulk_mark_attendance(db, s_adm3.id, payload, admin_id, is_admin=True)
                    assert s_adm3.attendance_taken is True

                    s_adm4 = _make_future_session()
                    db.query.side_effect = None
                    db.query.return_value = _make_query_mock(first_val=s_adm4)
                    r4 = attendance_service.complete_session(db, s_adm4.id, admin_id, actor_role=UserRole.CENTER_ADMIN)
                    assert r4.status == "completed"

    def test_self_check_in_all_branches(self):
        cfg = {
            "min_rate_percent": 80.0,
            "grace_period_min": 5,
            "early_checkin_min": 15,
            "alert_absence_count": 3,
        }
        now_local = _now_utc().astimezone(APP_TZ)
        student_id = uuid4()

        with patch.object(attendance_service, "_get_config", return_value=cfg):
            # 1. Invalid QR
            db = MagicMock()
            db.query.return_value = _make_query_mock(first_val=None)
            with pytest.raises(APIException) as e1:
                attendance_service.process_student_self_check_in(db, student_id, qr_token="bad")
            assert e1.value.code == "INVALID_QR"

            # 2. Expired QR
            expired_s = SimpleNamespace(
                id=uuid4(),
                class_id=uuid4(),
                qr_token="exp",
                qr_expires_at=_now_utc() - timedelta(minutes=5),
            )
            db.query.return_value = _make_query_mock(first_val=expired_s)
            with pytest.raises(APIException) as e2:
                attendance_service.process_student_self_check_in(db, student_id, qr_token="exp")
            assert e2.value.code == "QR_EXPIRED"

            # 3. Not enrolled
            valid_s = SimpleNamespace(
                id=uuid4(),
                class_id=uuid4(),
                qr_token="ok",
                qr_expires_at=_now_utc() + timedelta(hours=1),
                session_date=now_local.date(),
                start_time=now_local.time().replace(microsecond=0),
                end_time=(now_local + timedelta(hours=1)).time().replace(microsecond=0),
                attendance_taken=False,
            )
            db.query.side_effect = [
                _make_query_mock(first_val=valid_s),
                _make_query_mock(first_val=None),  # no enrollment
            ]
            with pytest.raises(APIException) as e3:
                attendance_service.process_student_self_check_in(db, student_id, qr_token="ok")
            assert e3.value.code == "NOT_ENROLLED"

            # 4. Duplicate check-in
            existing = SimpleNamespace(
                status=AttendanceStatus.PRESENT,
                check_in_time=_now_utc(),
                late_minutes=0,
            )
            db.query.side_effect = [
                _make_query_mock(first_val=valid_s),
                _make_query_mock(first_val=SimpleNamespace(id=uuid4())),
                _make_query_mock(first_val=existing),
            ]
            dup = attendance_service.process_student_self_check_in(db, student_id, qr_token="ok")
            assert dup["success"] is False

            # 5. Late check-in sets LATE & marks attendance_taken
            if now_local.hour < 1 or now_local.hour >= 22:
                pytest.skip("Near midnight boundary")
            late_s = SimpleNamespace(
                id=uuid4(),
                class_id=uuid4(),
                qr_token="late",
                qr_expires_at=_now_utc() + timedelta(hours=1),
                session_date=now_local.date(),
                start_time=(now_local - timedelta(minutes=15)).time().replace(microsecond=0),
                end_time=(now_local + timedelta(hours=1)).time().replace(microsecond=0),
                attendance_taken=False,
            )
            db.query.side_effect = [
                _make_query_mock(first_val=late_s),
                _make_query_mock(first_val=SimpleNamespace(id=uuid4())),
                _make_query_mock(first_val=None),
            ]
            db.refresh.side_effect = lambda _obj: None
            with patch("app.services.academic.attendance_service.audit_service.log") as mock_audit:
                with patch.object(attendance_service, "update_enrollment_attendance_rate", return_value=1):
                    res = attendance_service.process_student_self_check_in(db, student_id, qr_token="late")
            assert res["success"] is True
            assert res["status"] == AttendanceStatus.LATE
            assert res["late_minutes"] >= 14
            assert late_s.attendance_taken is True
            assert mock_audit.called

    def test_auto_close_expired_skips_future_and_closes_past(self):
        today = _now_utc().astimezone(APP_TZ).date()
        yesterday = today - timedelta(days=1)
        tomorrow = today + timedelta(days=1)
        s_expired = SimpleNamespace(
            id=uuid4(),
            session_date=yesterday,
            start_time=time(8, 0),
            end_time=time(9, 30),
            status=SessionStatus.IN_PROGRESS,
            attendance_taken=True,
            actual_start_time=None,
            actual_end_time=None,
        )
        s_future = SimpleNamespace(
            id=uuid4(),
            session_date=tomorrow,
            start_time=time(8, 0),
            end_time=time(9, 30),
            status=SessionStatus.SCHEDULED,
            attendance_taken=False,
            actual_start_time=None,
            actual_end_time=None,
        )
        db = MagicMock()
        db.query.return_value = _make_query_mock(all_val=[s_expired, s_future])

        closed = attendance_service.auto_close_expired_sessions(db, grace_minutes=30)
        assert closed == 1
        assert s_expired.status == SessionStatus.COMPLETED
        assert s_expired.actual_end_time == _session_dt(yesterday, time(9, 30)).astimezone(timezone.utc)
        assert s_future.status == SessionStatus.SCHEDULED


# ---------------------------------------------------------------------------
# 3. Schedule Weekly Linkage Tests
# ---------------------------------------------------------------------------

class TestScheduleWeeklyLinkage:
    def test_get_weekly_schedule_populates_status_and_substitute_flags(self):
        gv_main = uuid4()
        gv_sub = uuid4()
        class_id = uuid4()
        room_id = uuid4()

        s_subbed_out = SimpleNamespace(
            id=uuid4(),
            class_id=class_id,
            teacher_id=gv_main,
            substitute_teacher_id=gv_sub,
            room_id=room_id,
            session_date=date(2026, 12, 22),
            start_time=time(8, 0),
            end_time=time(9, 30),
            topic="Reading",
            status=SessionStatus.COMPLETED,
            attendance_taken=True,
            qr_token="tok",
            qr_expires_at=_now_utc(),
            actual_start_time=_now_utc(),
            actual_end_time=_now_utc(),
        )
        class_repo = MagicMock()
        class_repo.get.return_value = SimpleNamespace(id=class_id, name="IEL-A")
        user_repo = MagicMock()
        user_repo.get.side_effect = lambda _db, uid: SimpleNamespace(first_name="Sub", last_name="Teacher") if uid == gv_sub else SimpleNamespace(first_name="Main", last_name="Teacher")
        room_repo = MagicMock()
        room_repo.get.return_value = SimpleNamespace(id=room_id, name="Room 101")
        svc = ScheduleService(class_repo, MagicMock(), room_repo, user_repo)

        db = MagicMock()
        db.query.return_value = _make_query_mock(all_val=[s_subbed_out])

        # From main teacher perspective
        res_main = svc.get_weekly_schedule(db, date(2026, 12, 21), date(2026, 12, 27), user_id=gv_main)
        item_main = res_main.schedule[0]
        assert item_main.class_id == class_id
        assert item_main.status == "completed"
        assert item_main.attendance_taken is True
        assert item_main.is_substitute is False
        assert item_main.substituted_by_name == "Sub Teacher"

        # From substitute teacher perspective
        res_sub = svc.get_weekly_schedule(db, date(2026, 12, 21), date(2026, 12, 27), user_id=gv_sub)
        item_sub = res_sub.schedule[0]
        assert item_sub.is_substitute is True
        assert item_sub.substituted_by_name is None


# ---------------------------------------------------------------------------
# 4. Payroll Hardening Tests
# ---------------------------------------------------------------------------

class TestPayrollHardening:
    def test_get_salary_rbac_and_404(self):
        salary = _make_salary()
        db = MagicMock()
        db.query.return_value = _make_query_mock(first_val=None)
        with pytest.raises(HTTPException) as e404:
            salary_service.get_salary(db, uuid4(), SimpleNamespace(id=uuid4(), role=UserRole.TEACHER))
        assert e404.value.status_code == 404

        db.query.return_value = _make_query_mock(first_val=salary)
        with pytest.raises(HTTPException) as e403:
            salary_service.get_salary(db, salary.id, SimpleNamespace(id=uuid4(), role=UserRole.TEACHER))
        assert e403.value.status_code == 403

        for user in [
            SimpleNamespace(id=salary.teacher_id, role=UserRole.TEACHER),
            SimpleNamespace(id=uuid4(), role=UserRole.CENTER_ADMIN),
            SimpleNamespace(id=uuid4(), role=UserRole.SYSTEM_ADMIN),
        ]:
            db.query.side_effect = [
                _make_query_mock(first_val=salary),
                _make_query_mock(all_val=[SimpleNamespace(id=salary.teacher_id, first_name="An", last_name="Nguyen")]),
                _make_query_mock(all_val=[]),
            ]
            res = salary_service.get_salary(db, salary.id, user)
            assert res.id == salary.id
            assert res.teacher_name == "Nguyen An"

    def test_approve_lock_utc_audit_and_non_draft_blocked(self):
        admin_id = uuid4()
        salary = _make_salary(status=SalaryStatus.DRAFT)
        q_salary = _make_query_mock(first_val=salary)
        db = MagicMock()
        db.query.side_effect = [q_salary, _make_query_mock(all_val=[]), _make_query_mock(all_val=[])]
        with patch("app.services.kpi.payroll_service.audit_service.log") as mock_audit:
            res = salary_service.approve(db, salary.id, admin_id)
        assert q_salary.with_for_update.called
        assert salary.approved_at.tzinfo == timezone.utc
        assert res.status == SalaryStatus.APPROVED
        assert mock_audit.call_args.kwargs["action"] == AuditAction.APPROVE

        db.query.side_effect = [_make_query_mock(first_val=salary)]
        with pytest.raises(HTTPException) as exc:
            salary_service.approve(db, salary.id, admin_id)
        assert exc.value.status_code == 400

    def test_pay_credits_wallet_locks_and_audits(self):
        admin_id = uuid4()
        salary = _make_salary(status=SalaryStatus.APPROVED, net_salary=Decimal("5000000"))
        teacher = SimpleNamespace(id=salary.teacher_id, wallet_balance=Decimal("1000000"))
        q_sal = _make_query_mock(first_val=salary)
        q_tch = _make_query_mock(first_val=teacher)
        added = []
        db = MagicMock()
        db.add.side_effect = lambda obj: added.append(obj)
        db.query.side_effect = [q_sal, q_tch, _make_query_mock(all_val=[]), _make_query_mock(all_val=[])]
        with patch("app.services.kpi.payroll_service.audit_service.log") as mock_audit:
            res = salary_service.pay(db, salary.id, admin_id)
        assert q_sal.with_for_update.called
        assert q_tch.with_for_update.called
        assert teacher.wallet_balance == Decimal("6000000")
        assert res.status == SalaryStatus.PAID
        assert len(added) == 1
        assert mock_audit.call_args.kwargs["action"] == AuditAction.PAY

        # Cannot pay twice
        db.query.side_effect = [_make_query_mock(first_val=salary)]
        with pytest.raises(HTTPException) as exc:
            salary_service.pay(db, salary.id, admin_id)
        assert exc.value.status_code == 400

    def test_add_adjustment_allowance_deduction_and_non_draft_blocked(self):
        admin_id = uuid4()
        salary = _make_salary(
            status=SalaryStatus.DRAFT,
            total_adjustments=Decimal("0"),
            net_salary=Decimal("10000000"),
        )
        db = MagicMock()
        db.query.return_value = _make_query_mock(first_val=salary)
        with patch("app.services.kpi.payroll_service.audit_service.log") as mock_audit:
            salary_service.add_adjustment(
                db,
                salary.id,
                SalaryAdjustmentCreate(adjustment_type=AdjustmentType.ALLOWANCE, amount=500000, reason="Thưởng"),
                admin_id,
            )
            salary_service.add_adjustment(
                db,
                salary.id,
                SalaryAdjustmentCreate(adjustment_type=AdjustmentType.DEDUCTION, amount=200000, reason="Phạt"),
                admin_id,
            )
        assert salary.total_adjustments == Decimal("300000")
        assert salary.net_salary == Decimal("10300000")
        assert mock_audit.call_count == 2

        salary.status = SalaryStatus.APPROVED
        with pytest.raises(HTTPException) as exc:
            salary_service.add_adjustment(
                db,
                salary.id,
                SalaryAdjustmentCreate(adjustment_type=AdjustmentType.ALLOWANCE, amount=100000, reason="Muộn"),
                admin_id,
            )
        assert exc.value.status_code == 400

    def test_update_config_create_and_update_with_audit(self):
        teacher_id = uuid4()
        admin_id = uuid4()
        payload = TeacherPayrollConfigUpdate(
            contract_type=ContractType.PART_TIME,
            base_salary=0,
            lesson_rate=250000,
            max_kpi_bonus=1000000,
            fixed_allowance=200000,
        )
        db = MagicMock()
        db.query.return_value = _make_query_mock(first_val=None)
        with patch("app.services.kpi.payroll_service.audit_service.log") as mock_audit:
            cfg = teacher_payroll_config_service.update_config(db, teacher_id, payload, actor_id=admin_id)
        assert cfg.updated_at.tzinfo == timezone.utc
        assert mock_audit.call_args.kwargs["action"] == AuditAction.CREATE

        with patch("app.services.kpi.payroll_service.audit_service.log") as mock_audit2:
            db.query.return_value = _make_query_mock(first_val=cfg)
            teacher_payroll_config_service.update_config(db, teacher_id, payload, actor_id=admin_id)
        assert mock_audit2.call_args.kwargs["action"] == AuditAction.UPDATE

    def test_process_payroll_rerun_draft_preserves_manual_and_no_db_case_crash(self):
        run_id = uuid4()
        staff_id = uuid4()
        kpi_period = SimpleNamespace(
            id=uuid4(), name="Kỳ 4", start_date=date(2026, 11, 1), end_date=date(2027, 2, 28)
        )
        run = SimpleNamespace(
            id=run_id, period="2026-12", status=JobStatus.PENDING, total_processed=0, error_log=None, finished_at=None
        )
        kpi_rec = SimpleNamespace(
            staff_id=staff_id,
            period_id=kpi_period.id,
            teaching_hours=Decimal("10"),
            bonus_amount=Decimal("1500000"),
            approval_status=ApprovalStatus.APPROVED,
        )
        config = SimpleNamespace(
            teacher_id=staff_id,
            contract_type=ContractType.PART_TIME,
            base_salary=Decimal("0"),
            lesson_rate=Decimal("300000"),
            fixed_allowance=Decimal("500000"),
        )
        draft_salary = _make_salary(teacher_id=staff_id, status=SalaryStatus.DRAFT)

        added = []
        db = MagicMock()
        db.add.side_effect = lambda obj: added.append(obj)
        db.query.side_effect = [
            _make_query_mock(first_val=run),
            _make_query_mock(first_val=kpi_period),
            _make_query_mock(all_val=[kpi_rec]),
            _make_query_mock(first_val=config),
            _make_query_mock(first_val=draft_salary),
            _make_query_mock(
                all_val=[
                    SimpleNamespace(start_time=time(8, 0), end_time=time(10, 0))
                    for _ in range(5)
                ]
            ),                                       # 5 regular sessions * 2h = 10h -> 3M
            _make_query_mock(count_val=2),          # 2 sub sessions -> 600k
            _make_query_mock(first_val=None),       # not already paid
            _make_query_mock(all_val=[]),           # delete old sub-pay
            _make_query_mock(scalar_val=400000),    # other manual adj = 400k
        ]
        with patch("app.core.database.SessionLocal", return_value=db):
            with patch("app.services.system.system_setting_service.system_setting_service.get_setting_float", return_value=1.0):
                with patch("app.services.kpi.payroll_service.audit_service.log"):
                    payroll_run_service._process_payroll(run_id, "2026-12", actor_id=uuid4())

        assert run.status == JobStatus.COMPLETED
        assert run.error_log is None
        assert draft_salary.base_salary_calc == Decimal("3000000")
        assert draft_salary.total_adjustments == Decimal("1000000")  # 400k manual + 600k sub
        assert draft_salary.net_salary == Decimal("6000000")  # 3M + 1.5M + 0.5M + 1M
        assert len(added) == 1
        assert added[0].reason == "Dạy thế: 2 buổi"

    def test_process_payroll_rerun_on_approved_does_not_duplicate_sub_adj(self):
        run_id = uuid4()
        kpi_period = SimpleNamespace(
            id=uuid4(), name="Kỳ 12/2026", start_date=date(2026, 12, 1), end_date=date(2026, 12, 31)
        )
        run = SimpleNamespace(
            id=run_id, period="2026-12", status=JobStatus.PENDING, total_processed=0, error_log=None, finished_at=None
        )
        staff_id = uuid4()
        kpi_rec = SimpleNamespace(
            staff_id=staff_id,
            period_id=kpi_period.id,
            teaching_hours=Decimal("10"),
            bonus_amount=Decimal("1000000"),
            approval_status=ApprovalStatus.APPROVED,
        )
        config = SimpleNamespace(
            teacher_id=staff_id,
            contract_type=ContractType.FULL_TIME,
            base_salary=Decimal("10000000"),
            lesson_rate=Decimal("300000"),
            fixed_allowance=Decimal("500000"),
        )
        existing_approved = _make_salary(teacher_id=staff_id, status=SalaryStatus.APPROVED)
        added = []
        db = MagicMock()
        db.add.side_effect = lambda obj: added.append(obj)
        db.query.side_effect = [
            _make_query_mock(first_val=run),
            _make_query_mock(first_val=kpi_period),
            _make_query_mock(all_val=[kpi_rec]),
            _make_query_mock(first_val=config),
            _make_query_mock(first_val=existing_approved),
            _make_query_mock(first_val=None),
            _make_query_mock(count_val=2),
        ]
        with patch("app.core.database.SessionLocal", return_value=db):
            with patch("app.services.system.system_setting_service.system_setting_service.get_setting_float", return_value=1.0):
                with patch("app.services.kpi.payroll_service.audit_service.log"):
                    payroll_run_service._process_payroll(run_id, "2026-12", actor_id=uuid4())

        assert added == []
        assert run.status == JobStatus.COMPLETED
        assert run.finished_at.tzinfo == timezone.utc

    def test_precheck_run_missing_period_and_counts(self):
        db = MagicMock()
        db.query.return_value = _make_query_mock(first_val=None)
        empty = payroll_run_service.precheck_run(db, "2026-12")
        assert empty["can_run"] is False
        assert len(empty["warnings"]) == 1

        kpi_period = SimpleNamespace(
            id=uuid4(), name="Kỳ 4 2026", start_date=date(2026, 11, 1), end_date=date(2027, 1, 31)
        )
        r1 = SimpleNamespace(id=uuid4(), staff_id=uuid4(), approval_status=ApprovalStatus.APPROVED)
        r2 = SimpleNamespace(id=uuid4(), staff_id=uuid4(), approval_status=ApprovalStatus.DRAFT)
        db.query.side_effect = [
            _make_query_mock(first_val=kpi_period),
            _make_query_mock(all_val=[r1, r2]),
            _make_query_mock(count_val=1),
            _make_query_mock(all_val=[]),
        ]
        res = payroll_run_service.precheck_run(db, "2026-12")
        assert res["can_run"] is True
        assert res["approved_kpi_count"] == 1
        assert res["unapproved_kpi_count"] == 1
        assert res["pending_disputes_count"] == 1
        assert res["missing_payroll_config_count"] == 1


# ---------------------------------------------------------------------------
# 5. Dispute Service Hardening
# ---------------------------------------------------------------------------

class TestDisputeHardening:
    def test_create_dispute_branches(self):
        teacher_id = uuid4()
        # Non-APPROVED -> 403
        draft = SimpleNamespace(id=uuid4(), staff_id=teacher_id, approval_status=ApprovalStatus.DRAFT, approved_at=None)
        db = MagicMock()
        db.query.return_value = _make_query_mock(first_val=draft)
        with pytest.raises(HTTPException) as e1:
            kpi_dispute_service.create_dispute(
                db, teacher_id, KpiDisputeCreate(kpi_record_id=draft.id, reason="Lý do hợp lệ dài hơn 10 ký tự")
            )
        assert e1.value.status_code == 403

        # >48h -> 403
        expired = SimpleNamespace(
            id=uuid4(),
            staff_id=teacher_id,
            approval_status=ApprovalStatus.APPROVED,
            approved_at=datetime.now(timezone.utc) - timedelta(hours=50),
        )
        db.query.return_value = _make_query_mock(first_val=expired)
        with pytest.raises(HTTPException) as e2:
            kpi_dispute_service.create_dispute(
                db, teacher_id, KpiDisputeCreate(kpi_record_id=expired.id, reason="Lý do hợp lệ dài hơn 10 ký tự")
            )
        assert e2.value.status_code == 403

        # Duplicate pending -> 409
        valid = SimpleNamespace(
            id=uuid4(),
            staff_id=teacher_id,
            approval_status=ApprovalStatus.APPROVED,
            approved_at=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=5),
        )
        db.query.side_effect = [_make_query_mock(first_val=valid), _make_query_mock(first_val=SimpleNamespace(id=uuid4()))]
        with pytest.raises(HTTPException) as e3:
            kpi_dispute_service.create_dispute(
                db, teacher_id, KpiDisputeCreate(kpi_record_id=valid.id, reason="Lý do hợp lệ dài hơn 10 ký tự")
            )
        assert e3.value.status_code == 409

        # Naive approved_at within 48h succeeds + logs audit
        db.query.side_effect = [
            _make_query_mock(first_val=valid),
            _make_query_mock(first_val=None),
            _make_query_mock(first_val=SimpleNamespace(full_name="GV Test")),
            _make_query_mock(all_val=[]),
        ]
        with patch("app.services.kpi.dispute_service.audit_service.log") as mock_audit:
            dispute = kpi_dispute_service.create_dispute(
                db, teacher_id, KpiDisputeCreate(kpi_record_id=valid.id, reason="Cần kiểm tra lại giờ dạy thay")
            )
        assert dispute.status == DisputeStatus.PENDING
        assert mock_audit.called

    def test_resolve_dispute_resolved_and_rejected(self):
        admin_id = uuid4()
        dispute = SimpleNamespace(
            id=uuid4(),
            kpi_record_id=uuid4(),
            teacher_id=uuid4(),
            status=DisputeStatus.PENDING,
            resolution_note=None,
            resolved_by=None,
            resolved_at=None,
        )
        record = SimpleNamespace(id=dispute.kpi_record_id, approval_status=ApprovalStatus.APPROVED)
        q_dispute = _make_query_mock(first_val=dispute)
        db = MagicMock()
        db.query.side_effect = [q_dispute, _make_query_mock(first_val=record)]
        with patch("app.services.kpi.dispute_service.audit_service.log") as mock_audit:
            with patch("app.services.system.notification_service.notification_service.send_notification_sync"):
                kpi_dispute_service.resolve_dispute(
                    db,
                    dispute.id,
                    KpiDisputeResolveRequest(status=DisputeStatus.RESOLVED, resolution_note="Xác nhận thiếu 2 buổi"),
                    admin_id,
                )
        assert q_dispute.with_for_update.called
        assert record.approval_status == ApprovalStatus.DRAFT
        assert dispute.resolved_at.tzinfo == timezone.utc
        assert mock_audit.call_args.kwargs["action"] == AuditAction.APPROVE

        # Rejected keeps record APPROVED
        dispute2 = SimpleNamespace(
            id=uuid4(),
            kpi_record_id=uuid4(),
            teacher_id=uuid4(),
            status=DisputeStatus.PENDING,
            resolution_note=None,
            resolved_by=None,
            resolved_at=None,
        )
        record2 = SimpleNamespace(id=dispute2.kpi_record_id, approval_status=ApprovalStatus.APPROVED)
        db.query.side_effect = [_make_query_mock(first_val=dispute2), _make_query_mock(first_val=record2)]
        with patch("app.services.kpi.dispute_service.audit_service.log") as mock_audit2:
            with patch("app.services.system.notification_service.notification_service.send_notification_sync"):
                kpi_dispute_service.resolve_dispute(
                    db,
                    dispute2.id,
                    KpiDisputeResolveRequest(status=DisputeStatus.REJECTED, resolution_note="Không có minh chứng"),
                    admin_id,
                )
        assert record2.approval_status == ApprovalStatus.APPROVED
        assert mock_audit2.call_args.kwargs["action"] == AuditAction.REJECT
