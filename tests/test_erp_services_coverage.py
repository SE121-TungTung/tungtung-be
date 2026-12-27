"""
Targeted unit tests to maximize coverage across Cluster C services:
- app/services/kpi/record_service.py (KPIRecordService + ensure_period_open)
- app/services/kpi/template_service.py (KPITemplateService)
- app/services/kpi/support_calc_service.py (SupportCalcService)
- app/services/academic/attendance_service.py (stats, alerts, cert eligibility, config, P2 scope branches)
"""

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.core.exceptions import APIException
from app.models.kpi import (
    ApprovalAction,
    ApprovalStatus,
    BonusType,
    ContractType,
    DataSource,
    KPIApprovalLog,
    KPITemplate,
    KPITemplateMetric,
    MetricUnit,
    SupportCalcEntry,
)
from app.models.session_attendance import (
    AbsenceRequestStatus,
    AttendanceRecord,
    AttendanceStatus,
    SessionStatus,
)
from app.models.user import UserRole
from app.schemas.academic.attendance import (
    AdminAttendanceOverrideRequest,
    AttendanceConfigUpdate,
    AttendanceNoteUpdate,
    BatchNoteUpdateRequest,
)
from app.schemas.kpi.kpi import (
    KPITemplateCreate,
    KPITemplateMetricCreate,
    KPITemplateMetricUpdate,
    KPITemplateUpdate,
    MetricActualValueInput,
    SupportCalcRequest,
    UpdateMetricsRequest,
)
from app.services.academic.attendance_service import AttendanceService
from app.services.kpi.record_service import KPIRecordService, ensure_period_open
from app.services.kpi.support_calc_service import SupportCalcService
from app.services.kpi.template_service import KPITemplateService


def _mock_query(first_val=None, all_val=None, count_val=0, scalar_val=0):
    q = MagicMock()
    q.filter.return_value = q
    q.join.return_value = q
    q.outerjoin.return_value = q
    q.options.return_value = q
    q.order_by.return_value = q
    q.group_by.return_value = q
    q.having.return_value = q
    q.subquery.return_value = MagicMock(
        c=SimpleNamespace(student_id="sid", class_id="cid", absent_count=MagicMock())
    )
    q.offset.return_value = q
    q.limit.return_value = q
    q.with_for_update.return_value = q
    q.first.return_value = first_val
    q.all.return_value = all_val if all_val is not None else []
    q.count.return_value = count_val
    q.scalar.return_value = scalar_val
    return q


# ============================================================================
# 1. KPIRecordService & ensure_period_open
# ============================================================================


