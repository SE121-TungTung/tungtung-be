"""
Unit tests for the Lotus KPI Calculation Engine.

Tests the scoring formula against the sample data from the spec:
- Total expected score: 0.872
- Total expected bonus: 13,080,000 VND
"""

import pytest
from decimal import Decimal
from app.services.kpi.calculation_service import KPICalculationService
from app.models.kpi import MetricUnit


calc = KPICalculationService()


class TestMetricScoreCalculation:
    """Test individual metric scoring formula."""

    # ----- PERCENT / SCORE unit tests -----

    def test_a1_below_minimum(self):
        """A1: actual=0.31, min=0.4, max=1.0, weight=0.12 → 0 (below min)"""
        score = calc.calculate_metric_score(
            actual=Decimal("0.31"),
            target_min=Decimal("0.4"),
            target_max=Decimal("1.0"),
            weight=Decimal("0.12"),
            unit=MetricUnit.PERCENT,
        )
        assert score == Decimal("0"), f"Expected 0, got {score}"

    def test_a2_linear_interpolation(self):
        """A2: actual=0.06, min=0, max=0.1, weight=0.02 → 0.012"""
        score = calc.calculate_metric_score(
            actual=Decimal("0.06"),
            target_min=Decimal("0"),
            target_max=Decimal("0.1"),
            weight=Decimal("0.02"),
            unit=MetricUnit.PERCENT,
        )
        assert score == Decimal("0.0120"), f"Expected 0.0120, got {score}"

    def test_a3_full_score(self):
        """A3: actual=1.0, min=0.9, max=1.0, weight=0.08 → 0.08 (full)"""
        score = calc.calculate_metric_score(
            actual=Decimal("1.0"),
            target_min=Decimal("0.9"),
            target_max=Decimal("1.0"),
            weight=Decimal("0.08"),
            unit=MetricUnit.PERCENT,
        )
        assert score == Decimal("0.08"), f"Expected 0.08, got {score}"

    def test_a4_full_score(self):
        """A4: actual=1.0, min=0.8, max=1.0, weight=0.08 → 0.08"""
        score = calc.calculate_metric_score(
            actual=Decimal("1.0"),
            target_min=Decimal("0.8"),
            target_max=Decimal("1.0"),
            weight=Decimal("0.08"),
            unit=MetricUnit.PERCENT,
        )
        assert score == Decimal("0.08"), f"Expected 0.08, got {score}"

    def test_a5_full_score(self):
        """A5: actual=1.0, min=0.9, max=1.0, weight=0.08 → 0.08"""
        score = calc.calculate_metric_score(
            actual=Decimal("1.0"),
            target_min=Decimal("0.9"),
            target_max=Decimal("1.0"),
            weight=Decimal("0.08"),
            unit=MetricUnit.PERCENT,
        )
        assert score == Decimal("0.08"), f"Expected 0.08, got {score}"

    def test_b1_full_score(self):
        """B1: actual=1.0, min=0.5, max=1.0, weight=0.15 → 0.15"""
        score = calc.calculate_metric_score(
            actual=Decimal("1.0"),
            target_min=Decimal("0.5"),
            target_max=Decimal("1.0"),
            weight=Decimal("0.15"),
            unit=MetricUnit.PERCENT,
        )
        assert score == Decimal("0.15"), f"Expected 0.15, got {score}"

    def test_b2_full_score(self):
        """B2: actual=1.0, min=0.5, max=1.0, weight=0.15 → 0.15"""
        score = calc.calculate_metric_score(
            actual=Decimal("1.0"),
            target_min=Decimal("0.5"),
            target_max=Decimal("1.0"),
            weight=Decimal("0.15"),
            unit=MetricUnit.PERCENT,
        )
        assert score == Decimal("0.15"), f"Expected 0.15, got {score}"

    def test_c1_full_score(self):
        """C1: actual=1.0, min=0.7, max=1.0, weight=0.20 → 0.20"""
        score = calc.calculate_metric_score(
            actual=Decimal("1.0"),
            target_min=Decimal("0.7"),
            target_max=Decimal("1.0"),
            weight=Decimal("0.20"),
            unit=MetricUnit.PERCENT,
        )
        assert score == Decimal("0.20"), f"Expected 0.20, got {score}"

    def test_d2_full_score(self):
        """D2: actual=1.0, min=0.7, max=1.0, weight=0.05 → 0.05"""
        score = calc.calculate_metric_score(
            actual=Decimal("1.0"),
            target_min=Decimal("0.7"),
            target_max=Decimal("1.0"),
            weight=Decimal("0.05"),
            unit=MetricUnit.PERCENT,
        )
        assert score == Decimal("0.05"), f"Expected 0.05, got {score}"

    # ----- COUNT / STUDENT unit tests -----

    def test_a6_full_score_student(self):
        """A6: actual=2, min=0, max=2, weight=0.02 → 0.02 (student unit)"""
        score = calc.calculate_metric_score(
            actual=Decimal("2"),
            target_min=Decimal("0"),
            target_max=Decimal("2"),
            weight=Decimal("0.02"),
            unit=MetricUnit.STUDENT,
        )
        assert score == Decimal("0.02"), f"Expected 0.02, got {score}"

    def test_d1_full_score_count(self):
        """D1: actual=2, min=0, max=2, weight=0.025 → 0.025 (count unit)"""
        score = calc.calculate_metric_score(
            actual=Decimal("2"),
            target_min=Decimal("0"),
            target_max=Decimal("2"),
            weight=Decimal("0.025"),
            unit=MetricUnit.COUNT,
        )
        assert score == Decimal("0.025"), f"Expected 0.025, got {score}"

    def test_d3_full_score_count(self):
        """D3: actual=5, min=0, max=5, weight=0.025 → 0.025 (count unit)"""
        score = calc.calculate_metric_score(
            actual=Decimal("5"),
            target_min=Decimal("0"),
            target_max=Decimal("5"),
            weight=Decimal("0.025"),
            unit=MetricUnit.COUNT,
        )
        assert score == Decimal("0.025"), f"Expected 0.025, got {score}"

    def test_count_partial(self):
        """Count partial: actual=1, max=2, weight=0.025 → 0.0125"""
        score = calc.calculate_metric_score(
            actual=Decimal("1"),
            target_min=Decimal("0"),
            target_max=Decimal("2"),
            weight=Decimal("0.025"),
            unit=MetricUnit.COUNT,
        )
        assert score == Decimal("0.0125"), f"Expected 0.0125, got {score}"

    def test_count_zero(self):
        """Count zero: actual=0, max=5, weight=0.025 → 0"""
        score = calc.calculate_metric_score(
            actual=Decimal("0"),
            target_min=Decimal("0"),
            target_max=Decimal("5"),
            weight=Decimal("0.025"),
            unit=MetricUnit.COUNT,
        )
        assert score == Decimal("0"), f"Expected 0, got {score}"

    def test_count_over_max(self):
        """Count over max: actual=10, max=5, weight=0.025 → 0.025 (capped)"""
        score = calc.calculate_metric_score(
            actual=Decimal("10"),
            target_min=Decimal("0"),
            target_max=Decimal("5"),
            weight=Decimal("0.025"),
            unit=MetricUnit.COUNT,
        )
        assert score == Decimal("0.025"), f"Expected 0.025, got {score}"

    # ----- Edge cases -----

    def test_percent_at_exact_min(self):
        """At exact min: actual=0.4, min=0.4, max=1.0, weight=0.12 → 0 (not >= max, but = min)."""
        score = calc.calculate_metric_score(
            actual=Decimal("0.4"),
            target_min=Decimal("0.4"),
            target_max=Decimal("1.0"),
            weight=Decimal("0.12"),
            unit=MetricUnit.PERCENT,
        )
        # At min → interpolation = weight × (0.4-0.4)/(1.0-0.4) = 0
        assert score == Decimal("0"), f"Expected 0, got {score}"

    def test_percent_just_above_min(self):
        """Just above min: actual=0.41, min=0.4, max=1.0, weight=0.12."""
        score = calc.calculate_metric_score(
            actual=Decimal("0.41"),
            target_min=Decimal("0.4"),
            target_max=Decimal("1.0"),
            weight=Decimal("0.12"),
            unit=MetricUnit.PERCENT,
        )
        # weight × (0.41-0.4)/(1.0-0.4) = 0.12 × 0.01/0.6 = 0.002
        assert score == Decimal("0.0020"), f"Expected 0.0020, got {score}"

    def test_zero_weight(self):
        """Weight = 0 → always 0."""
        score = calc.calculate_metric_score(
            actual=Decimal("1.0"),
            target_min=Decimal("0"),
            target_max=Decimal("1"),
            weight=Decimal("0"),
            unit=MetricUnit.PERCENT,
        )
        assert score == Decimal("0"), f"Expected 0, got {score}"


