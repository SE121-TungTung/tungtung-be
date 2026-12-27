"""P1 tests: KPI auto-metrics, calculation override/force_sync, anonymous benchmark,
live preview, template validation, period contract mapping, PDF payslip & CSV export.
"""

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.models.academic import EnrollmentStatus
from app.models.kpi import (
    AdjustmentType,
    ApprovalStatus,
    BonusType,
    ContractType,
    DataSource,
    MetricUnit,
    SalaryStatus,
)
from app.models.session_attendance import AttendanceStatus, SessionStatus
from app.models.test import AttemptStatus
from app.models.user import UserRole
from app.schemas.kpi.kpi import (
    KPITemplateMetricCreate,
    SalaryAdjustmentResponse,
    SalaryResponse,
)
from app.services.kpi.auto_metrics import (
    VALID_AUTO_SOURCES,
    compute_auto_metric,
    compute_teaching_hours,
    list_auto_metric_catalog,
)
from app.services.kpi.calculation_service import kpi_calculation_service
from app.services.kpi.dashboard_service import kpi_dashboard_service
from app.services.kpi.payslip_pdf_service import _number_to_vi_words, payslip_pdf_service
from app.services.kpi.period_service import kpi_period_service


def _q(first_val=None, all_val=None, count_val=0, scalar_val=0):
    q = MagicMock()
    q.filter.return_value = q
    q.join.return_value = q
    q.outerjoin.return_value = q
    q.group_by.return_value = q
    q.order_by.return_value = q
    q.distinct.return_value = q
    q.first.return_value = first_val
    q.all.return_value = all_val if all_val is not None else []
    q.count.return_value = count_val
    q.scalar.return_value = scalar_val
    return q


# ---------------------------------------------------------------------------
# 1. Auto-metric catalog & schema validation
# ---------------------------------------------------------------------------

class TestAutoMetricCatalogAndValidation:
    def test_catalog_exposes_all_8_auto_sources(self):
        catalog = list_auto_metric_catalog()
        keys = {item["key"] for item in catalog}
        assert keys == VALID_AUTO_SOURCES
        assert len(keys) == 9
        assert "STUDENT_SATISFACTION" in keys

    def test_schema_rejects_invalid_auto_source(self):
        with pytest.raises(ValidationError):
            KPITemplateMetricCreate(
                metric_code="X1",
                metric_name="Bad",
                is_group_header=False,
                auto_source="UNKNOWN_SOURCE",
            )

        ok = KPITemplateMetricCreate(
            metric_code="C2",
            metric_name="Attendance",
            is_group_header=False,
            auto_source="ATTENDANCE_RATE",
        )
        assert ok.auto_source == "ATTENDANCE_RATE"


# ---------------------------------------------------------------------------
# 2. Teaching hours & all 8 auto-metric aggregators
# ---------------------------------------------------------------------------