class TestKPIRecordService:
    def test_ensure_period_open(self):
        db_none = MagicMock()
        ensure_period_open(db_none, None)
        db_none.query.assert_not_called()

        db_open = MagicMock()
        db_open.query.return_value = _mock_query(first_val=SimpleNamespace(is_active=True))
        ensure_period_open(db_open, uuid4())

        db_closed = MagicMock()
        db_closed.query.return_value = _mock_query(first_val=SimpleNamespace(is_active=False))
        with pytest.raises(HTTPException) as exc:
            ensure_period_open(db_closed, uuid4())
        assert exc.value.status_code == 400

    def test_list_records_with_filters_and_optional_config(self):
        svc = KPIRecordService()
        rec1 = SimpleNamespace(
            id=uuid4(),
            staff_id=uuid4(),
            period_id=uuid4(),
            total_score=Decimal("0.85"),
            bonus_amount=Decimal("1500000"),
            teaching_hours=Decimal("40"),
            approval_status=ApprovalStatus.APPROVED,
            submitted_at=datetime.now(timezone.utc),
            approved_at=datetime.now(timezone.utc),
        )
        rec2 = SimpleNamespace(
            id=uuid4(),
            staff_id=uuid4(),
            period_id=rec1.period_id,
            total_score=None,
            bonus_amount=None,
            teaching_hours=None,
            approval_status=ApprovalStatus.DRAFT,
            submitted_at=None,
            approved_at=None,
        )
        u1 = SimpleNamespace(first_name="An", last_name="Nguyen")
        u2 = SimpleNamespace(first_name="Binh", last_name="Tran")
        period = SimpleNamespace(name="Q4 2026")
        cfg = SimpleNamespace(contract_type=ContractType.FULL_TIME)

        db = MagicMock()
        db.query.return_value = _mock_query(
            count_val=2,
            all_val=[(rec1, u1, period, cfg), (rec2, u2, period, None)],
        )
        items, total = svc.list_records(
            db,
            period_id=rec1.period_id,
            staff_id=rec1.staff_id,
            status=ApprovalStatus.APPROVED,
            contract_type="FULL_TIME",
            page=2,
            limit=10,
        )
        assert total == 2
        assert items[0]["staff_contract"] == ContractType.FULL_TIME
        assert items[0]["total_score"] == 0.85
        assert items[1]["staff_contract"] is None
        assert items[1]["total_score"] is None

    def test_get_record_detail_404_and_full_breakdown(self):
        svc = KPIRecordService()
        db_404 = MagicMock()
        db_404.query.return_value = _mock_query(first_val=None)
        with pytest.raises(HTTPException) as exc:
            svc.get_record_detail(db_404, uuid4())
        assert exc.value.status_code == 404

        tm_group = SimpleNamespace(
            id=uuid4(),
            metric_code="A",
            metric_name="Group A",
            is_group_header=True,
            unit=None,
            target_min=None,
            target_max=None,
            weight=None,
            group_weight=Decimal("0.6"),
            auto_source=None,
        )
        tm_leaf = SimpleNamespace(
            id=uuid4(),
            metric_code="A1",
            metric_name="Completion",
            is_group_header=False,
            unit=MetricUnit.PERCENT,
            target_min=Decimal("0.7"),
            target_max=Decimal("1.0"),
            weight=Decimal("0.6"),
            group_weight=None,
            auto_source="TEACHING_COMPLETION",
        )
        res_leaf = SimpleNamespace(
            id=uuid4(),
            metric_id=tm_leaf.id,
            metric=tm_leaf,
            actual_value=Decimal("0.95"),
            converted_score=Decimal("0.5"),
            data_source=DataSource.AUTO_SYNC,
            evidence={"source": "TEACHING_COMPLETION"},
            override_reason=None,
            note="OK",
        )
        record = SimpleNamespace(
            id=uuid4(),
            staff_id=uuid4(),
            template_id=uuid4(),
            period=SimpleNamespace(id=uuid4(), name="Q4"),
            template=SimpleNamespace(id=uuid4(), name="GV Template"),
            metric_results=[res_leaf],
            total_score=Decimal("0.5"),
            bonus_amount=Decimal("500000"),
            teaching_hours=Decimal("32"),
            approval_status=ApprovalStatus.SUBMITTED,
            submitted_at=datetime.now(timezone.utc),
            approved_by=None,
            approved_at=None,
            rejection_note=None,
        )
        user = SimpleNamespace(first_name="An", last_name="Nguyen")
        cfg = SimpleNamespace(contract_type=ContractType.PART_TIME)

        db = MagicMock()
        db.query.side_effect = [
            _mock_query(first_val=record),
            _mock_query(first_val=user),
            _mock_query(first_val=cfg),
            _mock_query(all_val=[tm_group, tm_leaf]),
        ]
        detail = svc.get_record_detail(db, record.id)
        assert detail["staff_name"] == "An Nguyen"
        assert detail["staff_contract"] == ContractType.PART_TIME
        assert detail["metrics"][0]["is_group_header"] is True
        assert detail["metrics"][0]["converted_score"] == 0.5
        assert detail["metrics"][1]["auto_source"] == "TEACHING_COMPLETION"
        assert detail["metrics"][1]["evidence"] == {"source": "TEACHING_COMPLETION"}

    def test_get_my_record(self):
        svc = KPIRecordService()
        db_404 = MagicMock()
        db_404.query.return_value = _mock_query(first_val=None)
        with pytest.raises(HTTPException) as exc:
            svc.get_my_record(db_404, uuid4(), uuid4())
        assert exc.value.status_code == 404

        rec = SimpleNamespace(id=uuid4())
        db_ok = MagicMock()
        db_ok.query.return_value = _mock_query(first_val=rec)
        with patch.object(svc, "get_record_detail", return_value={"id": rec.id}) as mock_det:
            out = svc.get_my_record(db_ok, uuid4(), uuid4())
        assert out == {"id": rec.id}
        mock_det.assert_called_once()

    def test_update_metrics_all_branches(self):
        svc = KPIRecordService()

        # 404
        db_404 = MagicMock()
        db_404.query.return_value = _mock_query(first_val=None)
        with pytest.raises(HTTPException) as e404:
            svc.update_metrics(db_404, uuid4(), UpdateMetricsRequest(metrics=[]))
        assert e404.value.status_code == 404

        # 400 when APPROVED
        rec_app = SimpleNamespace(id=uuid4(), period_id=uuid4(), approval_status=ApprovalStatus.APPROVED)
        db_app = MagicMock()
        db_app.query.return_value = _mock_query(first_val=rec_app)
        with pytest.raises(HTTPException) as e400:
            svc.update_metrics(db_app, rec_app.id, UpdateMetricsRequest(metrics=[]))
        assert e400.value.status_code == 400

        # Unknown metric_code -> 400
        rec_rej = SimpleNamespace(
            id=uuid4(),
            period_id=uuid4(),
            approval_status=ApprovalStatus.REJECTED,
            rejection_note="Old note",
        )
        m_manual = SimpleNamespace(id=uuid4(), metric_code="B1", auto_source=None)
        m_auto = SimpleNamespace(id=uuid4(), metric_code="C2", auto_source="ATTENDANCE_RATE")
        r_manual = SimpleNamespace(id=uuid4(), metric_id=m_manual.id, actual_value=0, data_source=DataSource.MANUAL)
        r_auto = SimpleNamespace(
            id=uuid4(),
            metric_id=m_auto.id,
            actual_value=0,
            data_source=DataSource.AUTO_SYNC,
            override_reason=None,
        )
        open_period = SimpleNamespace(id=rec_rej.period_id, is_active=True)

        db_unknown = MagicMock()
        db_unknown.query.side_effect = [
            _mock_query(first_val=rec_rej),
            _mock_query(first_val=open_period),
            _mock_query(all_val=[r_manual]),
            _mock_query(first_val=m_manual),
        ]
        with pytest.raises(HTTPException) as e_unk:
            svc.update_metrics(
                db_unknown,
                rec_rej.id,
                UpdateMetricsRequest(metrics=[MetricActualValueInput(metric_code="NOPE", actual_value=1.0)]),
            )
        assert e_unk.value.status_code == 400

        # Happy path: updates manual + auto (explicit reason) + REJECTED -> DRAFT
        db_ok = MagicMock()
        db_ok.query.side_effect = [
            _mock_query(first_val=rec_rej),
            _mock_query(first_val=open_period),
            _mock_query(all_val=[r_manual, r_auto]),
            _mock_query(first_val=m_manual),
            _mock_query(first_val=m_auto),
        ]
        actor = uuid4()
        with patch("app.services.kpi.record_service.audit_service.log") as mock_audit, \
             patch("app.services.kpi.record_service.kpi_calculation_service.calculate_record", return_value=rec_rej) as mock_calc:
            out = svc.update_metrics(
                db_ok,
                rec_rej.id,
                UpdateMetricsRequest(
                    metrics=[
                        MetricActualValueInput(metric_code="B1", actual_value=0.8),
                        MetricActualValueInput(
                            metric_code="C2", actual_value=0.9, override_reason="   "
                        ),
                    ]
                ),
                actor_id=actor,
            )
        assert out is rec_rej
        assert r_manual.actual_value == 0.8
        assert r_auto.actual_value == 0.9
        assert r_auto.data_source == DataSource.MANUAL
        assert r_auto.override_reason == "Điều chỉnh thủ công bởi quản trị viên"
        assert rec_rej.approval_status == ApprovalStatus.DRAFT
        assert rec_rej.rejection_note is None
        mock_audit.assert_called_once()
        mock_calc.assert_called_once()

    def test_update_teaching_hours(self):
        svc = KPIRecordService()

        db_404 = MagicMock()
        db_404.query.return_value = _mock_query(first_val=None)
        with pytest.raises(HTTPException) as e404:
            svc.update_teaching_hours(db_404, uuid4(), 10.0)
        assert e404.value.status_code == 404

        rec_app = SimpleNamespace(id=uuid4(), period_id=uuid4(), approval_status=ApprovalStatus.APPROVED)
        db_app = MagicMock()
        db_app.query.return_value = _mock_query(first_val=rec_app)
        with pytest.raises(HTTPException) as e400:
            svc.update_teaching_hours(db_app, rec_app.id, 10.0)
        assert e400.value.status_code == 400

        rec = SimpleNamespace(
            id=uuid4(), period_id=uuid4(), approval_status=ApprovalStatus.DRAFT, teaching_hours=5.0
        )
        db_ok = MagicMock()
        db_ok.query.side_effect = [
            _mock_query(first_val=rec),
            _mock_query(first_val=SimpleNamespace(is_active=True)),
        ]
        with patch("app.services.kpi.record_service.kpi_calculation_service.recalculate_bonus", return_value=rec) as mock_rb:
            out = svc.update_teaching_hours(db_ok, rec.id, 24.5)
        assert out is rec
        assert rec.teaching_hours == 24.5
        mock_rb.assert_called_once_with(db_ok, rec.id)

    def test_submit_approve_reject_and_approval_log(self):
        svc = KPIRecordService()
        actor = uuid4()

        # Submit: 404 & invalid status
        db_404 = MagicMock()
        db_404.query.return_value = _mock_query(first_val=None)
        with pytest.raises(HTTPException):
            svc.submit_record(db_404, uuid4(), actor)

        rec = SimpleNamespace(
            id=uuid4(),
            approval_status=ApprovalStatus.SUBMITTED,
            submitted_at=None,
            approved_by=None,
            approved_at=None,
            rejection_note="x",
            total_score=Decimal("0.9"),
            bonus_amount=Decimal("2000000"),
        )
        db_bad = MagicMock()
        db_bad.query.return_value = _mock_query(first_val=rec)
        with pytest.raises(HTTPException):
            svc.submit_record(db_bad, rec.id, actor)

        # Submit happy path
        rec.approval_status = ApprovalStatus.DRAFT
        db_sub = MagicMock()
        db_sub.query.return_value = _mock_query(first_val=rec)
        with patch("app.services.kpi.record_service.kpi_calculation_service.calculate_record"), \
             patch("app.services.kpi.record_service.audit_service.log") as mock_audit:
            svc.submit_record(db_sub, rec.id, actor)
        assert rec.approval_status == ApprovalStatus.SUBMITTED
        assert rec.rejection_note is None
        mock_audit.assert_called_once()

        # Approve: 404 & wrong status & happy path
        with pytest.raises(HTTPException):
            svc.approve_record(db_404, uuid4(), actor)

        rec.approval_status = ApprovalStatus.DRAFT
        with pytest.raises(HTTPException):
            svc.approve_record(db_sub, rec.id, actor)

        rec.approval_status = ApprovalStatus.SUBMITTED
        with patch("app.services.kpi.record_service.audit_service.log") as mock_audit_app:
            svc.approve_record(db_sub, rec.id, actor)
        assert rec.approval_status == ApprovalStatus.APPROVED
        assert rec.approved_by == actor
        mock_audit_app.assert_called_once()

        # Reject: 404 & wrong status & happy path
        with pytest.raises(HTTPException):
            svc.reject_record(db_404, uuid4(), actor, "Missing proof")

        rec.approval_status = ApprovalStatus.DRAFT
        with pytest.raises(HTTPException):
            svc.reject_record(db_sub, rec.id, actor, "Missing proof")

        rec.approval_status = ApprovalStatus.SUBMITTED
        with patch("app.services.kpi.record_service.audit_service.log") as mock_audit_rej:
            svc.reject_record(db_sub, rec.id, actor, "Missing proof")
        assert rec.approval_status == ApprovalStatus.REJECTED
        assert rec.rejection_note == "Missing proof"
        mock_audit_rej.assert_called_once()

        # Approval log: 404 & happy path
        with pytest.raises(HTTPException):
            svc.get_approval_log(db_404, uuid4())

        log_entry = SimpleNamespace(id=uuid4(), action=ApprovalAction.SUBMIT)
        db_log = MagicMock()
        db_log.query.side_effect = [
            _mock_query(first_val=rec),
            _mock_query(all_val=[log_entry]),
        ]
        assert svc.get_approval_log(db_log, rec.id) == [log_entry]


