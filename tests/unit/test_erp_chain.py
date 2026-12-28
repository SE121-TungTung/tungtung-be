"""End-to-end ERP Chain test (Cluster C):
Session lifecycle + QR check-in -> Substitution -> Complete session ->
KPI auto-calc -> Dispute resolve (recalc) -> Payroll run x2 (idempotent) ->
Approve & Pay -> PDF Payslip bytes.
"""

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

from app.models.audit_log import AuditAction
from app.models.kpi import (
    AdjustmentType,
    ApprovalStatus,
    BonusType,
    ContractType,
    DataSource,
    DisputeStatus,
    JobStatus,
    MetricUnit,
    SalaryStatus,
)
from app.models.session_attendance import SessionStatus
from app.models.substitution import SubstitutionStatus
from app.models.user import UserRole
from app.schemas.kpi.kpi import KpiDisputeResolveRequest, SalaryAdjustmentResponse, SalaryResponse
from app.services.academic.attendance_service import APP_TZ, _now_utc, attendance_service
from app.services.academic.substitution_service import substitution_service
from app.services.kpi.calculation_service import kpi_calculation_service
from app.services.kpi.dispute_service import kpi_dispute_service
from app.services.kpi.payroll_service import payroll_run_service, salary_service
from app.services.kpi.payslip_pdf_service import payslip_pdf_service


def _q(first_val=None, all_val=None, count_val=0, scalar_val=0):
    q = MagicMock()
    q.filter.return_value = q
    q.join.return_value = q
    q.outerjoin.return_value = q
    q.order_by.return_value = q
    q.with_for_update.return_value = q
    q.first.return_value = first_val
    q.all.return_value = all_val if all_val is not None else []
    q.count.return_value = count_val
    q.scalar.return_value = scalar_val
    q.delete.return_value = 0
    return q