class TestAutoMetricsAggregators:
    def test_compute_teaching_hours_teacher_includes_substitute_and_ta_uses_hours(self):
        teacher_id = uuid4()
        s_reg = SimpleNamespace(
            teacher_id=teacher_id,
            substitute_teacher_id=None,
            status=SessionStatus.COMPLETED,
            start_time=time(8, 0),
            end_time=time(9, 30),  # 1.5h
        )
        s_sub = SimpleNamespace(
            teacher_id=uuid4(),
            substitute_teacher_id=teacher_id,
            status=SessionStatus.COMPLETED,
            start_time=time(13, 0),
            end_time=time(15, 0),  # 2.0h
        )
        s_subbed_away = SimpleNamespace(
            teacher_id=teacher_id,
            substitute_teacher_id=uuid4(),
            status=SessionStatus.COMPLETED,
            start_time=time(18, 0),
            end_time=time(19, 30),  # excluded
        )
        db = MagicMock()
        db.query.return_value = _q(all_val=[s_reg, s_sub, s_subbed_away])
        info = compute_teaching_hours(db, teacher_id, date(2026, 12, 1), date(2026, 12, 31), UserRole.TEACHER)
        assert info["regular_hours"] == Decimal("1.50")
        assert info["substitute_hours"] == Decimal("2.00")
        assert info["total_hours"] == Decimal("3.50")
        assert info["substitute_sessions"] == 1

        # TA gets duration in hours (NOT session count!)
        ta_id = uuid4()
        db_ta = MagicMock()
        db_ta.query.side_effect = [
            _q(all_val=[SimpleNamespace(status=SessionStatus.COMPLETED, start_time=time(8, 0), end_time=time(10, 0))]),
            _q(all_val=[(uuid4(),)]),
        ]
        ta_info = compute_teaching_hours(db_ta, ta_id, date(2026, 12, 1), date(2026, 12, 31), UserRole.TA)
        assert ta_info["total_hours"] == Decimal("2.00")

    def test_teaching_completion_caps_at_100_percent(self):
        tid = uuid4()
        s1 = SimpleNamespace(teacher_id=tid, substitute_teacher_id=None, status=SessionStatus.COMPLETED)
        s2 = SimpleNamespace(teacher_id=uuid4(), substitute_teacher_id=tid, status=SessionStatus.COMPLETED)
        db = MagicMock()
        db.query.return_value = _q(all_val=[s1, s2])
        val, ev = compute_auto_metric(db, "TEACHING_COMPLETION", tid, date(2026, 12, 1), date(2026, 12, 31), UserRole.TEACHER)
        assert val == Decimal("1.0000")
        assert "dạy thay" in ev["detail"]

    def test_attendance_rate_excludes_excused(self):
        tid = uuid4()
        db = MagicMock()
        db.query.side_effect = [
            _q(all_val=[SimpleNamespace(id=uuid4())]),
            _q(all_val=[
                (AttendanceStatus.PRESENT, 8),
                (AttendanceStatus.LATE, 1),
                (AttendanceStatus.ABSENT, 1),
                (AttendanceStatus.EXCUSED, 5),
            ]),
        ]
        val, ev = compute_auto_metric(db, "ATTENDANCE_RATE", tid, date(2026, 12, 1), date(2026, 12, 31), UserRole.TEACHER)
        assert val == Decimal("0.9000")
        assert ev["numerator"] == 9
        assert ev["denominator"] == 10

    def test_grading_sla_counts_on_time_and_overdue_pending(self):
        tid = uuid4()
        now = datetime.now(timezone.utc)
        att_on_time = SimpleNamespace(
            status=AttemptStatus.GRADED,
            graded_by=tid,
            submitted_at=now - timedelta(hours=30),
            graded_at=now - timedelta(hours=10),  # 20h <= 48h
        )
        att_overdue_pending = SimpleNamespace(
            status=AttemptStatus.SUBMITTED,
            graded_by=None,
            submitted_at=now - timedelta(hours=60),  # overdue > 48h
            graded_at=None,
        )
        att_auto = SimpleNamespace(
            status=AttemptStatus.GRADED,
            graded_by=None,  # auto-graded -> skipped
            submitted_at=now - timedelta(hours=10),
            graded_at=now - timedelta(hours=10),
        )
        db = MagicMock()
        db.query.side_effect = [
            _q(all_val=[(uuid4(),)]),
            _q(all_val=[att_on_time, att_overdue_pending, att_auto]),
        ]
        with patch("app.services.kpi.auto_metrics.system_setting_service.get_setting_int", return_value=48):
            val, ev = compute_auto_metric(db, "GRADING_SLA", tid, date(2026, 12, 1), date(2026, 12, 31), UserRole.TEACHER)
        assert val == Decimal("0.5000")
        assert ev["overdue_pending"] == 1

    def test_punctuality_uses_actual_start_time_and_grace(self):
        tid = uuid4()
        s_on_time = SimpleNamespace(
            teacher_id=tid,
            substitute_teacher_id=None,
            status=SessionStatus.COMPLETED,
            session_date=date(2026, 12, 20),
            start_time=time(8, 0),
            actual_start_time=datetime(2026, 12, 20, 1, 3, tzinfo=timezone.utc),  # 08:03 +07
            attendance_taken=True,
        )
        s_late = SimpleNamespace(
            teacher_id=tid,
            substitute_teacher_id=None,
            status=SessionStatus.COMPLETED,
            session_date=date(2026, 12, 21),
            start_time=time(8, 0),
            actual_start_time=datetime(2026, 12, 21, 1, 20, tzinfo=timezone.utc),  # 08:20 +07
            attendance_taken=True,
        )
        db = MagicMock()
        db.query.return_value = _q(all_val=[s_on_time, s_late])
        with patch("app.services.kpi.auto_metrics.system_setting_service.get_setting_int", return_value=5):
            val, ev = compute_auto_metric(db, "PUNCTUALITY", tid, date(2026, 12, 1), date(2026, 12, 31), UserRole.TEACHER)
        assert val == Decimal("0.5000")
        assert ev["numerator"] == 1

    def test_lesson_prep_exam_rates_and_retention(self):
        tid = uuid4()
        cid = uuid4()
        # LESSON_PREP_RATE
        db = MagicMock()
        db.query.side_effect = [
            _q(all_val=[
                SimpleNamespace(class_id=cid, materials=[{"file": "a.pdf"}]),
                SimpleNamespace(class_id=uuid4(), materials=[]),
            ]),
            _q(all_val=[]),  # no material posts
        ]
        val_prep, _ = compute_auto_metric(db, "LESSON_PREP_RATE", tid, date(2026, 12, 1), date(2026, 12, 31), UserRole.TEACHER)
        assert val_prep == Decimal("0.5000")

        # EXAM_PASS_RATE & EXAM_HIGH_RATE
        db.query.side_effect = [_q(all_val=[(cid,)]), _q(all_val=[(50,), (70,), (90,)])]
        with patch("app.services.kpi.auto_metrics.system_setting_service.get_setting_float", return_value=60.0):
            val_pass, _ = compute_auto_metric(db, "EXAM_PASS_RATE", tid, date(2026, 12, 1), date(2026, 12, 31), UserRole.TEACHER)
        assert val_pass == Decimal("0.6667")

        db.query.side_effect = [_q(all_val=[(cid,)]), _q(all_val=[(50,), (70,), (90,)])]
        with patch("app.services.kpi.auto_metrics.system_setting_service.get_setting_float", return_value=85.0):
            val_high, _ = compute_auto_metric(db, "EXAM_HIGH_RATE", tid, date(2026, 12, 1), date(2026, 12, 31), UserRole.TEACHER)
        assert val_high == Decimal("0.3333")

        # RETENTION_RATE
        db.query.side_effect = [
            _q(all_val=[(cid,)]),
            _q(all_val=[(EnrollmentStatus.ACTIVE, 9), (EnrollmentStatus.DROPPED, 1)]),
        ]
        val_ret, _ = compute_auto_metric(db, "RETENTION_RATE", tid, date(2026, 12, 1), date(2026, 12, 31), UserRole.TEACHER)
        assert val_ret == Decimal("0.9000")