# ============================================================================
# 2. KPITemplateService
# ============================================================================


class TestKPITemplateService:
    def test_list_get_and_metrics(self):
        svc = KPITemplateService()
        tpl = SimpleNamespace(id=uuid4(), metrics=[SimpleNamespace(metric_code="A1")])

        db = MagicMock()
        db.query.return_value = _mock_query(all_val=[tpl], first_val=tpl)
        assert svc.list_templates(db) == [tpl]
        assert svc.get_template(db, tpl.id) is tpl
        assert svc.get_metrics(db, tpl.id) == tpl.metrics

        db_404 = MagicMock()
        db_404.query.return_value = _mock_query(first_val=None)
        with pytest.raises(HTTPException) as exc:
            svc.get_template(db_404, uuid4())
        assert exc.value.status_code == 404

    def test_create_template(self):
        svc = KPITemplateService()
        payload = KPITemplateCreate(
            name="Standard GV",
            contract_type=ContractType.FULL_TIME,
            max_bonus_amount=5000000,
            bonus_type=BonusType.FIXED_PER_PERIOD,
            metrics=[
                KPITemplateMetricCreate(
                    metric_code="A", metric_name="Group A", is_group_header=True
                ),
                KPITemplateMetricCreate(
                    metric_code="A1",
                    metric_name="Completion",
                    unit=MetricUnit.PERCENT,
                    weight=0.6,
                    auto_source="TEACHING_COMPLETION",
                    sort_order=2,
                ),
                KPITemplateMetricCreate(
                    metric_code="A2",
                    metric_name="Satisfaction",
                    unit=MetricUnit.SCORE,
                    weight=0.4,
                    auto_source="STUDENT_SATISFACTION",
                ),
            ],
        )
        added = []
        db = MagicMock()
        db.add.side_effect = lambda obj: added.append(obj)
        db.flush.side_effect = lambda: setattr(added[0], "id", uuid4())

        tpl = svc.create_template(db, payload, created_by=uuid4())
        assert isinstance(tpl, KPITemplate)
        metrics = [o for o in added if isinstance(o, KPITemplateMetric)]
        assert len(metrics) == 3
        assert metrics[1].sort_order == 2
        assert metrics[2].sort_order == 2  # idx fallback
        assert metrics[2].auto_source == "STUDENT_SATISFACTION"

    def test_update_template_metadata_invalid_weights_and_full_diff(self):
        svc = KPITemplateService()
        kept_id = uuid4()
        removed_id = uuid4()
        kept = SimpleNamespace(
            id=kept_id,
            metric_code="A1",
            metric_name="Old",
            is_group_header=False,
            unit=MetricUnit.PERCENT,
            target_min=0.5,
            target_max=1.0,
            weight=0.5,
            group_weight=None,
            auto_source=None,
            sort_order=0,
            description=None,
        )
        removed = SimpleNamespace(id=removed_id, metric_code="B1")
        tpl = SimpleNamespace(
            id=uuid4(),
            name="Old Name",
            max_bonus_amount=1000000,
            bonus_type=BonusType.FIXED_PER_PERIOD,
            effective_from=None,
            description=None,
            is_active=True,
            version=1,
            metrics=[kept, removed],
        )

        # Invalid weight sum -> 400
        db_bad = MagicMock()
        db_bad.query.return_value = _mock_query(first_val=tpl)
        with pytest.raises(HTTPException) as exc:
            svc.update_template(
                db_bad,
                tpl.id,
                KPITemplateUpdate(
                    metrics=[
                        KPITemplateMetricUpdate(
                            id=kept_id, metric_code="A1", metric_name="X", weight=0.4
                        )
                    ]
                ),
            )
        assert exc.value.status_code == 400

        # Valid metadata + metrics update (delete removed, update kept, create new)
        db_ok = MagicMock()
        db_ok.query.side_effect = [
            _mock_query(first_val=tpl),
            _mock_query(first_val=kept),
        ]
        updated = svc.update_template(
            db_ok,
            tpl.id,
            KPITemplateUpdate(
                name="New Name",
                max_bonus_amount=3000000,
                bonus_type=BonusType.PER_HOUR,
                effective_from=date(2026, 12, 1),
                description="Updated desc",
                is_active=False,
                metrics=[
                    KPITemplateMetricUpdate(
                        id=kept_id,
                        metric_code="A1",
                        metric_name="Updated",
                        weight=0.6,
                        auto_source="ATTENDANCE_RATE",
                        sort_order=3,
                    ),
                    KPITemplateMetricUpdate(
                        metric_code="C1",
                        metric_name="Brand New",
                        weight=0.4,
                        auto_source="GRADING_SLA",
                    ),
                ],
            ),
        )
        assert updated.name == "New Name"
        assert updated.max_bonus_amount == 3000000
        assert updated.bonus_type == BonusType.PER_HOUR
        assert updated.effective_from == date(2026, 12, 1)
        assert updated.description == "Updated desc"
        assert updated.is_active is False
        assert updated.version == 2
        assert kept.metric_name == "Updated"
        assert kept.auto_source == "ATTENDANCE_RATE"
        assert kept.sort_order == 3
        db_ok.delete.assert_called_once_with(removed)
        new_adds = [c.args[0] for c in db_ok.add.call_args_list]
        assert any(isinstance(o, KPITemplateMetric) and o.metric_code == "C1" for o in new_adds)