class TestTotalScoreCalculation:
    """
    Test total score calculation against the spec example.

    Sample data from the spec:
    A1: 0.31 (0), A2: 0.06 (0.012), A3: 1.0 (0.08), A4: 1.0 (0.08),
    A5: 1.0 (0.08), A6: 2 (0.02), B1: 1.0 (0.15), B2: 1.0 (0.15),
    C1: 1.0 (0.20), D1: 2 (0.025), D2: 1.0 (0.05), D3: 5 (0.025)
    
    Total = 0.872
    Bonus = 15,000,000 × 0.872 = 13,080,000
    
    NOTE: The weights in the template use pre-computed values where
    metric_weight = weight_in_group × group_weight. E.g. A1: 0.3 × 0.4 = 0.12
    """

    METRICS = [
        # (actual, min, max, weight, unit)
        (Decimal("0.31"), Decimal("0.4"), Decimal("1.0"), Decimal("0.12"), MetricUnit.PERCENT),    # A1
        (Decimal("0.06"), Decimal("0.0"), Decimal("0.1"), Decimal("0.02"), MetricUnit.PERCENT),    # A2
        (Decimal("1.0"),  Decimal("0.9"), Decimal("1.0"), Decimal("0.08"), MetricUnit.PERCENT),    # A3
        (Decimal("1.0"),  Decimal("0.8"), Decimal("1.0"), Decimal("0.08"), MetricUnit.PERCENT),    # A4
        (Decimal("1.0"),  Decimal("0.9"), Decimal("1.0"), Decimal("0.08"), MetricUnit.PERCENT),    # A5
        (Decimal("2"),    Decimal("0"),   Decimal("2"),   Decimal("0.02"), MetricUnit.STUDENT),    # A6
        (Decimal("1.0"),  Decimal("0.5"), Decimal("1.0"), Decimal("0.15"), MetricUnit.PERCENT),    # B1
        (Decimal("1.0"),  Decimal("0.5"), Decimal("1.0"), Decimal("0.15"), MetricUnit.PERCENT),    # B2
        (Decimal("1.0"),  Decimal("0.7"), Decimal("1.0"), Decimal("0.20"), MetricUnit.PERCENT),    # C1
        (Decimal("2"),    Decimal("0"),   Decimal("2"),   Decimal("0.025"), MetricUnit.COUNT),     # D1
        (Decimal("1.0"),  Decimal("0.7"), Decimal("1.0"), Decimal("0.05"), MetricUnit.PERCENT),    # D2
        (Decimal("5"),    Decimal("0"),   Decimal("5"),   Decimal("0.025"), MetricUnit.COUNT),     # D3
    ]

    def test_total_score(self):
        """Verify total score matches spec: 0.872"""
        total = Decimal("0")
        for actual, min_val, max_val, weight, unit in self.METRICS:
            score = calc.calculate_metric_score(actual, min_val, max_val, weight, unit)
            total += score

        # Allow small rounding variance
        assert abs(total - Decimal("0.872")) < Decimal("0.001"), \
            f"Expected ~0.872, got {total}"

    def test_bonus_calculation(self):
        """Verify bonus: 15,000,000 × 0.872 = 13,080,000"""
        total = Decimal("0")
        for actual, min_val, max_val, weight, unit in self.METRICS:
            score = calc.calculate_metric_score(actual, min_val, max_val, weight, unit)
            total += score

        max_bonus = Decimal("15000000")
        bonus = max_bonus * total
        expected_bonus = Decimal("13080000")

        assert abs(bonus - expected_bonus) < Decimal("10000"), \
            f"Expected ~13,080,000, got {bonus}"

    def test_weight_sum_equals_one(self):
        """Verify all weights sum to 1.0."""
        total_weight = sum(w for _, _, _, w, _ in self.METRICS)
        assert total_weight == Decimal("1.000"), f"Expected 1.0, got {total_weight}"