# ---------------------------------------------------------------------------
# 3. Calculation engine: override protection & force_sync
# ---------------------------------------------------------------------------

class TestCalculationOverrideAndForceSync:
    def test_preserves_manual_override_until_force_sync(self):
        period = SimpleNamespace(id=uuid4(), start_date=date(2026, 12, 1), end_date=date(2026, 12, 31))
        template = SimpleNamespace(id=uuid4(), max_bonus_amount=10_000_000, bonus_type=BonusType.FIXED_PER_PERIOD)
        m_auto = SimpleNamespace(
            metric_code="C2",
            is_group_header=False,
            unit=MetricUnit.PERCENT,
            target_min=Decimal("0.75"),
            target_max=Decimal("0.95"),
            weight=Decimal("1.0"),
            auto_source="ATTENDANCE_RATE",
        )
        res_override = SimpleNamespace(
            metric=m_auto,
            actual_value=Decimal("0.95"),
            converted_score=None,
            data_source=DataSource.MANUAL,
            override_reason="Đặc cách lớp online",
            evidence=None,
            note=None,
        )
        record = SimpleNamespace(
            id=uuid4(),
            staff_id=uuid4(),
            period_id=period.id,
            template_id=template.id,
            approval_status=ApprovalStatus.DRAFT,
            metric_results=[res_override],
            teaching_hours=Decimal("0"),
            total_score=None,
            bonus_amount=None,
        )
        db = MagicMock()
        user = SimpleNamespace(id=record.staff_id, role=UserRole.TEACHER)
        hrs_info = {"total_hours": Decimal("12.00"), "regular_hours": Decimal("12.00"), "substitute_hours": Decimal("0.00")}

        # Without force_sync: override stays 0.95
        db.query.side_effect = [_q(first_val=record), _q(first_val=template), _q(first_val=period), _q(first_val=user)]
        with patch("app.services.kpi.calculation_service.compute_teaching_hours", return_value=hrs_info):
            with patch("app.services.kpi.calculation_service.compute_auto_metric", return_value=(Decimal("0.80"), {"detail": "auto 80%"})):
                with patch("app.services.kpi.calculation_service.audit_service.log"):
                    kpi_calculation_service.calculate_record(db, record.id, force_sync=False)
        assert res_override.actual_value == Decimal("0.95")
        assert res_override.data_source == DataSource.MANUAL
        assert record.total_score == Decimal("1.0000")

        # With force_sync=True: auto value 0.80 overwrites manual override
        db.query.side_effect = [_q(first_val=record), _q(first_val=template), _q(first_val=period), _q(first_val=user)]
        with patch("app.services.kpi.calculation_service.compute_teaching_hours", return_value=hrs_info):
            with patch("app.services.kpi.calculation_service.compute_auto_metric", return_value=(Decimal("0.80"), {"detail": "auto 80%"})):
                with patch("app.services.kpi.calculation_service.audit_service.log"):
                    kpi_calculation_service.calculate_record(db, record.id, force_sync=True)
        assert res_override.actual_value == Decimal("0.80")
        assert res_override.data_source == DataSource.AUTO_SYNC
        assert res_override.override_reason is None
        assert res_override.evidence["detail"] == "auto 80%"