# ============================================================================
# 3. SupportCalcService
# ============================================================================


class TestSupportCalcService:
    def _payload(self):
        return SupportCalcRequest(
            class_name="IELTS 6.5",
            class_size=20,
            max_score=10.0,
            avg_threshold=6.0,
            above_avg_count=8,
            high_threshold=8.5,
            above_high_count=4,
        )

    def test_calculate_rates(self):
        svc = SupportCalcService()
        res = svc.calculate_rates(self._payload())
        assert res["rate_above_avg"] == 0.6
        assert res["rate_above_high"] == 0.2
        assert res["breakdown"] == {
            "total_students": 20,
            "above_avg_only": 8,
            "above_high": 4,
            "below_avg": 8,
        }

    def test_save_and_apply_and_get_entries(self):
        svc = SupportCalcService()
        payload = self._payload()

        db_404 = MagicMock()
        db_404.query.return_value = _mock_query(first_val=None)
        with pytest.raises(HTTPException) as e404:
            svc.save_and_apply(db_404, uuid4(), payload)
        assert e404.value.status_code == 404

        rec_app = SimpleNamespace(id=uuid4(), period_id=uuid4(), approval_status=ApprovalStatus.APPROVED)
        db_app = MagicMock()
        db_app.query.return_value = _mock_query(first_val=rec_app)
        with pytest.raises(HTTPException) as e400:
            svc.save_and_apply(db_app, rec_app.id, payload)
        assert e400.value.status_code == 400

        rec = SimpleNamespace(id=uuid4(), period_id=uuid4(), approval_status=ApprovalStatus.DRAFT)
        r_a1 = SimpleNamespace(metric_id=uuid4(), actual_value=None, data_source=None, support_calc_id=None)
        r_a2 = SimpleNamespace(metric_id=uuid4(), actual_value=None, data_source=None, support_calc_id=None)
        r_miss = SimpleNamespace(metric_id=uuid4(), actual_value=None, data_source=None, support_calc_id=None)
        m_a1 = SimpleNamespace(id=r_a1.metric_id, metric_code="A1")
        m_a2 = SimpleNamespace(id=r_a2.metric_id, metric_code="A2")

        entry_id = uuid4()
        db_ok = MagicMock()
        db_ok.query.side_effect = [
            _mock_query(first_val=rec),
            _mock_query(first_val=SimpleNamespace(is_active=True)),
            _mock_query(all_val=[r_a1, r_a2, r_miss]),
            _mock_query(first_val=m_a1),
            _mock_query(first_val=m_a2),
            _mock_query(first_val=None),
        ]
        db_ok.flush.side_effect = lambda: [
            setattr(c.args[0], "id", entry_id)
            for c in db_ok.add.call_args_list
            if isinstance(c.args[0], SupportCalcEntry)
        ]

        with patch("app.services.kpi.calculation_service.kpi_calculation_service.calculate_record") as mock_calc:
            out = svc.save_and_apply(db_ok, rec.id, payload)

        assert out["entry_id"] == entry_id
        assert r_a1.actual_value == 0.6
        assert r_a1.data_source == DataSource.CALCULATED
        assert r_a2.actual_value == 0.2
        assert r_a2.support_calc_id == entry_id
        mock_calc.assert_called_once_with(db_ok, rec.id)

        db_entries = MagicMock()
        fake_entry = SimpleNamespace(id=entry_id)
        db_entries.query.return_value = _mock_query(all_val=[fake_entry])
        assert svc.get_calc_entries(db_entries, rec.id) == [fake_entry]


