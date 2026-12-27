"""
KPI Calculation Engine — Lotus Scoring System (Zero-Manual-Gap P1)

Scoring rules:
- RULE-01: actual < target_min -> score = 0
- RULE-02: actual >= target_max -> score = weight (full)
- RULE-03: Between min and max -> linear interpolation
- RULE-04: For count/student units, min is effectively 0

Auto-metric synchronization:
- Any template metric with `auto_source` set is populated automatically from real DB tables.
- Admin manual overrides (`data_source == MANUAL` with explicit `override_reason`) and
  SupportCalc results (`data_source == CALCULATED`) are preserved unless `force_sync=True`.
"""

import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Dict, List, Optional
from uuid import UUID

from sqlalchemy.orm import Session

from app.models.audit_log import AuditAction
from app.models.kpi import (
    ApprovalStatus,
    BonusType,
    DataSource,
    KPIPeriod,
    KPIRecord,
    KPITemplate,
    MetricUnit,
)
from app.models.test import AttemptStatus, Test, TestAttempt
from app.models.user import User, UserRole
from app.services.kpi.auto_metrics import (
    _get_staff_class_ids,
    compute_auto_metric,
    compute_teaching_hours,
)
from app.services.system.audit_log_service import audit_service
from app.services.system.system_setting_service import system_setting_service

logger = logging.getLogger(__name__)