# ---------------------------------------------------------------------------
# 4. Anonymous Benchmark & Read-Only Live Preview
# ---------------------------------------------------------------------------

class TestBenchmarkAndLivePreview:
    def test_benchmark_is_strictly_anonymous_and_accurate(self):
        me = uuid4()
        other1 = uuid4()
        other2 = uuid4()
        m_c2 = SimpleNamespace(metric_code="C2", metric_name="Attendance", is_group_header=False, unit=MetricUnit.PERCENT, weight=Decimal("1.0"))
        r_me = SimpleNamespace(staff_id=me, total_score=Decimal("0.80"), metric_results=[SimpleNamespace(metric=m_c2, actual_value=Decimal("0.90"), converted_score=Decimal("0.80"))])
        r1 = SimpleNamespace(staff_id=other1, total_score=Decimal("0.60"), metric_results=[SimpleNamespace(metric=m_c2, actual_value=Decimal("0.70"), converted_score=Decimal("0.60"))])
        r2 = SimpleNamespace(staff_id=other2, total_score=Decimal("1.00"), metric_results=[SimpleNamespace(metric=m_c2, actual_value=Decimal("1.00"), converted_score=Decimal("1.00"))])
        period = SimpleNamespace(id=uuid4(), name="Kỳ 12/2026")

        db = MagicMock()
        db.query.side_effect = [
            _q(first_val=period),
            _q(all_val=[r_me, r1, r2]),
            _q(all_val=[(me, ContractType.FULL_TIME), (other1, ContractType.FULL_TIME), (other2, ContractType.PART_TIME)]),
        ]
        res = kpi_dashboard_service.get_period_benchmark(db, period.id, me)
        assert res["sample_size"] == 3
        assert res["center_avg_score"] == 0.8
        assert res["center_median_score"] == 0.8
        assert res["group_avg_score"] == 0.7
        assert res["my_score"] == 0.8
        assert res["my_percentile"] == 66.7
        # Ensure zero PII leaks
        serialized = str(res)
        assert str(other1) not in serialized
        assert str(other2) not in serialized
        assert "staff_name" not in serialized

    def test_live_preview_never_commits_and_generates_urgent_nudge(self):
        tid = uuid4()
        period = SimpleNamespace(id=uuid4(), name="Kỳ 12/2026", start_date=date(2026, 12, 1), end_date=date(2026, 12, 31))
        m_c2 = SimpleNamespace(id=uuid4(), metric_code="C2", metric_name="Chuyên cần", is_group_header=False, unit=MetricUnit.PERCENT, target_min=Decimal("0.75"), target_max=Decimal("0.95"), weight=Decimal("1.0"), auto_source="ATTENDANCE_RATE")
        tpl = SimpleNamespace(id=uuid4(), max_bonus_amount=10_000_000, bonus_type=BonusType.FIXED_PER_PERIOD, metrics=[m_c2])
        rec = SimpleNamespace(template_id=tpl.id, metric_results=[])
        urgent_attempt = (datetime.now(timezone.utc) - timedelta(hours=40),)  # 8h left < 12h

        db = MagicMock()
        db.query.side_effect = [
            _q(first_val=period),
            _q(first_val=SimpleNamespace(id=tid, role=UserRole.TEACHER)),
            _q(first_val=rec),
            _q(first_val=tpl),
            _q(all_val=[(uuid4(),)]),
            _q(all_val=[urgent_attempt]),
        ]
        with patch("app.services.kpi.calculation_service.compute_teaching_hours", return_value={"total_hours": Decimal("10.00"), "regular_hours": Decimal("8.00"), "substitute_hours": Decimal("2.00")}):
            with patch("app.services.kpi.calculation_service.compute_auto_metric", return_value=(Decimal("0.80"), {"detail": "80%"})):
                with patch("app.services.kpi.calculation_service.system_setting_service.get_setting_int", return_value=48):
                    res = kpi_calculation_service.get_live_preview(db, tid)
        assert db.commit.call_count == 0
        assert res["teaching_hours"] == 10.0
        assert res["substitute_hours"] == 2.0
        assert res["urgent_grading_count"] == 1
        assert res["nudges"][0]["severity"] == "urgent"