# ============================================================================
# 4. AttendanceService — stats, alerts, cert eligibility, config & P2 branches
# ============================================================================


class TestAttendanceStatsAndConfig:
    def test_get_session_attendance_sheet_and_update_notes(self):
        svc = AttendanceService()
        session = SimpleNamespace(id=uuid4(), class_id=uuid4())
        row1 = SimpleNamespace(
            student_id=uuid4(),
            first_name="An",
            last_name="Le",
            avatar_url=None,
            status=AttendanceStatus.LATE,
            late_minutes=10,
            notes="Traffic",
            check_in_time=datetime.now(timezone.utc),
        )
        row2 = SimpleNamespace(
            student_id=uuid4(),
            first_name="Binh",
            last_name="Vo",
            avatar_url="/a.png",
            status=None,
            late_minutes=None,
            notes=None,
            check_in_time=None,
        )
        db_sheet = MagicMock()
        db_sheet.query.side_effect = [
            _mock_query(first_val=session),
            _mock_query(all_val=[row1, row2]),
        ]
        sheet = svc.get_session_attendance_sheet(db_sheet, session.id)
        assert len(sheet) == 2
        assert sheet[0].status == AttendanceStatus.LATE
        assert sheet[1].status == AttendanceStatus.PRESENT
        assert sheet[1].late_minutes == 0

        existing = SimpleNamespace(notes="old", marked_by=None)
        marker = uuid4()
        db_notes = MagicMock()
        db_notes.query.side_effect = [
            _mock_query(first_val=session),
            _mock_query(first_val=existing),
            _mock_query(first_val=None),
        ]
        res = svc.update_attendance_notes(
            db_notes,
            session.id,
            BatchNoteUpdateRequest(
                items=[
                    AttendanceNoteUpdate(student_id=row1.student_id, notes="Updated"),
                    AttendanceNoteUpdate(student_id=row2.student_id, notes="Ignored"),
                ]
            ),
            marker_id=marker,
        )
        assert res["updated_count"] == 1
        assert existing.notes == "Updated"
        assert existing.marked_by == marker

    def test_count_and_rate_helpers(self):
        svc = AttendanceService()
        db = MagicMock()
        db.query.return_value = _mock_query(
            all_val=[
                SimpleNamespace(status=AttendanceStatus.PRESENT, cnt=6),
                SimpleNamespace(status=AttendanceStatus.LATE, cnt=2),
                SimpleNamespace(status=AttendanceStatus.ABSENT, cnt=2),
                SimpleNamespace(status=AttendanceStatus.EXCUSED, cnt=2),
            ]
        )
        counts = svc._count_by_status(db, uuid4(), uuid4())
        assert svc.calculate_stats_rate(counts) == 80.0
        assert svc.calculate_certificate_rate(counts) == 83.33

        empty = {
            AttendanceStatus.PRESENT: 0,
            AttendanceStatus.LATE: 0,
            AttendanceStatus.ABSENT: 0,
            AttendanceStatus.EXCUSED: 0,
        }
        assert svc.calculate_stats_rate(empty) == 100.0
        assert svc.calculate_certificate_rate(empty) == 100.0

    def test_student_and_class_attendance_stats(self):
        svc = AttendanceService()
        class_id = uuid4()
        user = SimpleNamespace(id=uuid4(), first_name="Lan", last_name="Nguyen")
        cfg = {"min_rate_percent": 80.0, "alert_absence_count": 3}

        db_stu = MagicMock()
        db_stu.query.side_effect = [
            _mock_query(scalar_val=10),
            _mock_query(all_val=[(SimpleNamespace(), user)]),
        ]
        with patch.object(svc, "_get_config", return_value=cfg), \
             patch.object(svc, "_count_by_status", return_value={
                 AttendanceStatus.PRESENT: 6,
                 AttendanceStatus.LATE: 2,
                 AttendanceStatus.ABSENT: 2,
                 AttendanceStatus.EXCUSED: 0,
             }):
            stats = svc.get_student_attendance_stats(db_stu, class_id)
        assert len(stats) == 1
        assert stats[0].attendance_rate == 80.0
        assert stats[0].is_certificate_eligible is True

        # Class stats: 404
        db_404 = MagicMock()
        db_404.query.return_value = _mock_query(first_val=None)
        with pytest.raises(APIException) as exc:
            svc.get_class_attendance_stats(db_404, class_id)
        assert exc.value.code == "CLASS_NOT_FOUND"

        # Class stats: below threshold
        clazz = SimpleNamespace(id=class_id, name="IELTS B")
        db_cls = MagicMock()
        db_cls.query.side_effect = [
            _mock_query(first_val=clazz),
            _mock_query(scalar_val=10),
            _mock_query(all_val=[(user.id,)]),
        ]
        with patch.object(svc, "_get_config", return_value=cfg), \
             patch.object(svc, "_count_by_status", return_value={
                 AttendanceStatus.PRESENT: 3,
                 AttendanceStatus.LATE: 0,
                 AttendanceStatus.ABSENT: 7,
                 AttendanceStatus.EXCUSED: 0,
             }):
            cls_stats = svc.get_class_attendance_stats(db_cls, class_id)
        assert cls_stats.students_below_threshold == 1
        assert cls_stats.average_attendance_rate == 30.0

    def test_absent_alerts_and_certificate_eligibility_and_enrollment_update(self):
        svc = AttendanceService()
        sid = uuid4()
        cid = uuid4()
        cfg = {"min_rate_percent": 80.0, "alert_absence_count": 3}

        alert_row = SimpleNamespace(
            student_id=sid,
            class_id=cid,
            absent_count=4,
            first_name="Minh",
            last_name="Do",
            class_name="TOEIC 550",
        )
        db_alerts = MagicMock()
        db_alerts.query.side_effect = [
            _mock_query(),  # subquery
            _mock_query(all_val=[alert_row]),
        ]
        with patch.object(svc, "_get_config", return_value=cfg), \
             patch.object(svc, "_count_by_status", return_value={
                 AttendanceStatus.PRESENT: 4,
                 AttendanceStatus.LATE: 0,
                 AttendanceStatus.ABSENT: 4,
                 AttendanceStatus.EXCUSED: 0,
             }):
            alerts = svc.get_absent_alerts(db_alerts, class_id=cid)
        assert len(alerts) == 1
        assert alerts[0].absent_count == 4
        assert alerts[0].attendance_rate == 50.0

        # Certificate eligibility: 404
        db_404 = MagicMock()
        db_404.query.return_value = _mock_query(first_val=None)
        with pytest.raises(APIException) as exc:
            svc.check_certificate_eligibility(db_404, uuid4())
        assert exc.value.code == "ENROLLMENT_NOT_FOUND"

        # Certificate eligibility: eligible & issued
        enroll = SimpleNamespace(id=uuid4(), student_id=sid, class_id=cid, final_grade=Decimal("8.5"))
        cert = SimpleNamespace(certificate_code="CERT-001", certificate_url="/certs/1.pdf")
        db_cert = MagicMock()
        db_cert.query.side_effect = [
            _mock_query(first_val=enroll),
            _mock_query(first_val=SimpleNamespace(first_name="Minh", last_name="Do")),
            _mock_query(first_val=SimpleNamespace(name="TOEIC 550")),
            _mock_query(first_val=cert),
        ]
        with patch.object(svc, "_get_config", return_value=cfg), \
             patch.object(svc, "_count_by_status", return_value={
                 AttendanceStatus.PRESENT: 9,
                 AttendanceStatus.LATE: 0,
                 AttendanceStatus.ABSENT: 1,
                 AttendanceStatus.EXCUSED: 0,
             }):
            elig = svc.check_certificate_eligibility(db_cert, enroll.id)
        assert elig.is_eligible is True
        assert elig.is_issued is True
        assert elig.certificate_code == "CERT-001"

        # Update enrollment attendance rate
        e1 = SimpleNamespace(student_id=sid, attendance_rate=0)
        db_upd = MagicMock()
        db_upd.query.return_value = _mock_query(all_val=[e1])
        with patch.object(svc, "_count_by_status", return_value={
            AttendanceStatus.PRESENT: 3,
            AttendanceStatus.LATE: 1,
            AttendanceStatus.ABSENT: 0,
            AttendanceStatus.EXCUSED: 0,
        }):
            cnt = svc.update_enrollment_attendance_rate(db_upd, cid)
        assert cnt == 1
        assert e1.attendance_rate == 100.0

    def test_attendance_config_get_and_update(self):
        svc = AttendanceService()
        db = MagicMock()
        with patch("app.services.academic.attendance_service.system_setting_service.get_setting_float", return_value=85.0), \
             patch("app.services.academic.attendance_service.system_setting_service.get_setting_int", side_effect=[10, 20, 4, 10, 20, 4]), \
             patch("app.services.academic.attendance_service.system_setting_service.set_setting") as mock_set:
            cfg = svc.get_attendance_config(db)
            assert cfg.min_rate_percent == 85.0
            svc.update_attendance_config(
                db, AttendanceConfigUpdate(min_rate_percent=90.0, alert_absence_count=2)
            )
        assert mock_set.call_count == 2

    def test_list_absence_requests_scopes_and_feedback_roles_and_new_override(self):
        svc = AttendanceService()
        cid = uuid4()
        stu = SimpleNamespace(id=uuid4(), role=UserRole.STUDENT, first_name="An", last_name="Le")
        teacher = SimpleNamespace(id=uuid4(), role=UserRole.TEACHER, first_name="T", last_name="GV")
        admin = SimpleNamespace(id=uuid4(), role=UserRole.CENTER_ADMIN, first_name="A", last_name="D")

        req_row = SimpleNamespace(
            id=uuid4(),
            student_id=stu.id,
            session_id=uuid4(),
            class_id=cid,
            reason="Sick",
            status=AbsenceRequestStatus.PENDING,
            reviewed_by=None,
            reviewed_at=None,
            review_note=None,
            created_at=datetime.now(timezone.utc),
        )
        # Teacher with no classes returns []
        db_empty = MagicMock()
        db_empty.query.side_effect = [_mock_query(), _mock_query(all_val=[])]
        assert svc.list_absence_requests(db_empty, teacher) == []

        # Teacher with classes + student + admin filters
        db_list = MagicMock()
        db_list.query.side_effect = [
            _mock_query(all_val=[req_row]),
            _mock_query(first_val=stu),
            _mock_query(first_val=SimpleNamespace(session_date=date.today(), start_time=time(8, 0), end_time=time(10, 0))),
            _mock_query(first_val=SimpleNamespace(name="IELTS")),
        ]
        res_stu = svc.list_absence_requests(
            db_list, stu, class_id=cid, status=AbsenceRequestStatus.PENDING
        )
        assert len(res_stu) == 1

        # Feedback summary: student & admin roles
        fb = SimpleNamespace(
            id=uuid4(), student_id=stu.id, rating=5, comment="Great", created_at=datetime.now(timezone.utc)
        )
        sess = SimpleNamespace(id=uuid4(), class_id=cid, session_date=date.today(), status=SessionStatus.COMPLETED)
        db_fb_stu = MagicMock()
        db_fb_stu.query.side_effect = [_mock_query(first_val=sess), _mock_query(all_val=[fb])]
        stu_sum = svc.get_session_feedback_summary(db_fb_stu, sess.id, stu)
        assert stu_sum.my_feedback["rating"] == 5
        assert stu_sum.comments == []

        db_fb_adm = MagicMock()
        db_fb_adm.query.side_effect = [
            _mock_query(first_val=sess),
            _mock_query(all_val=[fb]),
            _mock_query(first_val=stu),
        ]
        adm_sum = svc.get_session_feedback_summary(db_fb_adm, sess.id, admin)
        assert adm_sum.comments[0].student_name == "Le An"

        # admin_override_attendance creates new record when absent from DB
        db_ovr = MagicMock()
        db_ovr.query.side_effect = [
            _mock_query(first_val=sess),
            _mock_query(first_val=None),  # unlocked payroll
            _mock_query(first_val=None),  # no existing attendance record
        ]
        with patch("app.services.academic.attendance_service.audit_service.log") as mock_audit:
            out = svc.admin_override_attendance(
                db_ovr,
                sess.id,
                AdminAttendanceOverrideRequest(
                    student_id=stu.id, status=AttendanceStatus.PRESENT, reason="Check-in manual confirmation"
                ),
                admin_id=admin.id,
            )
        assert out["old_status"] is None
        assert out["new_status"] == "present"
        assert any(isinstance(c.args[0], AttendanceRecord) for c in db_ovr.add.call_args_list)
        mock_audit.assert_called_once()