class TestSupportCalcFormula:
    """Test the support calculator A1/A2 formula."""

    def test_basic_calculation(self):
        """Test with spec example: 32 students, 10 above avg, 2 above high."""
        from app.services.kpi.support_calc_service import SupportCalcService
        from app.schemas.kpi.kpi import SupportCalcRequest

        svc = SupportCalcService()
        payload = SupportCalcRequest(
            class_size=32,
            max_score=9,
            avg_threshold=4.5,
            above_avg_count=10,
            high_threshold=7.0,
            above_high_count=2,
        )

        result = svc.calculate_rates(payload)
        assert result["rate_above_avg"] == 0.375   # (10+2)/32
        assert result["rate_above_high"] == 0.0625  # 2/32
        assert result["breakdown"]["total_students"] == 32
        assert result["breakdown"]["above_avg_only"] == 10
        assert result["breakdown"]["above_high"] == 2
        assert result["breakdown"]["below_avg"] == 20

    def test_all_above_avg(self):
        """All students above average."""
        from app.services.kpi.support_calc_service import SupportCalcService
        from app.schemas.kpi.kpi import SupportCalcRequest

        svc = SupportCalcService()
        payload = SupportCalcRequest(
            class_size=20,
            max_score=10,
            avg_threshold=5.0,
            above_avg_count=15,
            high_threshold=8.0,
            above_high_count=5,
        )

        result = svc.calculate_rates(payload)
        assert result["rate_above_avg"] == 1.0      # (15+5)/20
        assert result["rate_above_high"] == 0.25     # 5/20