# ---------------------------------------------------------------------------
# 5. PDF Payslip & CSV Export
# ---------------------------------------------------------------------------

class TestPayslipPdfAndCsv:
    def test_number_to_vi_words(self):
        assert _number_to_vi_words(0) == "Không đồng"
        assert "triệu" in _number_to_vi_words(12_500_000)

    def test_generate_payslip_pdf_returns_valid_pdf_bytes(self):
        tid = uuid4()
        sal_id = uuid4()
        adj = SalaryAdjustmentResponse(
            id=uuid4(),
            salary_id=sal_id,
            adjustment_type=AdjustmentType.ALLOWANCE,
            amount=600000,
            reason="Dạy thế: 2 buổi",
            created_at=datetime.now(timezone.utc),
        )
        sal = SalaryResponse(
            id=sal_id,
            teacher_id=tid,
            teacher_name="Nguyễn Thị Lan Anh",
            period="2026-12",
            contract_type=ContractType.FULL_TIME,
            lesson_count=24,
            base_salary_calc=10_000_000,
            kpi_bonus_calc=2_500_000,
            fixed_allowance=500_000,
            total_adjustments=600_000,
            net_salary=13_600_000,
            status=SalaryStatus.APPROVED,
            approved_at=datetime.now(timezone.utc),
            adjustments=[adj],
        )
        teacher = SimpleNamespace(id=tid, full_name="Nguyễn Thị Lan Anh", email="lananh@lotus.edu.vn")
        db = MagicMock()
        db.query.return_value = _q(first_val=teacher)
        with patch("app.services.kpi.payslip_pdf_service.salary_service.get_salary", return_value=sal):
            pdf_bytes, filename = payslip_pdf_service.generate_payslip_pdf(db, sal_id, SimpleNamespace(id=tid, role=UserRole.TEACHER))
        assert pdf_bytes.startswith(b"%PDF-")
        assert len(pdf_bytes) > 1500
        assert filename.endswith(".pdf")

    def test_export_payroll_csv_has_utf8_bom_and_headers(self):
        sal = SalaryResponse(
            id=uuid4(),
            teacher_id=uuid4(),
            teacher_name="Trần Minh Đức",
            period="2026-12",
            contract_type=ContractType.PART_TIME,
            lesson_count=16,
            base_salary_calc=4_800_000,
            kpi_bonus_calc=1_000_000,
            fixed_allowance=0,
            total_adjustments=0,
            net_salary=5_800_000,
            status=SalaryStatus.PAID,
        )
        db = MagicMock()
        db.query.return_value = _q(all_val=[SimpleNamespace(id=sal.id)])
        with patch("app.services.kpi.payslip_pdf_service.salary_service._enrich_with_teacher_name", return_value=[sal]):
            csv_bytes, filename = payslip_pdf_service.export_payroll_csv(db, "2026-12")
        assert csv_bytes.startswith(b"\xef\xbb\xbf")  # UTF-8-SIG BOM
        text = csv_bytes.decode("utf-8-sig")
        assert "Trần Minh Đức" in text
        assert "Thực nhận (VNĐ)" in text
        assert filename == "bang-luong-2026-12.csv"