class KPICalculationService:
    """Stateless calculation engine for KPI scoring + auto-metric aggregation."""

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def calculate_record(
        self,
        db: Session,
        record_id: UUID,
        actor_id: Optional[UUID] = None,
        force_sync: bool = False,
    ) -> KPIRecord:
        """Auto-sync eligible metrics from DB, calculate scores, total_score, and bonus."""
        record = db.query(KPIRecord).filter(KPIRecord.id == record_id).first()
        if not record:
            raise ValueError(f"KPI record {record_id} not found")

        if record.approval_status == ApprovalStatus.APPROVED:
            raise ValueError("Không thể tính lại KPI đã được duyệt")

        template = db.query(KPITemplate).filter(KPITemplate.id == record.template_id).first()
        if not template:
            raise ValueError(f"Template {record.template_id} not found")

        period = db.query(KPIPeriod).filter(KPIPeriod.id == record.period_id).first()
        if period is not None and getattr(period, "is_active", True) is False:
            raise ValueError("Kỳ KPI đã đóng, không thể tính lại.")
        user = db.query(User).filter(User.id == record.staff_id).first()
        role = user.role if user else UserRole.TEACHER

        # 1. Auto-calculate teaching hours (regular + substitute; real hours for TA too)
        if period:
            hrs_info = compute_teaching_hours(
                db, record.staff_id, period.start_date, period.end_date, role
            )
            record.teaching_hours = hrs_info["total_hours"]
        else:
            record.teaching_hours = self._auto_calculate_teaching_hours(db, record)

        # 2. Auto-sync eligible metrics & calculate converted scores
        total_score = Decimal("0")
        for result in record.metric_results:
            metric = result.metric
            if metric.is_group_header:
                continue

            auto_source = getattr(metric, "auto_source", None)
            if auto_source and period:
                preserve_override = (
                    not force_sync
                    and result.actual_value is not None
                    and (
                        result.data_source == DataSource.CALCULATED
                        or (
                            result.data_source == DataSource.MANUAL
                            and bool(getattr(result, "override_reason", None))
                        )
                    )
                )
                if not preserve_override:
                    auto_val, evidence = compute_auto_metric(
                        db,
                        auto_source,
                        record.staff_id,
                        period.start_date,
                        period.end_date,
                        role,
                    )
                    if auto_val is not None:
                        result.actual_value = auto_val
                        result.data_source = DataSource.AUTO_SYNC
                        result.evidence = evidence
                        result.override_reason = None
                    elif force_sync or result.actual_value is None:
                        result.evidence = evidence

            if result.actual_value is not None:
                score = self.calculate_metric_score(
                    actual=Decimal(str(result.actual_value)),
                    target_min=Decimal(str(metric.target_min)) if metric.target_min is not None else Decimal("0"),
                    target_max=Decimal(str(metric.target_max)) if metric.target_max is not None else Decimal("1"),
                    weight=Decimal(str(metric.weight)) if metric.weight is not None else Decimal("0"),
                    unit=metric.unit,
                )
                result.converted_score = score
                total_score += score

                detail = (result.evidence or {}).get("detail") if isinstance(result.evidence, dict) else None
                below_min = (
                    metric.unit in (MetricUnit.PERCENT, MetricUnit.SCORE)
                    and metric.target_min is not None
                    and Decimal(str(result.actual_value)) < Decimal(str(metric.target_min))
                )
                if below_min and detail:
                    result.note = f"Dưới ngưỡng tối thiểu · {detail}"
                elif below_min:
                    result.note = "Dưới ngưỡng tối thiểu"
                else:
                    result.note = detail
            else:
                result.converted_score = None

        record.total_score = total_score.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)

        record.bonus_amount = self._calculate_bonus(
            total_score=record.total_score,
            template=template,
            teaching_hours=record.teaching_hours,
        )

        audit_service.log(
            db=db,
            action=AuditAction.UPDATE,
            table_name="kpi_records",
            record_id=record.id,
            user_id=actor_id,
            new_values={
                "event": "calculate_kpi",
                "force_sync": force_sync,
                "total_score": float(record.total_score),
                "bonus_amount": float(record.bonus_amount),
                "teaching_hours": float(record.teaching_hours or 0),
            },
        )

        db.commit()
        db.refresh(record)
        return record

    def bulk_calculate_period(
        self,
        db: Session,
        period_id: UUID,
        actor_id: Optional[UUID] = None,
        force_sync: bool = False,
    ) -> dict:
        """Calculate all draft/submitted records in a period."""
        records = db.query(KPIRecord).filter(
            KPIRecord.period_id == period_id,
            KPIRecord.approval_status.in_([ApprovalStatus.DRAFT, ApprovalStatus.SUBMITTED]),
        ).all()

        processed = 0
        errors = []
        for record in records:
            try:
                self.calculate_record(db, record.id, actor_id=actor_id, force_sync=force_sync)
                processed += 1
            except Exception as e:
                errors.append(f"Record {record.id}: {str(e)}")
                logger.error(f"KPI calc error - {errors[-1]}")

        audit_service.log(
            db=db,
            action=AuditAction.UPDATE,
            table_name="kpi_periods",
            record_id=period_id,
            user_id=actor_id,
            new_values={
                "event": "bulk_calculate_kpi",
                "force_sync": force_sync,
                "total": len(records),
                "processed": processed,
                "error_count": len(errors),
            },
        )
        db.commit()

        return {
            "total": len(records),
            "processed": processed,
            "errors": errors,
        }

    def recalculate_bonus(self, db: Session, record_id: UUID) -> KPIRecord:
        """Recalculate only the bonus amount (used after manual teaching_hours update)."""
        record = db.query(KPIRecord).filter(KPIRecord.id == record_id).first()
        if not record:
            raise ValueError(f"KPI record {record_id} not found")

        template = db.query(KPITemplate).filter(KPITemplate.id == record.template_id).first()
        if not template:
            raise ValueError(f"Template {record.template_id} not found")

        record.bonus_amount = self._calculate_bonus(
            total_score=record.total_score or Decimal("0"),
            template=template,
            teaching_hours=record.teaching_hours,
        )

        db.commit()
        db.refresh(record)
        return record

    # ------------------------------------------------------------------
    # Teacher Live Preview (READ-ONLY — zero DB writes!)
    # ------------------------------------------------------------------

    def get_live_preview(
        self,
        db: Session,
        staff_id: UUID,
        period_id: Optional[UUID] = None,
    ) -> dict:
        """Compute a real-time read-only KPI preview and actionable nudges for a teacher/TA."""
        period = (
            db.query(KPIPeriod).filter(KPIPeriod.id == period_id).first()
            if period_id
            else db.query(KPIPeriod)
            .filter(KPIPeriod.is_active == True)
            .order_by(KPIPeriod.start_date.desc())
            .first()
        )
        if not period:
            return {
                "period_id": None,
                "period_name": None,
                "teaching_hours": 0.0,
                "regular_hours": 0.0,
                "substitute_hours": 0.0,
                "estimated_total_score": None,
                "estimated_bonus_amount": None,
                "pending_grading_count": 0,
                "urgent_grading_count": 0,
                "avg_attendance_rate": None,
                "metrics": [],
                "nudges": [],
            }

        user = db.query(User).filter(User.id == staff_id).first()
        role = user.role if user else UserRole.TEACHER

        hrs_info = compute_teaching_hours(db, staff_id, period.start_date, period.end_date, role)

        record = (
            db.query(KPIRecord)
            .filter(KPIRecord.staff_id == staff_id, KPIRecord.period_id == period.id)
            .first()
        )
        template = (
            db.query(KPITemplate).filter(KPITemplate.id == record.template_id).first()
            if record
            else None
        )
        existing_results = {r.metric_id: r for r in (record.metric_results if record else [])}

        preview_metrics: List[dict] = []
        est_total = Decimal("0")
        has_any_scored = False
        avg_attendance_rate: Optional[float] = None
        nudges: List[dict] = []

        if template:
            for tm in template.metrics:
                if tm.is_group_header:
                    continue
                res_obj = existing_results.get(tm.id)
                auto_source = getattr(tm, "auto_source", None)
                actual_val: Optional[Decimal] = None
                evidence: Optional[dict] = None

                if auto_source:
                    actual_val, evidence = compute_auto_metric(
                        db, auto_source, staff_id, period.start_date, period.end_date, role
                    )
                    if auto_source == "ATTENDANCE_RATE" and actual_val is not None:
                        avg_attendance_rate = round(float(actual_val) * 100, 1)
                elif res_obj and res_obj.actual_value is not None:
                    actual_val = Decimal(str(res_obj.actual_value))
                    evidence = res_obj.evidence if isinstance(res_obj.evidence, dict) else None

                converted: Optional[Decimal] = None
                if actual_val is not None:
                    converted = self.calculate_metric_score(
                        actual=actual_val,
                        target_min=Decimal(str(tm.target_min)) if tm.target_min is not None else Decimal("0"),
                        target_max=Decimal(str(tm.target_max)) if tm.target_max is not None else Decimal("1"),
                        weight=Decimal(str(tm.weight)) if tm.weight is not None else Decimal("0"),
                        unit=tm.unit,
                    )
                    est_total += converted
                    has_any_scored = True

                preview_metrics.append({
                    "metric_code": tm.metric_code,
                    "metric_name": tm.metric_name,
                    "unit": tm.unit,
                    "auto_source": auto_source,
                    "actual_value": float(actual_val) if actual_val is not None else None,
                    "converted_score": float(converted) if converted is not None else None,
                    "weight": float(tm.weight) if tm.weight is not None else None,
                    "evidence": evidence,
                })

                # Generate targeted nudges for weak auto-metrics
                if auto_source == "ATTENDANCE_RATE" and actual_val is not None and float(actual_val) < 0.85:
                    nudges.append({
                        "severity": "warning",
                        "title": "Chuyên cần lớp phụ trách đang dưới 85%",
                        "detail": (evidence or {}).get("detail", "Hãy kiểm tra danh sách học viên vắng nhiều."),
                        "action_url": "/teacher/classes",
                    })
                elif auto_source == "LESSON_PREP_RATE" and actual_val is not None and float(actual_val) < 0.9:
                    nudges.append({
                        "severity": "info",
                        "title": "Cập nhật giáo án / học liệu để tối ưu KPI",
                        "detail": (evidence or {}).get("detail", "Bổ sung học liệu cho các buổi học trong kỳ."),
                        "action_url": "/teacher/classes",
                    })

        # Grading queue pending & urgent count
        sla_hours = system_setting_service.get_setting_int(db, "kpi.grading_sla_hours", 48)
        class_ids = _get_staff_class_ids(db, staff_id, role)
        test_filter = Test.created_by == staff_id
        if class_ids:
            test_filter = (Test.created_by == staff_id) | (Test.class_id.in_(class_ids))
        pending_attempts = (
            db.query(TestAttempt.submitted_at)
            .join(Test, Test.id == TestAttempt.test_id)
            .filter(
                TestAttempt.deleted_at.is_(None),
                Test.deleted_at.is_(None),
                test_filter,
                TestAttempt.status == AttemptStatus.SUBMITTED,
            )
            .all()
        )
        now_utc = datetime.now(timezone.utc)
        urgent_count = 0
        for (sub_at,) in pending_attempts:
            if not sub_at:
                continue
            if sub_at.tzinfo is None:
                sub_at = sub_at.replace(tzinfo=timezone.utc)
            if now_utc + timedelta(hours=12) >= sub_at + timedelta(hours=sla_hours):
                urgent_count += 1

        if urgent_count > 0:
            nudges.insert(0, {
                "severity": "urgent",
                "title": f"Có {urgent_count} bài chấm sắp/đã quá hạn SLA {sla_hours}h",
                "detail": "Hoàn tất chấm bài ngay để giữ điểm chỉ tiêu chấm bài đúng hạn.",
                "action_url": "/teacher/grading",
            })
        elif len(pending_attempts) > 0:
            nudges.append({
                "severity": "info",
                "title": f"Bạn còn {len(pending_attempts)} bài đang chờ chấm",
                "detail": f"Hoàn thành trong vòng {sla_hours}h kể từ lúc học viên nộp bài.",
                "action_url": "/teacher/grading",
            })

        est_bonus = (
            float(self._calculate_bonus(est_total, template, hrs_info["total_hours"]))
            if template and has_any_scored
            else None
        )

        return {
            "period_id": period.id,
            "period_name": period.name,
            "teaching_hours": float(hrs_info["total_hours"]),
            "regular_hours": float(hrs_info["regular_hours"]),
            "substitute_hours": float(hrs_info["substitute_hours"]),
            "estimated_total_score": float(est_total.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)) if has_any_scored else None,
            "estimated_bonus_amount": est_bonus,
            "pending_grading_count": len(pending_attempts),
            "urgent_grading_count": urgent_count,
            "avg_attendance_rate": avg_attendance_rate,
            "metrics": preview_metrics,
            "nudges": nudges,
        }

    # ------------------------------------------------------------------
    # Core Scoring Formula
    # ------------------------------------------------------------------

    @staticmethod
    def calculate_metric_score(
        actual: Decimal,
        target_min: Decimal,
        target_max: Decimal,
        weight: Decimal,
        unit: Optional[MetricUnit],
    ) -> Decimal:
        """
        Calculate converted score for a single metric.

        For % and score units:
          - actual < min -> 0
          - actual >= max -> weight
          - else -> weight * (actual - min) / (max - min)

        For count and student units:
          - actual <= 0 -> 0
          - actual >= max -> weight
          - else -> weight * actual / max
        """
        if weight <= 0:
            return Decimal("0")

        if unit in (MetricUnit.PERCENT, MetricUnit.SCORE):
            if actual < target_min:
                return Decimal("0")
            elif actual >= target_max:
                return weight
            else:
                denominator = target_max - target_min
                if denominator <= 0:
                    return weight
                return (weight * (actual - target_min) / denominator).quantize(
                    Decimal("0.0001"), rounding=ROUND_HALF_UP
                )

        elif unit in (MetricUnit.COUNT, MetricUnit.STUDENT):
            if actual <= 0:
                return Decimal("0")
            elif actual >= target_max:
                return weight
            else:
                if target_max <= 0:
                    return weight
                return (weight * actual / target_max).quantize(
                    Decimal("0.0001"), rounding=ROUND_HALF_UP
                )

        if actual < target_min:
            return Decimal("0")
        elif actual >= target_max:
            return weight
        else:
            denominator = target_max - target_min
            if denominator <= 0:
                return weight
            return (weight * (actual - target_min) / denominator).quantize(
                Decimal("0.0001"), rounding=ROUND_HALF_UP
            )

    # ------------------------------------------------------------------
    # Bonus Calculation
    # ------------------------------------------------------------------

    def _calculate_bonus(
        self,
        total_score: Decimal,
        template: KPITemplate,
        teaching_hours: Optional[Decimal],
    ) -> Decimal:
        """
        GV (FIXED_PER_PERIOD): bonus = max_bonus * total_score
        TA (PER_HOUR):         bonus = max_bonus_per_hour * teaching_hours * total_score
        """
        max_bonus = Decimal(str(template.max_bonus_amount))

        if template.bonus_type == BonusType.FIXED_PER_PERIOD:
            bonus = max_bonus * total_score
        elif template.bonus_type == BonusType.PER_HOUR:
            hours = Decimal(str(teaching_hours)) if teaching_hours else Decimal("0")
            bonus = max_bonus * hours * total_score
        else:
            bonus = Decimal("0")

        return bonus.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    # ------------------------------------------------------------------
    # Legacy fallback helper
    # ------------------------------------------------------------------

    def _auto_calculate_teaching_hours(self, db: Session, record: KPIRecord) -> Decimal:
        period = db.query(KPIPeriod).filter(KPIPeriod.id == record.period_id).first()
        if not period:
            return Decimal("0")
        user = db.query(User).filter(User.id == record.staff_id).first()
        role = user.role if user else UserRole.TEACHER
        info = compute_teaching_hours(db, record.staff_id, period.start_date, period.end_date, role)
        return info["total_hours"]


kpi_calculation_service = KPICalculationService()