class TestKPICalculationServicePaths:
    """Comprehensive unit tests for KPICalculationService orchestration and edge cases."""

    def test_calculate_metric_score_remaining_branches(self):
        # PERCENT/SCORE denominator <= 0
        assert calc.calculate_metric_score(
            Decimal("0.8"), Decimal("0.8"), Decimal("0.8"), Decimal("0.1"), MetricUnit.PERCENT
        ) == Decimal("0.1")
        # COUNT negative & target_max <= 0
        assert calc.calculate_metric_score(
            Decimal("-1"), Decimal("0"), Decimal("5"), Decimal("0.1"), MetricUnit.COUNT
        ) == Decimal("0")
        assert calc.calculate_metric_score(
            Decimal("1"), Decimal("0"), Decimal("0"), Decimal("0.1"), MetricUnit.COUNT
        ) == Decimal("0.1")
        # Fallback unit=None branches
        assert calc.calculate_metric_score(
            Decimal("0.2"), Decimal("0.5"), Decimal("1.0"), Decimal("0.2"), None
        ) == Decimal("0")
        assert calc.calculate_metric_score(
            Decimal("1.2"), Decimal("0.5"), Decimal("1.0"), Decimal("0.2"), None
        ) == Decimal("0.2")
        assert calc.calculate_metric_score(
            Decimal("0.75"), Decimal("0.5"), Decimal("1.0"), Decimal("0.2"), None
        ) == Decimal("0.1000")

    def test_calculate_record_validation_errors(self):
        from unittest.mock import MagicMock
        from uuid import uuid4
        from app.models.kpi import ApprovalStatus, KPIPeriod, KPIRecord, KPITemplate

        rid = uuid4()
        # Not found
        db = MagicMock()
        db.query.return_value.filter.return_value.first.return_value = None
        with pytest.raises(ValueError, match="not found"):
            calc.calculate_record(db, rid)

        # Approved record rejected
        approved = MagicMock(spec=KPIRecord, id=rid, approval_status=ApprovalStatus.APPROVED)
        db.query.return_value.filter.return_value.first.return_value = approved
        with pytest.raises(ValueError, match="đã được duyệt"):
            calc.calculate_record(db, rid)

        # Missing template
        draft = MagicMock(spec=KPIRecord, id=rid, approval_status=ApprovalStatus.DRAFT, template_id=uuid4(), period_id=uuid4())
        db.query.side_effect = [
            MagicMock(filter=MagicMock(return_value=MagicMock(first=MagicMock(return_value=draft)))),
            MagicMock(filter=MagicMock(return_value=MagicMock(first=MagicMock(return_value=None)))),
        ]
        with pytest.raises(ValueError, match="Template"):
            calc.calculate_record(db, rid)

        # Closed period rejected
        tmpl = MagicMock(spec=KPITemplate, id=draft.template_id)
        closed_period = MagicMock(spec=KPIPeriod, id=draft.period_id, is_active=False)
        db.query.side_effect = [
            MagicMock(filter=MagicMock(return_value=MagicMock(first=MagicMock(return_value=draft)))),
            MagicMock(filter=MagicMock(return_value=MagicMock(first=MagicMock(return_value=tmpl)))),
            MagicMock(filter=MagicMock(return_value=MagicMock(first=MagicMock(return_value=closed_period)))),
        ]
        with pytest.raises(ValueError, match="đã đóng"):
            calc.calculate_record(db, rid)

    def test_calculate_record_auto_sync_override_and_notes(self):
        from datetime import date
        from types import SimpleNamespace
        from unittest.mock import MagicMock, patch
        from uuid import uuid4
        from app.models.kpi import ApprovalStatus, BonusType, DataSource, KPIPeriod, KPIRecord, KPITemplate
        from app.models.user import UserRole

        rid, tid, pid, sid = uuid4(), uuid4(), uuid4(), uuid4()
        m_header = SimpleNamespace(is_group_header=True)
        m_auto_low = SimpleNamespace(
            is_group_header=False, auto_source="ATTENDANCE_RATE",
            target_min=Decimal("0.8"), target_max=Decimal("1.0"),
            weight=Decimal("0.5"), unit=MetricUnit.PERCENT,
        )
        m_override = SimpleNamespace(
            is_group_header=False, auto_source="GRADING_SLA",
            target_min=Decimal("0.5"), target_max=Decimal("1.0"),
            weight=Decimal("0.3"), unit=MetricUnit.PERCENT,
        )
        m_none = SimpleNamespace(
            is_group_header=False, auto_source=None,
            target_min=Decimal("0.0"), target_max=Decimal("1.0"),
            weight=Decimal("0.2"), unit=MetricUnit.PERCENT,
        )
        r_header = SimpleNamespace(metric=m_header, actual_value=None, data_source=DataSource.MANUAL, override_reason=None, evidence=None, converted_score=None, note=None)
        r_auto_low = SimpleNamespace(metric=m_auto_low, actual_value=None, data_source=DataSource.MANUAL, override_reason=None, evidence=None, converted_score=None, note=None)
        r_override = SimpleNamespace(metric=m_override, actual_value=Decimal("0.9"), data_source=DataSource.MANUAL, override_reason="Admin adjusted", evidence={"detail": "ok"}, converted_score=None, note=None)
        r_none = SimpleNamespace(metric=m_none, actual_value=None, data_source=DataSource.MANUAL, override_reason=None, evidence=None, converted_score=None, note=None)

        record = SimpleNamespace(
            id=rid, template_id=tid, period_id=pid, staff_id=sid,
            approval_status=ApprovalStatus.DRAFT,
            metric_results=[r_header, r_auto_low, r_override, r_none],
            teaching_hours=Decimal("0"), total_score=Decimal("0"), bonus_amount=Decimal("0"),
        )
        tmpl = SimpleNamespace(id=tid, bonus_type=BonusType.FIXED_PER_PERIOD, max_bonus_amount=Decimal("10000000"))
        period = SimpleNamespace(id=pid, is_active=True, start_date=date(2026, 9, 1), end_date=date(2026, 9, 30))
        user = SimpleNamespace(id=sid, role=UserRole.TEACHER)

        db = MagicMock()
        db.query.side_effect = [
            MagicMock(filter=MagicMock(return_value=MagicMock(first=MagicMock(return_value=record)))),
            MagicMock(filter=MagicMock(return_value=MagicMock(first=MagicMock(return_value=tmpl)))),
            MagicMock(filter=MagicMock(return_value=MagicMock(first=MagicMock(return_value=period)))),
            MagicMock(filter=MagicMock(return_value=MagicMock(first=MagicMock(return_value=user)))),
        ]
        with (
            patch("app.services.kpi.calculation_service.compute_teaching_hours", return_value={"total_hours": Decimal("20")}),
            patch("app.services.kpi.calculation_service.compute_auto_metric", return_value=(Decimal("0.5"), {"detail": "low attendance"})),
            patch("app.services.kpi.calculation_service.audit_service.log"),
        ):
            out = calc.calculate_record(db, rid, actor_id=sid, force_sync=False)

        assert out.teaching_hours == Decimal("20")
        assert r_auto_low.converted_score == Decimal("0")
        assert "Dưới ngưỡng tối thiểu" in r_auto_low.note
        assert r_override.actual_value == Decimal("0.9")  # preserved manual override
        assert r_none.converted_score is None
        assert db.commit.called

    def test_bulk_calculate_period_and_recalculate_bonus(self):
        from unittest.mock import MagicMock, patch
        from uuid import uuid4
        from app.models.kpi import BonusType

        pid, r1_id, r2_id, tid = uuid4(), uuid4(), uuid4(), uuid4()
        db = MagicMock()
        db.query.return_value.filter.return_value.all.return_value = [
            MagicMock(id=r1_id),
            MagicMock(id=r2_id),
        ]
        with (
            patch.object(calc, "calculate_record", side_effect=[MagicMock(), ValueError("boom")]),
            patch("app.services.kpi.calculation_service.audit_service.log"),
        ):
            res = calc.bulk_calculate_period(db, pid, actor_id=uuid4())
        assert res["total"] == 2
        assert res["processed"] == 1
        assert len(res["errors"]) == 1

        # recalculate_bonus: missing record, missing template, PER_HOUR & unknown bonus_type
        db2 = MagicMock()
        db2.query.return_value.filter.return_value.first.return_value = None
        with pytest.raises(ValueError, match="not found"):
            calc.recalculate_bonus(db2, r1_id)

        rec = MagicMock(id=r1_id, template_id=tid, total_score=Decimal("0.8"), teaching_hours=Decimal("10"))
        tmpl_hour = MagicMock(bonus_type=BonusType.PER_HOUR, max_bonus_amount=Decimal("50000"))
        db3 = MagicMock()
        db3.query.side_effect = [
            MagicMock(filter=MagicMock(return_value=MagicMock(first=MagicMock(return_value=rec)))),
            MagicMock(filter=MagicMock(return_value=MagicMock(first=MagicMock(return_value=tmpl_hour)))),
        ]
        out = calc.recalculate_bonus(db3, r1_id)
        assert out.bonus_amount == Decimal("400000.00")

        # Unknown bonus_type -> 0.00
        assert calc._calculate_bonus(Decimal("0.8"), MagicMock(bonus_type="OTHER", max_bonus_amount=100), Decimal("5")) == Decimal("0.00")

    def test_get_live_preview_no_period_and_with_nudges(self):
        from datetime import date, datetime, timedelta, timezone
        from types import SimpleNamespace
        from unittest.mock import MagicMock, patch
        from uuid import uuid4
        from app.models.kpi import BonusType
        from app.models.user import UserRole

        sid = uuid4()
        # No active period
        db_empty = MagicMock()
        db_empty.query.return_value.filter.return_value.order_by.return_value.first.return_value = None
        empty_res = calc.get_live_preview(db_empty, sid)
        assert empty_res["period_id"] is None
        assert empty_res["nudges"] == []

        # Active period with weak ATTENDANCE_RATE, weak LESSON_PREP_RATE & urgent grading attempt
        pid, tid = uuid4(), uuid4()
        period = SimpleNamespace(id=pid, name="Tháng 9", start_date=date(2026, 9, 1), end_date=date(2026, 9, 30))
        user = SimpleNamespace(id=sid, role=UserRole.TEACHER)
        m1 = SimpleNamespace(id=uuid4(), is_group_header=False, metric_code="A1", metric_name="Chuyên cần", unit=MetricUnit.PERCENT, auto_source="ATTENDANCE_RATE", target_min=0.7, target_max=1.0, weight=0.5)
        m2 = SimpleNamespace(id=uuid4(), is_group_header=False, metric_code="A2", metric_name="Giáo án", unit=MetricUnit.PERCENT, auto_source="LESSON_PREP_RATE", target_min=0.7, target_max=1.0, weight=0.5)
        tmpl = SimpleNamespace(id=tid, metrics=[m1, m2], bonus_type=BonusType.FIXED_PER_PERIOD, max_bonus_amount=Decimal("1000000"))
        rec = SimpleNamespace(template_id=tid, metric_results=[])
        urgent_sub = datetime.now(timezone.utc) - timedelta(hours=40)

        db = MagicMock()
        db.query.side_effect = [
            MagicMock(filter=MagicMock(return_value=MagicMock(order_by=MagicMock(return_value=MagicMock(first=MagicMock(return_value=period)))))),
            MagicMock(filter=MagicMock(return_value=MagicMock(first=MagicMock(return_value=user)))),
            MagicMock(filter=MagicMock(return_value=MagicMock(first=MagicMock(return_value=rec)))),
            MagicMock(filter=MagicMock(return_value=MagicMock(first=MagicMock(return_value=tmpl)))),
            MagicMock(join=MagicMock(return_value=MagicMock(filter=MagicMock(return_value=MagicMock(all=MagicMock(return_value=[(urgent_sub,)])))))),
        ]
        with (
            patch("app.services.kpi.calculation_service.compute_teaching_hours", return_value={"total_hours": Decimal("10"), "regular_hours": Decimal("8"), "substitute_hours": Decimal("2")}),
            patch("app.services.kpi.calculation_service.compute_auto_metric", side_effect=[(Decimal("0.75"), {"detail": "att low"}), (Decimal("0.80"), {"detail": "prep low"})]),
            patch("app.services.kpi.calculation_service.system_setting_service.get_setting_int", return_value=48),
            patch("app.services.kpi.calculation_service._get_staff_class_ids", return_value=[uuid4()]),
        ):
            preview = calc.get_live_preview(db, sid)

        assert preview["urgent_grading_count"] == 1
        assert preview["avg_attendance_rate"] == 75.0
        severities = [n["severity"] for n in preview["nudges"]]
        assert "urgent" in severities
        assert "warning" in severities
        assert "info" in severities