# ---------------------------------------------------------------------------
# 6. Period service selects template by contract_type first
# ---------------------------------------------------------------------------

class TestPeriodContractTemplateSelection:
    def test_prefers_payroll_config_contract_type_over_user_role(self):
        from app.schemas.kpi.kpi import KPIPeriodCreate
        from app.models.kpi import PeriodType

        staff = SimpleNamespace(id=uuid4(), role=UserRole.TEACHER)
        cfg = SimpleNamespace(teacher_id=staff.id, contract_type=ContractType.PART_TIME)
        tpl_full = SimpleNamespace(id=uuid4(), contract_type=ContractType.FULL_TIME, version=1, is_active=True, metrics=[])
        tpl_part = SimpleNamespace(id=uuid4(), contract_type=ContractType.PART_TIME, version=1, is_active=True, metrics=[])

        added = []
        db = MagicMock()
        db.add.side_effect = lambda obj: added.append(obj)
        db.query.side_effect = [
            _q(all_val=[tpl_full, tpl_part]),
            _q(all_val=[cfg]),
            _q(all_val=[staff]),
        ]
        payload = KPIPeriodCreate(name="T12", period_type=PeriodType.MONTHLY, start_date=date(2026, 12, 1), end_date=date(2026, 12, 31))
        res = kpi_period_service.create_period(db, payload, uuid4())
        assert res["records_created"] == 1
        # The created KPIRecord must use tpl_part (from payroll config), NOT tpl_full!
        created_records = [o for o in added if getattr(o, "staff_id", None) == staff.id]
        assert len(created_records) == 1
        assert created_records[0].template_id == tpl_part.id