def test_cluster_c_full_erp_chain():
    gv_id = uuid4()
    gv_sub_id = uuid4()
    admin_id = uuid4()
    class_id = uuid4()
    now_local = _now_utc().astimezone(APP_TZ)
    future_end = (now_local + timedelta(hours=1)).time().replace(microsecond=0)
    if future_end <= now_local.time():
        return  # skip near midnight wraparound

    # 1. Start session via QR generation -> local SVG + IN_PROGRESS
    session = SimpleNamespace(
        id=uuid4(),
        class_id=class_id,
        teacher_id=gv_id,
        substitute_teacher_id=None,
        session_date=now_local.date(),
        start_time=now_local.time().replace(microsecond=0),
        end_time=future_end,
        time_slots=[1],
        status=SessionStatus.SCHEDULED,
        actual_start_time=None,
        actual_end_time=None,
        attendance_taken=False,
        qr_token=None,
        qr_expires_at=None,
        session_class=SimpleNamespace(name="IELTS-DEMO"),
    )
    db = MagicMock()
    db.query.return_value = _q(first_val=session)
    cfg = {
        "min_rate_percent": 80.0,
        "grace_period_min": 5,
        "early_checkin_min": 15,
        "alert_absence_count": 3,
    }
    with patch.object(attendance_service, "_get_config", return_value=cfg):
        with patch("app.services.academic.attendance_service.audit_service.log"):
            qr_res = attendance_service.generate_qr_token(db, session.id, gv_id)
        assert session.status == SessionStatus.IN_PROGRESS
        assert qr_res.qr_svg_data_uri.startswith("data:image/svg+xml;base64,")

        # 2. Complete session
        with patch("app.services.academic.attendance_service.audit_service.log"):
            with patch.object(attendance_service, "update_enrollment_attendance_rate", return_value=1):
                attendance_service.complete_session(db, session.id, gv_id, actor_role=UserRole.TEACHER)
        assert session.status == SessionStatus.COMPLETED

    # 3. Substitution Flow B (admin assigns -> substitute confirms -> APPROVED)
    sub_session = SimpleNamespace(
        id=uuid4(),
        class_id=class_id,
        teacher_id=gv_id,
        substitute_teacher_id=None,
        session_date=now_local.date() + timedelta(days=1),
        start_time=time(8, 0),
        end_time=time(9, 30),
        time_slots=[1],
        status=SessionStatus.SCHEDULED,
        session_class=SimpleNamespace(name="IELTS-DEMO"),
    )
    sub_req = SimpleNamespace(
        id=uuid4(),
        class_session_id=sub_session.id,
        requesting_teacher_id=gv_id,
        target_substitute_id=None,
        status=SubstitutionStatus.PENDING,
        resolved_by=None,
        resolved_at=None,
        admin_note=None,
        updated_by=None,
    )
    db.query.side_effect = [_q(first_val=sub_req), _q(first_val=sub_session), _q(all_val=[])]
    with patch.object(substitution_service, "_get_request_by_id", return_value=sub_req):
        with patch("app.services.academic.substitution_service.audit_service.log"):
            with patch("app.services.system.notification_service.notification_service.send_notification_sync"):
                substitution_service.admin_approve(db, sub_req.id, admin_id, target_substitute_id=gv_sub_id)
    assert sub_req.status == SubstitutionStatus.ADMIN_ASSIGNED

    db.query.side_effect = [
        _q(first_val=sub_req),
        _q(first_val=sub_session),
        _q(all_val=[]),
        _q(first_val=SimpleNamespace(first_name="Sub", last_name="GV")),
        _q(all_val=[]),
    ]
    with patch.object(substitution_service, "_get_request_by_id", return_value=sub_req):
        with patch("app.services.academic.substitution_service.audit_service.log"):
            with patch("app.services.system.notification_service.notification_service.send_notification_sync"):
                substitution_service.substitute_accept(db, sub_req.id, gv_sub_id)
    assert sub_req.status == SubstitutionStatus.APPROVED
    assert sub_session.substitute_teacher_id == gv_sub_id

    # 4. KPI Auto-Calculation pulls real attendance_rate + teaching_hours
    period = SimpleNamespace(id=uuid4(), name="Kỳ 12/2026", start_date=date(2026, 12, 1), end_date=date(2026, 12, 31))
    m_att = SimpleNamespace(
        metric_code="C2", is_group_header=False, unit=MetricUnit.PERCENT,
        target_min=Decimal("0.75"), target_max=Decimal("0.95"), weight=Decimal("1.0"),
        auto_source="ATTENDANCE_RATE",
    )
    tpl = SimpleNamespace(id=uuid4(), max_bonus_amount=10_000_000, bonus_type=BonusType.FIXED_PER_PERIOD)
    mr = SimpleNamespace(metric=m_att, actual_value=None, converted_score=None, data_source=DataSource.AUTO_SYNC, evidence=None, override_reason=None, note=None)
    kpi_rec = SimpleNamespace(
        id=uuid4(), staff_id=gv_sub_id, period_id=period.id, template_id=tpl.id,
        approval_status=ApprovalStatus.DRAFT, metric_results=[mr], teaching_hours=Decimal("0"),
        total_score=None, bonus_amount=None,
    )
    db.query.side_effect = [
        _q(first_val=kpi_rec),
        _q(first_val=tpl),
        _q(first_val=period),
        _q(first_val=SimpleNamespace(id=gv_sub_id, role=UserRole.TEACHER)),
    ]
    with patch("app.services.kpi.calculation_service.compute_teaching_hours", return_value={"total_hours": Decimal("1.50"), "regular_hours": Decimal("0.00"), "substitute_hours": Decimal("1.50")}):
        with patch("app.services.kpi.calculation_service.compute_auto_metric", return_value=(Decimal("0.90"), {"detail": "9/10 lượt"})):
            with patch("app.services.kpi.calculation_service.audit_service.log"):
                kpi_calculation_service.calculate_record(db, kpi_rec.id, actor_id=admin_id)
    assert kpi_rec.teaching_hours == Decimal("1.50")
    assert mr.actual_value == Decimal("0.90")
    assert kpi_rec.total_score == Decimal("0.7500")
    assert kpi_rec.bonus_amount == Decimal("7500000.00")

    # 5. Dispute RESOLVED reverts KPI to DRAFT and triggers auto-recalc
    kpi_rec.approval_status = ApprovalStatus.APPROVED
    dispute = SimpleNamespace(id=uuid4(), kpi_record_id=kpi_rec.id, teacher_id=gv_sub_id, status=DisputeStatus.PENDING, resolution_note=None, resolved_by=None, resolved_at=None)
    db.query.side_effect = [_q(first_val=dispute), _q(first_val=kpi_rec)]
    with patch("app.services.kpi.dispute_service.audit_service.log"):
        with patch("app.services.system.notification_service.notification_service.send_notification_sync"):
            with patch("app.services.kpi.calculation_service.kpi_calculation_service.calculate_record") as mock_recalc:
                kpi_dispute_service.resolve_dispute(
                    db, dispute.id, KpiDisputeResolveRequest(status=DisputeStatus.RESOLVED, resolution_note="Cập nhật lại"), admin_id
                )
    assert kpi_rec.approval_status == ApprovalStatus.DRAFT
    assert mock_recalc.called

    # 6. Approve -> Pay -> PDF Payslip bytes
    sal = SimpleNamespace(
        id=uuid4(), teacher_id=gv_sub_id, period="2026-12", contract_type=ContractType.FULL_TIME,
        lesson_count=2, base_salary_calc=Decimal("10000000"), kpi_bonus_calc=Decimal("7500000"),
        fixed_allowance=Decimal("500000"), total_adjustments=Decimal("300000"),
        net_salary=Decimal("18300000"), status=SalaryStatus.DRAFT,
        approved_by=None, approved_at=None, bonus_from_kpi_period_id=None,
    )
    teacher = SimpleNamespace(id=gv_sub_id, full_name="GV Dạy Thay", email="sub@lotus.edu.vn", wallet_balance=Decimal("0"))
    db.query.side_effect = [_q(first_val=sal), _q(all_val=[]), _q(all_val=[])]
    with patch("app.services.kpi.payroll_service.audit_service.log") as mock_log:
        salary_service.approve(db, sal.id, admin_id)
    assert sal.status == SalaryStatus.APPROVED
    assert mock_log.call_args.kwargs["action"] == AuditAction.APPROVE

    db.query.side_effect = [_q(first_val=sal), _q(first_val=teacher), _q(all_val=[]), _q(all_val=[])]
    with patch("app.services.kpi.payroll_service.audit_service.log") as mock_log_pay:
        salary_service.pay(db, sal.id, admin_id)
    assert sal.status == SalaryStatus.PAID
    assert teacher.wallet_balance == Decimal("18300000")
    assert mock_log_pay.call_args.kwargs["action"] == AuditAction.PAY

    # Payroll re-run idempotency: APPROVED salary gets NO duplicate adjustments
    added_rerun = []
    db_rerun = MagicMock()
    db_rerun.add.side_effect = lambda obj: added_rerun.append(obj)
    run = SimpleNamespace(id=uuid4(), period="2026-12", status=JobStatus.PENDING, total_processed=0, error_log=None, finished_at=None)
    cfg = SimpleNamespace(teacher_id=gv_sub_id, contract_type=ContractType.FULL_TIME, base_salary=Decimal("10000000"), lesson_rate=Decimal("300000"), fixed_allowance=Decimal("500000"))
    db_rerun.query.side_effect = [
        _q(first_val=run),
        _q(first_val=period),
        _q(all_val=[SimpleNamespace(staff_id=gv_sub_id, period_id=period.id, teaching_hours=Decimal("1.5"), bonus_amount=Decimal("7500000"), approval_status=ApprovalStatus.APPROVED)]),
        _q(first_val=cfg),
        _q(first_val=sal),
        _q(first_val=None),
        _q(count_val=1),
    ]
    with patch("app.core.database.SessionLocal", return_value=db_rerun):
        with patch("app.services.system.system_setting_service.system_setting_service.get_setting_float", return_value=1.0):
            with patch("app.services.kpi.payroll_service.audit_service.log"):
                payroll_run_service._process_payroll(run.id, "2026-12", actor_id=admin_id)
    assert added_rerun == []

    # 7. Export PDF payslip
    sal_resp = SalaryResponse(
        id=sal.id, teacher_id=gv_sub_id, teacher_name="GV Dạy Thay", period="2026-12",
        contract_type=ContractType.FULL_TIME, lesson_count=2, base_salary_calc=10_000_000,
        kpi_bonus_calc=7_500_000, fixed_allowance=500_000, total_adjustments=300_000,
        net_salary=18_300_000, status=SalaryStatus.PAID, approved_at=datetime.now(timezone.utc),
        adjustments=[SalaryAdjustmentResponse(id=uuid4(), salary_id=sal.id, adjustment_type=AdjustmentType.ALLOWANCE, amount=300_000, reason="Dạy thế: 1 buổi", created_at=datetime.now(timezone.utc))],
    )
    db_pdf = MagicMock()
    db_pdf.query.return_value = _q(first_val=teacher)
    with patch("app.services.kpi.payslip_pdf_service.salary_service.get_salary", return_value=sal_resp):
        pdf_bytes, filename = payslip_pdf_service.generate_payslip_pdf(db_pdf, sal.id, SimpleNamespace(id=gv_sub_id, role=UserRole.TEACHER))
    assert pdf_bytes.startswith(b"%PDF-")
    assert filename.endswith(".pdf")
