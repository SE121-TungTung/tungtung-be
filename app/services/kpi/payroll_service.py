import calendar
import json
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import List, Optional, Tuple
from uuid import UUID

from fastapi import BackgroundTasks, HTTPException
from sqlalchemy import case, extract, func
from sqlalchemy.orm import Session

from app.core.search import build_multi_token_ilike_filter
from app.models.audit_log import AuditAction
from app.models.kpi import (
    AdjustmentType,
    ApprovalStatus,
    ContractType,
    DisputeStatus,
    JobStatus,
    KPIPeriod,
    KPIRecord,
    KpiDispute,
    PayrollRun,
    Salary,
    SalaryAdjustment,
    SalaryStatus,
    TeacherPayrollConfig,
)
from app.models.session_attendance import ClassSession, SessionStatus
from app.models.user import User, UserRole
from app.schemas.kpi.kpi import (
    PayrollRunCreate,
    SalaryAdjustmentCreate,
    SalaryAdjustmentResponse,
    SalaryResponse,
    SystemPayrollDefaultsUpdate,
    TeacherPayrollConfigUpdate,
)
from app.services.system.audit_log_service import audit_service
from app.services.system.system_setting_service import system_setting_service


PAYROLL_DEFAULTS_SETTING_KEY = "salary.default_policy"
NATIVE_MULTIPLIER_SETTING_KEY = "salary.native_multiplier"

DEFAULT_PAYROLL_POLICY: dict[str, dict[str, float]] = {
    "full_time": {
        "base_salary": 12_000_000.0,
        "lesson_rate": 250_000.0,
        "max_kpi_bonus": 5_000_000.0,
        "fixed_allowance": 1_000_000.0,
    },
    "part_time": {
        "base_salary": 0.0,
        "lesson_rate": 200_000.0,
        "max_kpi_bonus": 2_500_000.0,
        "fixed_allowance": 0.0,
    },
    "native": {
        "base_salary": 20_000_000.0,
        "lesson_rate": 450_000.0,
        "max_kpi_bonus": 5_000_000.0,
        "fixed_allowance": 2_000_000.0,
    },
}


def derive_payroll_contract_type(user: Optional[User]) -> ContractType:
    """Derive canonical payroll ContractType from users.teacher_type / users.contract_type / role."""
    if user is None:
        return ContractType.PART_TIME

    t_type = (getattr(user, "teacher_type", None) or "").strip().lower()
    c_type = (getattr(user, "contract_type", None) or "").strip().lower()
    role = getattr(user, "role", None)

    if t_type == "native":
        return ContractType.NATIVE
    if c_type == "part_time":
        return ContractType.PART_TIME
    if c_type == "full_time":
        if role == UserRole.TA:
            return ContractType.PART_TIME
        return ContractType.FULL_TIME
    return ContractType.FULL_TIME if role == UserRole.TEACHER else ContractType.PART_TIME


def sync_user_columns_from_payroll_contract(
    user: User,
    payroll_contract: ContractType,
    base_salary: Decimal | float = 0,
) -> None:
    """Keep users.teacher_type and users.contract_type aligned with payroll contract type."""
    if payroll_contract == ContractType.NATIVE:
        user.teacher_type = "native"
        user.contract_type = "full_time" if float(base_salary or 0) > 0 else "part_time"
    elif payroll_contract == ContractType.FULL_TIME:
        user.teacher_type = "local"
        user.contract_type = "full_time"
    elif payroll_contract == ContractType.PART_TIME:
        user.teacher_type = "local"
        user.contract_type = "part_time"


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


class SalaryService:
    def _enrich_with_teacher_name(self, db: Session, salaries: list[Salary]) -> list[SalaryResponse]:
        """Attach teacher_name and adjustments to each salary record."""
        if not salaries:
            return []
        teacher_ids = list({s.teacher_id for s in salaries})
        salary_ids = [s.id for s in salaries]

        teachers = db.query(User.id, User.first_name, User.last_name).filter(User.id.in_(teacher_ids)).all()
        name_map = {t.id: f"{t.last_name} {t.first_name}".strip() for t in teachers}

        adjustments_rows = (
            db.query(SalaryAdjustment)
            .filter(SalaryAdjustment.salary_id.in_(salary_ids))
            .order_by(SalaryAdjustment.created_at.asc())
            .all()
        )
        adj_map: dict[UUID, list[SalaryAdjustmentResponse]] = {}
        for adj in adjustments_rows:
            adj_map.setdefault(adj.salary_id, []).append(SalaryAdjustmentResponse.model_validate(adj))

        dispute_counts_map: dict[UUID, int] = {}
        try:
            dispute_rows = (
                db.query(KpiDispute.salary_id, func.count(KpiDispute.id))
                .filter(
                    KpiDispute.salary_id.in_(salary_ids),
                    KpiDispute.status == DisputeStatus.PENDING,
                )
                .group_by(KpiDispute.salary_id)
                .all()
            )
            for row in dispute_rows:
                if row and row[0] is not None and isinstance(row[1], int):
                    dispute_counts_map[row[0]] = row[1]
        except Exception:
            dispute_counts_map = {}

        results: list[SalaryResponse] = []
        for s in salaries:
            data = SalaryResponse.model_validate(s)
            data.teacher_name = name_map.get(s.teacher_id)
            data.adjustments = adj_map.get(s.id, [])
            data.open_disputes_count = dispute_counts_map.get(s.id, 0)
            results.append(data)
        return results

    def get_salary(self, db: Session, salary_id: UUID, current_user: User) -> SalaryResponse:
        salary = db.query(Salary).filter(Salary.id == salary_id).first()
        if not salary:
            raise HTTPException(status_code=404, detail="Không tìm thấy phiếu lương")

        is_admin = current_user.role in (
            UserRole.OFFICE_ADMIN,
            UserRole.CENTER_ADMIN,
            UserRole.SYSTEM_ADMIN,
        )
        if salary.teacher_id != current_user.id and not is_admin:
            raise HTTPException(status_code=403, detail="Không có quyền xem phiếu lương này")

        return self._enrich_with_teacher_name(db, [salary])[0]

    def get_history(self, db: Session, teacher_id: UUID, period: str | None, page: int, limit: int) -> Tuple[list, int]:
        query = db.query(Salary).filter(Salary.teacher_id == teacher_id)
        if period:
            query = query.filter(Salary.period == period)

        total = query.count()
        salaries = query.order_by(Salary.period.desc()).offset((page - 1) * limit).limit(limit).all()
        return self._enrich_with_teacher_name(db, salaries), total

    @staticmethod
    def _build_filtered_salary_query(
        db: Session,
        period: Optional[str] = None,
        status: Optional[SalaryStatus] = None,
        contract_type: Optional[ContractType] = None,
        search: Optional[str] = None,
    ):
        query = db.query(Salary)
        if period:
            query = query.filter(Salary.period == period)
        if status:
            query = query.filter(Salary.status == status)
        if contract_type:
            query = query.filter(Salary.contract_type == contract_type)
        if search and search.strip():
            query = query.join(User, User.id == Salary.teacher_id)
            search_filter = build_multi_token_ilike_filter(
                search,
                [User.first_name, User.last_name, User.email, User.phone],
            )
            if search_filter is not None:
                query = query.filter(search_filter)
        return query

    def get_all(
        self,
        db: Session,
        period: str | None,
        page: int,
        limit: int,
        status: Optional[SalaryStatus] = None,
        contract_type: Optional[ContractType] = None,
        search: Optional[str] = None,
        sort_by: str = "period",
        sort_order: str = "desc",
    ) -> Tuple[list, int]:
        query = self._build_filtered_salary_query(
            db,
            period=period,
            status=status,
            contract_type=contract_type,
            search=search,
        )

        sort_map = {
            "period": Salary.period,
            "net_salary": Salary.net_salary,
            "kpi_bonus_calc": Salary.kpi_bonus_calc,
            "base_salary_calc": Salary.base_salary_calc,
            "status": Salary.status,
        }
        order_col = sort_map.get(sort_by or "period", Salary.period)
        if (sort_order or "desc").lower() == "asc":
            query = query.order_by(order_col.asc(), Salary.id.asc())
        else:
            query = query.order_by(order_col.desc(), Salary.id.asc())

        total = query.count()
        salaries = query.offset((page - 1) * limit).limit(limit).all()
        return self._enrich_with_teacher_name(db, salaries), total

    def get_summary(
        self,
        db: Session,
        period: Optional[str] = None,
        status: Optional[SalaryStatus] = None,
        contract_type: Optional[ContractType] = None,
        search: Optional[str] = None,
    ) -> dict:
        base_query = self._build_filtered_salary_query(
            db,
            period=period,
            status=status,
            contract_type=contract_type,
            search=search,
        )
        subq = base_query.with_entities(
            Salary.id.label("id"),
            Salary.status.label("status"),
            Salary.base_salary_calc.label("base_salary_calc"),
            Salary.kpi_bonus_calc.label("kpi_bonus_calc"),
            Salary.fixed_allowance.label("fixed_allowance"),
            Salary.total_adjustments.label("total_adjustments"),
            Salary.net_salary.label("net_salary"),
        ).subquery()

        row = db.query(
            func.count(subq.c.id).label("total_records"),
            func.coalesce(func.sum(case((subq.c.status == SalaryStatus.DRAFT, 1), else_=0)), 0).label("draft_count"),
            func.coalesce(func.sum(case((subq.c.status == SalaryStatus.APPROVED, 1), else_=0)), 0).label("approved_count"),
            func.coalesce(func.sum(case((subq.c.status == SalaryStatus.PAID, 1), else_=0)), 0).label("paid_count"),
            func.coalesce(func.sum(subq.c.base_salary_calc), 0).label("total_base_salary"),
            func.coalesce(func.sum(subq.c.kpi_bonus_calc), 0).label("total_kpi_bonus"),
            func.coalesce(func.sum(subq.c.fixed_allowance + subq.c.total_adjustments), 0).label("total_allowance_and_adjustments"),
            func.coalesce(func.sum(subq.c.net_salary), 0).label("total_net_salary"),
        ).one()

        open_disputes_count = (
            db.query(func.count(KpiDispute.id))
            .filter(
                KpiDispute.salary_id.in_(db.query(subq.c.id)),
                KpiDispute.status == DisputeStatus.PENDING,
            )
            .scalar()
            or 0
        )

        return {
            "total_records": int(row.total_records or 0),
            "draft_count": int(row.draft_count or 0),
            "approved_count": int(row.approved_count or 0),
            "paid_count": int(row.paid_count or 0),
            "open_disputes_count": int(open_disputes_count),
            "total_base_salary": float(row.total_base_salary or 0),
            "total_kpi_bonus": float(row.total_kpi_bonus or 0),
            "total_allowance_and_adjustments": float(row.total_allowance_and_adjustments or 0),
            "total_net_salary": float(row.total_net_salary or 0),
        }

    def approve(self, db: Session, salary_id: UUID, admin_id: UUID) -> SalaryResponse:
        salary = db.query(Salary).filter(Salary.id == salary_id).with_for_update().first()
        if not salary:
            raise HTTPException(status_code=404, detail="Không tìm thấy phiếu lương")

        if salary.status != SalaryStatus.DRAFT:
            raise HTTPException(status_code=400, detail="Chỉ có thể duyệt phiếu lương đang ở trạng thái DRAFT")

        salary.status = SalaryStatus.APPROVED
        salary.approved_by = admin_id
        salary.approved_at = _now_utc()

        audit_service.log(
            db=db,
            action=AuditAction.APPROVE,
            table_name="salaries",
            record_id=salary.id,
            user_id=admin_id,
            old_values={"status": "DRAFT"},
            new_values={
                "status": "APPROVED",
                "period": salary.period,
                "teacher_id": str(salary.teacher_id),
                "net_salary": float(salary.net_salary),
            },
        )

        db.commit()
        db.refresh(salary)
        return self._enrich_with_teacher_name(db, [salary])[0]

    def pay(self, db: Session, salary_id: UUID, admin_id: UUID) -> SalaryResponse:
        salary = db.query(Salary).filter(Salary.id == salary_id).with_for_update().first()
        if not salary:
            raise HTTPException(status_code=404, detail="Không tìm thấy phiếu lương")

        if salary.status != SalaryStatus.APPROVED:
            raise HTTPException(
                status_code=400,
                detail="Chỉ có thể thanh toán phiếu lương đang ở trạng thái APPROVED",
            )

        teacher = db.query(User).filter(User.id == salary.teacher_id).with_for_update().first()
        if not teacher:
            raise HTTPException(status_code=404, detail="Không tìm thấy tài khoản giáo viên")

        teacher.wallet_balance += salary.net_salary

        from app.models.finance import TransactionType, WalletRefType, WalletTransaction, WalletTxStatus

        tx = WalletTransaction(
            user_id=salary.teacher_id,
            type=TransactionType.CREDIT,
            amount=salary.net_salary,
            balance_after=teacher.wallet_balance,
            reference_type=WalletRefType.SALARY,
            reference_id=salary.id,
            status=WalletTxStatus.APPROVED,
            created_by=admin_id,
            note=f"Thanh toán lương kỳ {salary.period}",
        )
        db.add(tx)

        salary.status = SalaryStatus.PAID

        audit_service.log(
            db=db,
            action=AuditAction.PAY,
            table_name="salaries",
            record_id=salary.id,
            user_id=admin_id,
            old_values={"status": "APPROVED"},
            new_values={
                "status": "PAID",
                "period": salary.period,
                "teacher_id": str(salary.teacher_id),
                "net_salary": float(salary.net_salary),
                "wallet_balance_after": float(teacher.wallet_balance),
            },
        )

        db.commit()
        db.refresh(salary)
        return self._enrich_with_teacher_name(db, [salary])[0]

    def add_adjustment(
        self,
        db: Session,
        salary_id: UUID,
        payload: SalaryAdjustmentCreate,
        admin_id: UUID,
    ) -> SalaryAdjustment:
        salary = db.query(Salary).filter(Salary.id == salary_id).with_for_update().first()
        if not salary:
            raise HTTPException(status_code=404, detail="Không tìm thấy phiếu lương")

        if salary.status != SalaryStatus.DRAFT:
            raise HTTPException(status_code=400, detail="Không thể điều chỉnh phiếu lương đã chốt/duyệt")

        old_net = float(salary.net_salary)
        amount_to_apply = payload.amount
        if payload.adjustment_type == AdjustmentType.DEDUCTION:
            amount_to_apply = -amount_to_apply

        salary.total_adjustments += Decimal(str(amount_to_apply))
        salary.net_salary += Decimal(str(amount_to_apply))

        adjustment = SalaryAdjustment(
            salary_id=salary_id,
            adjustment_type=payload.adjustment_type,
            amount=payload.amount,
            reason=payload.reason,
            created_by=admin_id,
        )
        db.add(adjustment)
        db.flush()

        audit_service.log(
            db=db,
            action=AuditAction.CREATE,
            table_name="salary_adjustments",
            record_id=adjustment.id,
            user_id=admin_id,
            old_values={"net_salary": old_net},
            new_values={
                "salary_id": str(salary_id),
                "type": payload.adjustment_type.value,
                "amount": float(payload.amount),
                "reason": payload.reason,
                "net_salary": float(salary.net_salary),
            },
        )

        db.commit()
        db.refresh(adjustment)
        return adjustment

    def confirm_salary(self, db: Session, salary_id: UUID, teacher_id: UUID) -> SalaryResponse:
        """Teacher confirms receipt/accuracy of an APPROVED or PAID payslip."""
        salary = db.query(Salary).filter(Salary.id == salary_id).with_for_update().first()
        if not salary:
            raise HTTPException(status_code=404, detail="Không tìm thấy phiếu lương")
        if salary.teacher_id != teacher_id:
            raise HTTPException(status_code=403, detail="Bạn chỉ có thể xác nhận phiếu lương của chính mình")
        if salary.status not in (SalaryStatus.APPROVED, SalaryStatus.PAID):
            raise HTTPException(
                status_code=400,
                detail="Chỉ có thể xác nhận phiếu lương đã được duyệt (APPROVED) hoặc thanh toán (PAID)",
            )

        salary.teacher_confirmed_at = _now_utc()
        audit_service.log(
            db=db,
            action=AuditAction.APPROVE,
            table_name="salaries",
            record_id=salary.id,
            user_id=teacher_id,
            new_values={
                "event": "teacher_confirm",
                "teacher_confirmed_at": salary.teacher_confirmed_at.isoformat(),
                "period": salary.period,
            },
        )
        db.commit()
        db.refresh(salary)
        return self._enrich_with_teacher_name(db, [salary])[0]

    def create_salary_dispute(
        self, db: Session, salary_id: UUID, teacher_id: UUID, reason: str
    ) -> KpiDispute:
        """Teacher submits a dispute against an APPROVED or PAID payslip."""
        salary = db.query(Salary).filter(Salary.id == salary_id).first()
        if not salary:
            raise HTTPException(status_code=404, detail="Không tìm thấy phiếu lương")
        if salary.teacher_id != teacher_id:
            raise HTTPException(status_code=403, detail="Bạn chỉ có thể khiếu nại phiếu lương của chính mình")
        if salary.status not in (SalaryStatus.APPROVED, SalaryStatus.PAID):
            raise HTTPException(
                status_code=400,
                detail="Chỉ có thể khiếu nại phiếu lương đã được duyệt (APPROVED) hoặc thanh toán (PAID)",
            )

        existing = (
            db.query(KpiDispute)
            .filter(
                KpiDispute.salary_id == salary.id,
                KpiDispute.teacher_id == teacher_id,
                KpiDispute.status == DisputeStatus.PENDING,
            )
            .first()
        )
        if existing and getattr(existing, "status", None) == DisputeStatus.PENDING:
            raise HTTPException(status_code=409, detail="Đã có khiếu nại đang chờ xử lý cho phiếu lương này")

        dispute = KpiDispute(
            kpi_record_id=None,
            salary_id=salary.id,
            dispute_type="SALARY",
            teacher_id=teacher_id,
            reason=reason.strip(),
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
                "dispute_type": "SALARY",
                "salary_id": str(salary.id),
                "period": salary.period,
                "reason": dispute.reason,
            },
        )
        db.commit()
        db.refresh(dispute)

        try:
            from app.models.notification import NotificationPriority, NotificationType
            from app.models.user import UserStatus
            from app.schemas.system.notification import NotificationCreate
            from app.services.system.notification_service import notification_service

            teacher = db.query(User).filter(User.id == teacher_id).first()
            teacher_name = f"{teacher.last_name} {teacher.first_name}".strip() if teacher else "Giáo viên"
            admins = db.query(User).filter(
                User.role.in_([UserRole.CENTER_ADMIN, UserRole.SYSTEM_ADMIN]),
                User.status == UserStatus.ACTIVE,
            ).all()
            for admin in admins:
                notification_service.send_notification_sync(
                    db,
                    NotificationCreate(
                        user_id=admin.id,
                        title="Khiếu nại phiếu lương mới",
                        content=f"Giáo viên {teacher_name} khiếu nại phiếu lương kỳ {salary.period}: {dispute.reason}",
                        notification_type=NotificationType.SYSTEM_ALERT,
                        priority=NotificationPriority.HIGH,
                        action_url="/admin/kpi/disputes",
                        channels=["in_app"],
                    ),
                )
        except Exception:
            pass

        return dispute


class TeacherPayrollConfigService:
    def get_system_defaults(self, db: Session) -> dict:
        """Read center-wide default payroll tiers from system_settings merged over safe fallbacks."""
        merged = {
            tier: dict(vals) for tier, vals in DEFAULT_PAYROLL_POLICY.items()
        }
        raw_json = system_setting_service.get_setting(db, PAYROLL_DEFAULTS_SETTING_KEY)
        if raw_json:
            try:
                parsed = json.loads(raw_json)
                if isinstance(parsed, dict):
                    for tier in ("full_time", "part_time", "native"):
                        tier_data = parsed.get(tier)
                        if isinstance(tier_data, dict):
                            for field in ("base_salary", "lesson_rate", "max_kpi_bonus", "fixed_allowance"):
                                if tier_data.get(field) is not None:
                                    merged[tier][field] = max(0.0, float(tier_data[field]))
            except (ValueError, TypeError):
                pass

        native_multiplier = float(
            system_setting_service.get_setting_float(db, NATIVE_MULTIPLIER_SETTING_KEY, 1.0)
        )
        if native_multiplier <= 0:
            native_multiplier = 1.0

        return {
            "full_time": merged["full_time"],
            "part_time": merged["part_time"],
            "native": merged["native"],
            "native_multiplier": native_multiplier,
        }

    def update_system_defaults(
        self,
        db: Session,
        payload: SystemPayrollDefaultsUpdate,
        actor_id: Optional[UUID] = None,
    ) -> dict:
        old_defaults = self.get_system_defaults(db)
        policy_data = {
            "full_time": payload.full_time.model_dump(),
            "part_time": payload.part_time.model_dump(),
            "native": payload.native.model_dump(),
        }
        system_setting_service.set_setting(
            db,
            PAYROLL_DEFAULTS_SETTING_KEY,
            json.dumps(policy_data),
            description="Khung lương & phụ cấp mặc định theo bậc hợp đồng (full_time / part_time / native)",
        )
        system_setting_service.set_setting(
            db,
            NATIVE_MULTIPLIER_SETTING_KEY,
            str(payload.native_multiplier),
            description="Hệ số nhân lương cho giáo viên bản ngữ (NATIVE)",
        )
        audit_service.log(
            db=db,
            action=AuditAction.UPDATE,
            table_name="system_settings",
            record_id=None,
            user_id=actor_id,
            old_values=old_defaults,
            new_values={**policy_data, "native_multiplier": payload.native_multiplier},
        )
        db.commit()
        return self.get_system_defaults(db)

    def resolve_effective_config(
        self,
        db: Session,
        teacher_id: UUID,
        user: Optional[User] = None,
        explicit_cfg: Optional[TeacherPayrollConfig] = None,
        defaults: Optional[dict] = None,
    ) -> dict:
        """Resolve effective payroll config: explicit per-teacher override else system default tier."""
        if user is None:
            user = db.query(User).filter(User.id == teacher_id).first()
        if explicit_cfg is None:
            explicit_cfg = (
                db.query(TeacherPayrollConfig)
                .filter(TeacherPayrollConfig.teacher_id == teacher_id)
                .first()
            )
        if explicit_cfg is not None:
            return {
                "teacher_id": teacher_id,
                "contract_type": explicit_cfg.contract_type,
                "base_salary": Decimal(str(explicit_cfg.base_salary or 0)),
                "lesson_rate": Decimal(str(explicit_cfg.lesson_rate or 0)),
                "max_kpi_bonus": Decimal(str(explicit_cfg.max_kpi_bonus or 0)),
                "fixed_allowance": Decimal(str(explicit_cfg.fixed_allowance or 0)),
                "updated_at": explicit_cfg.updated_at,
                "is_custom": True,
                "user_teacher_type": getattr(user, "teacher_type", None),
                "user_contract_type": getattr(user, "contract_type", None),
            }

        if defaults is None:
            defaults = self.get_system_defaults(db)
        derived_contract = derive_payroll_contract_type(user)
        tier = defaults.get(derived_contract.value.lower(), DEFAULT_PAYROLL_POLICY["part_time"])
        return {
            "teacher_id": teacher_id,
            "contract_type": derived_contract,
            "base_salary": Decimal(str(tier.get("base_salary", 0))),
            "lesson_rate": Decimal(str(tier.get("lesson_rate", 0))),
            "max_kpi_bonus": Decimal(str(tier.get("max_kpi_bonus", 0))),
            "fixed_allowance": Decimal(str(tier.get("fixed_allowance", 0))),
            "updated_at": None,
            "is_custom": False,
            "user_teacher_type": getattr(user, "teacher_type", None),
            "user_contract_type": getattr(user, "contract_type", None),
        }

    def get_config(self, db: Session, teacher_id: UUID) -> dict:
        user = db.query(User).filter(User.id == teacher_id, User.deleted_at.is_(None)).first()
        if not user:
            raise HTTPException(status_code=404, detail="Không tìm thấy nhân sự này")
        return self.resolve_effective_config(db, teacher_id, user=user)

    def update_config(
        self,
        db: Session,
        teacher_id: UUID,
        payload: TeacherPayrollConfigUpdate,
        actor_id: Optional[UUID] = None,
    ) -> dict:
        config = db.query(TeacherPayrollConfig).filter(
            TeacherPayrollConfig.teacher_id == teacher_id
        ).first()

        is_create = config is None
        old_values = None
        if config:
            old_values = {
                "contract_type": config.contract_type.value,
                "base_salary": float(config.base_salary or 0),
                "lesson_rate": float(config.lesson_rate or 0),
                "max_kpi_bonus": float(config.max_kpi_bonus or 0),
                "fixed_allowance": float(config.fixed_allowance or 0),
            }
            config.contract_type = payload.contract_type
            config.base_salary = payload.base_salary
            config.lesson_rate = payload.lesson_rate
            config.max_kpi_bonus = payload.max_kpi_bonus
            config.fixed_allowance = payload.fixed_allowance
            config.updated_at = _now_utc()
        else:
            config = TeacherPayrollConfig(
                teacher_id=teacher_id,
                contract_type=payload.contract_type,
                base_salary=payload.base_salary,
                lesson_rate=payload.lesson_rate,
                max_kpi_bonus=payload.max_kpi_bonus,
                fixed_allowance=payload.fixed_allowance,
                updated_at=_now_utc(),
            )
            db.add(config)

        # Two-way sync back to users.teacher_type & users.contract_type
        user = db.query(User).filter(User.id == teacher_id).first()
        if user:
            sync_user_columns_from_payroll_contract(
                user, payload.contract_type, payload.base_salary
            )

        audit_service.log(
            db=db,
            action=AuditAction.CREATE if is_create else AuditAction.UPDATE,
            table_name="teacher_payroll_configs",
            record_id=teacher_id,
            user_id=actor_id,
            old_values=old_values,
            new_values={
                "contract_type": payload.contract_type.value,
                "base_salary": float(payload.base_salary),
                "lesson_rate": float(payload.lesson_rate),
                "max_kpi_bonus": float(payload.max_kpi_bonus),
                "fixed_allowance": float(payload.fixed_allowance),
            },
        )

        db.commit()
        db.refresh(config)
        return self.resolve_effective_config(
            db, teacher_id, user=user, explicit_cfg=config
        )

    def reset_to_default(
        self,
        db: Session,
        teacher_id: UUID,
        actor_id: Optional[UUID] = None,
    ) -> dict:
        """Delete custom override so the staff member inherits center-wide system defaults again."""
        config = db.query(TeacherPayrollConfig).filter(
            TeacherPayrollConfig.teacher_id == teacher_id
        ).first()
        if config:
            old_values = {
                "contract_type": config.contract_type.value,
                "base_salary": float(config.base_salary or 0),
                "lesson_rate": float(config.lesson_rate or 0),
                "max_kpi_bonus": float(config.max_kpi_bonus or 0),
                "fixed_allowance": float(config.fixed_allowance or 0),
            }
            db.delete(config)
            audit_service.log(
                db=db,
                action=AuditAction.DELETE,
                table_name="teacher_payroll_configs",
                record_id=teacher_id,
                user_id=actor_id,
                old_values=old_values,
                new_values={"reverted_to": "system_default"},
            )
            db.commit()

        user = db.query(User).filter(User.id == teacher_id).first()
        return self.resolve_effective_config(
            db, teacher_id, user=user, explicit_cfg=None
        )


class PayrollRunService:
    @staticmethod
    def _find_kpi_period_for_month(db: Session, year: int, month: int) -> Optional[KPIPeriod]:
        """Find KPIPeriod whose date range overlaps [year-month-01, year-month-last_day]."""
        last_day = calendar.monthrange(year, month)[1]
        month_start = date(year, month, 1)
        month_end = date(year, month, last_day)
        return (
            db.query(KPIPeriod)
            .filter(
                KPIPeriod.start_date <= month_end,
                KPIPeriod.end_date >= month_start,
            )
            .order_by(KPIPeriod.start_date.desc())
            .first()
        )

    def precheck_run(self, db: Session, period: str) -> dict:
        """Validate readiness before running payroll for a YYYY-MM period."""
        year, month = int(period[:4]), int(period[5:7])
        kpi_period = self._find_kpi_period_for_month(db, year, month)
        warnings: List[str] = []

        if not kpi_period:
            warnings.append(f"Không tìm thấy kỳ KPI nào phủ tháng {period}.")
            return {
                "period": period,
                "kpi_period_id": None,
                "kpi_period_name": None,
                "approved_kpi_count": 0,
                "unapproved_kpi_count": 0,
                "pending_disputes_count": 0,
                "missing_payroll_config_count": 0,
                "ready_to_pay_count": 0,
                "warnings": warnings,
                "unapproved_kpi_items": [],
                "missing_payroll_config_users": [],
                "pending_disputes": [],
                "can_run": False,
            }

        records = db.query(KPIRecord).filter(KPIRecord.period_id == kpi_period.id).all()
        approved_records = [r for r in records if r.approval_status == ApprovalStatus.APPROVED]
        unapproved_records = [r for r in records if r.approval_status != ApprovalStatus.APPROVED]

        record_ids = [r.id for r in records]
        pending_dispute_rows = []
        if record_ids:
            pending_dispute_rows = (
                db.query(KpiDispute)
                .filter(
                    KpiDispute.kpi_record_id.in_(record_ids),
                    KpiDispute.status == DisputeStatus.PENDING,
                )
                .order_by(KpiDispute.created_at.desc())
                .all()
            )
        pending_disputes_count = len(pending_dispute_rows)

        approved_staff_ids = list(dict.fromkeys(r.staff_id for r in approved_records))
        cfg_map: dict[UUID, TeacherPayrollConfig] = {}
        if approved_staff_ids:
            cfg_rows = (
                db.query(TeacherPayrollConfig)
                .filter(TeacherPayrollConfig.teacher_id.in_(approved_staff_ids))
                .all()
            )
            cfg_map = {row.teacher_id: row for row in cfg_rows}

        # Batch-load all referenced users in a single query
        all_user_ids = list(
            dict.fromkeys(
                approved_staff_ids
                + [r.staff_id for r in unapproved_records]
                + [d.teacher_id for d in pending_dispute_rows]
            )
        )
        users_by_id: dict[UUID, User] = {}
        if all_user_ids:
            for u in db.query(User).filter(User.id.in_(all_user_ids)).all():
                users_by_id[u.id] = u

        defaults = teacher_payroll_config_service.get_system_defaults(db)
        missing_staff_ids: list[UUID] = []
        custom_config_count = 0
        default_config_count = 0
        for sid in approved_staff_ids:
            explicit = cfg_map.get(sid)
            eff = teacher_payroll_config_service.resolve_effective_config(
                db,
                sid,
                user=users_by_id.get(sid),
                explicit_cfg=explicit,
                defaults=defaults,
            )
            if eff["is_custom"]:
                custom_config_count += 1
            else:
                default_config_count += 1
            ct = eff["contract_type"]
            has_comp = (
                (ct == ContractType.FULL_TIME and eff["base_salary"] > 0)
                or (ct == ContractType.PART_TIME and eff["lesson_rate"] > 0)
                or (ct == ContractType.NATIVE and (eff["base_salary"] > 0 or eff["lesson_rate"] > 0))
            )
            if not has_comp:
                missing_staff_ids.append(sid)

        missing_config_count = len(missing_staff_ids)
        ready_to_pay_count = max(0, len(approved_records) - missing_config_count)

        def _user_role_str(u: Optional[User]) -> str:
            if not u or u.role is None:
                return "teacher"
            return u.role.value if hasattr(u.role, "value") else str(u.role)

        def _user_full_name(u: Optional[User], fallback_id: UUID) -> str:
            if not u:
                return str(fallback_id)
            return f"{u.first_name or ''} {u.last_name or ''}".strip() or u.email or str(fallback_id)

        status_priority = {
            ApprovalStatus.SUBMITTED: 0,
            ApprovalStatus.REJECTED: 1,
            ApprovalStatus.DRAFT: 2,
        }
        unapproved_kpi_items = []
        for r in unapproved_records:
            u = users_by_id.get(r.staff_id)
            unapproved_kpi_items.append({
                "record_id": r.id,
                "staff_id": r.staff_id,
                "staff_name": _user_full_name(u, r.staff_id),
                "staff_email": u.email if u else "",
                "staff_role": _user_role_str(u),
                "approval_status": r.approval_status,
                "total_score": float(r.total_score) if r.total_score is not None else None,
            })
        unapproved_kpi_items.sort(
            key=lambda item: (
                status_priority.get(item["approval_status"], 9),
                item["staff_name"].lower(),
            )
        )

        missing_payroll_config_users = []
        for sid in missing_staff_ids:
            u = users_by_id.get(sid)
            missing_payroll_config_users.append({
                "user_id": sid,
                "first_name": (u.first_name or "") if u else "",
                "last_name": (u.last_name or "") if u else "",
                "full_name": _user_full_name(u, sid),
                "email": u.email if u else "",
                "role": _user_role_str(u),
            })
        missing_payroll_config_users.sort(key=lambda item: item["full_name"].lower())

        pending_disputes = []
        for d in pending_dispute_rows:
            u = users_by_id.get(d.teacher_id)
            pending_disputes.append({
                "dispute_id": d.id,
                "kpi_record_id": d.kpi_record_id,
                "teacher_id": d.teacher_id,
                "teacher_name": _user_full_name(u, d.teacher_id),
                "reason": d.reason,
            })

        if len(approved_records) == 0:
            warnings.append("Chưa có bản ghi KPI nào được duyệt (APPROVED) trong kỳ này.")
        elif ready_to_pay_count == 0:
            warnings.append("Tất cả nhân sự đã duyệt KPI đều có mức lương/đơn giá bằng 0 nên chưa thể xuất phiếu lương.")
        if len(unapproved_records) > 0:
            warnings.append(f"Còn {len(unapproved_records)} bản ghi KPI chưa duyệt (sẽ bị bỏ qua khi chạy lương).")
        if pending_disputes_count > 0:
            warnings.append(f"Còn {pending_disputes_count} khiếu nại KPI đang chờ xử lý (PENDING).")
        if missing_config_count > 0:
            warnings.append(f"Có {missing_config_count} nhân sự đã duyệt KPI nhưng chưa có mức lương/đơn giá hợp lệ.")

        return {
            "period": period,
            "kpi_period_id": kpi_period.id,
            "kpi_period_name": kpi_period.name,
            "approved_kpi_count": len(approved_records),
            "unapproved_kpi_count": len(unapproved_records),
            "pending_disputes_count": pending_disputes_count,
            "missing_payroll_config_count": missing_config_count,
            "custom_config_count": custom_config_count,
            "default_config_count": default_config_count,
            "ready_to_pay_count": ready_to_pay_count,
            "warnings": warnings,
            "unapproved_kpi_items": unapproved_kpi_items,
            "missing_payroll_config_users": missing_payroll_config_users,
            "pending_disputes": pending_disputes,
            "can_run": ready_to_pay_count > 0,
        }

    def create_run(
        self,
        db: Session,
        payload: PayrollRunCreate,
        bg_tasks: BackgroundTasks,
        actor_id: Optional[UUID] = None,
    ) -> PayrollRun:
        existing = db.query(PayrollRun).filter(PayrollRun.period == payload.period).first()
        if existing and existing.status in [JobStatus.PENDING, JobStatus.PROCESSING]:
            raise HTTPException(status_code=409, detail="Tiến trình tính lương đang chạy")

        if not existing:
            run = PayrollRun(period=payload.period, status=JobStatus.PENDING)
            db.add(run)
        else:
            run = existing
            run.status = JobStatus.PENDING
            run.error_log = None

        db.flush()

        audit_service.log(
            db=db,
            action=AuditAction.CREATE,
            table_name="payroll_runs",
            record_id=run.id,
            user_id=actor_id,
            new_values={"period": payload.period, "status": JobStatus.PENDING.value},
        )

        db.commit()
        db.refresh(run)

        bg_tasks.add_task(self._process_payroll, run.id, payload.period, actor_id)
        return run

    def get_run(self, db: Session, run_id: UUID) -> PayrollRun:
        run = db.query(PayrollRun).filter(PayrollRun.id == run_id).first()
        if not run:
            raise HTTPException(status_code=404, detail="Không tìm thấy tiến trình tính lương")
        return run

    def list_runs(self, db: Session) -> list[PayrollRun]:
        return db.query(PayrollRun).order_by(PayrollRun.created_at.desc()).all()

    def _process_payroll(self, run_id: UUID, period: str, actor_id: Optional[UUID] = None):
        """
        Process payroll using KPIRecord (Lotus KPI system).

        The `period` param is a string like "2026-04".
        We find a KPIPeriod whose date range overlaps that month,
        then use approved KPIRecords from that period.
        """
        from app.core.database import SessionLocal

        db = SessionLocal()
        try:
            run = db.query(PayrollRun).filter(PayrollRun.id == run_id).first()
            if not run:
                return

            run.status = JobStatus.PROCESSING
            db.commit()

            year, month = int(period[:4]), int(period[5:7])
            kpi_period = self._find_kpi_period_for_month(db, year, month)

            if not kpi_period:
                run.status = JobStatus.FAILED
                run.error_log = f"Không tìm thấy kỳ KPI cho period {period}"
                run.finished_at = _now_utc()
                db.commit()
                return

            kpi_records = (
                db.query(KPIRecord)
                .filter(
                    KPIRecord.period_id == kpi_period.id,
                    KPIRecord.approval_status == ApprovalStatus.APPROVED,
                )
                .all()
            )

            processed = 0
            errors = []
            defaults = teacher_payroll_config_service.get_system_defaults(db)
            native_mult = Decimal(str(defaults.get("native_multiplier", 1.0)))

            for kpi in kpi_records:
                try:
                    explicit_cfg = db.query(TeacherPayrollConfig).filter(
                        TeacherPayrollConfig.teacher_id == kpi.staff_id
                    ).first()
                    teacher_user = db.query(User).filter(User.id == kpi.staff_id).first()
                    eff = teacher_payroll_config_service.resolve_effective_config(
                        db,
                        kpi.staff_id,
                        user=teacher_user,
                        explicit_cfg=explicit_cfg,
                        defaults=defaults,
                    )
                    cfg_contract = eff["contract_type"]
                    cfg_base = eff["base_salary"]
                    cfg_rate = eff["lesson_rate"]
                    cfg_allowance = eff["fixed_allowance"]

                    salary = db.query(Salary).filter(
                        Salary.teacher_id == kpi.staff_id,
                        Salary.period == period,
                    ).first()

                    # Separate monthly regular hours vs monthly substitute sessions to prevent double-pay
                    monthly_regular_sessions = (
                        db.query(ClassSession)
                        .filter(
                            ClassSession.status == SessionStatus.COMPLETED,
                            ClassSession.deleted_at.is_(None),
                            ClassSession.teacher_id == kpi.staff_id,
                            ClassSession.substitute_teacher_id.is_(None),
                            extract("year", ClassSession.session_date) == year,
                            extract("month", ClassSession.session_date) == month,
                        )
                        .all()
                    )
                    sub_sessions_count = (
                        db.query(ClassSession)
                        .filter(
                            ClassSession.status == SessionStatus.COMPLETED,
                            ClassSession.deleted_at.is_(None),
                            ClassSession.substitute_teacher_id == kpi.staff_id,
                            extract("year", ClassSession.session_date) == year,
                            extract("month", ClassSession.session_date) == month,
                        )
                        .count()
                    )

                    from app.services.kpi.auto_metrics import _duration_hours

                    monthly_regular_hours = Decimal("0")
                    for sess in monthly_regular_sessions:
                        if getattr(sess, "start_time", None) and getattr(sess, "end_time", None):
                            monthly_regular_hours += _duration_hours(sess.start_time, sess.end_time)

                    # Fallback to kpi.teaching_hours only if no monthly ClassSession rows exist
                    if monthly_regular_hours > 0 or sub_sessions_count > 0:
                        hours_or_lessons = monthly_regular_hours
                    else:
                        hours_or_lessons = Decimal(str(kpi.teaching_hours or 0))

                    if cfg_contract == ContractType.FULL_TIME:
                        base_calc = cfg_base
                    elif cfg_contract == ContractType.NATIVE:
                        if cfg_base > 0:
                            base_calc = cfg_base * native_mult
                        else:
                            base_calc = hours_or_lessons * cfg_rate * native_mult
                    elif cfg_contract == ContractType.PART_TIME:
                        base_calc = hours_or_lessons * cfg_rate
                    else:
                        base_calc = Decimal("0")

                    already_paid = db.query(Salary).filter(
                        Salary.teacher_id == kpi.staff_id,
                        Salary.bonus_from_kpi_period_id == kpi_period.id,
                        Salary.kpi_bonus_calc > 0,
                        Salary.period != period,
                    ).first()

                    kpi_bonus = Decimal("0") if already_paid else (kpi.bonus_amount or Decimal("0"))
                    sub_pay = Decimal(sub_sessions_count) * cfg_rate

                    should_add_sub_adj = False
                    if not salary:
                        salary = Salary(
                            teacher_id=kpi.staff_id,
                            period=period,
                            contract_type=cfg_contract,
                            lesson_count=int(kpi.teaching_hours or 0),
                            base_salary_calc=base_calc,
                            kpi_bonus_calc=kpi_bonus,
                            fixed_allowance=cfg_allowance,
                            total_adjustments=sub_pay,
                            net_salary=base_calc + kpi_bonus + cfg_allowance + sub_pay,
                            status=SalaryStatus.DRAFT,
                            bonus_from_kpi_period_id=kpi_period.id if kpi_bonus > 0 else None,
                        )
                        db.add(salary)
                        db.flush()
                        should_add_sub_adj = True
                    elif salary.status == SalaryStatus.DRAFT:
                        db.query(SalaryAdjustment).filter(
                            SalaryAdjustment.salary_id == salary.id,
                            SalaryAdjustment.reason.like("Dạy thế:%"),
                        ).delete(synchronize_session=False)
                        db.flush()

                        other_adjustments_sum = db.query(
                            func.coalesce(
                                func.sum(
                                    case(
                                        (
                                            SalaryAdjustment.adjustment_type == AdjustmentType.ALLOWANCE,
                                            SalaryAdjustment.amount,
                                        ),
                                        else_=-SalaryAdjustment.amount,
                                    )
                                ),
                                0,
                            )
                        ).filter(
                            SalaryAdjustment.salary_id == salary.id,
                            ~SalaryAdjustment.reason.like("Dạy thế:%"),
                        ).scalar()

                        salary.contract_type = cfg_contract
                        salary.lesson_count = int(kpi.teaching_hours or 0)
                        salary.base_salary_calc = base_calc
                        salary.kpi_bonus_calc = kpi_bonus
                        salary.fixed_allowance = cfg_allowance
                        salary.bonus_from_kpi_period_id = (
                            kpi_period.id if kpi_bonus > 0 else salary.bonus_from_kpi_period_id
                        )
                        salary.total_adjustments = Decimal(str(other_adjustments_sum)) + sub_pay
                        salary.net_salary = (
                            base_calc + kpi_bonus + cfg_allowance + salary.total_adjustments
                        )
                        db.flush()
                        should_add_sub_adj = True

                    # Only insert automatic sub-pay adjustment for newly created or DRAFT salaries
                    if should_add_sub_adj and sub_pay > 0:
                        created_by_id = actor_id
                        if not created_by_id:
                            admin_user = db.query(User).filter(User.role == UserRole.CENTER_ADMIN).first()
                            created_by_id = admin_user.id if admin_user else kpi.staff_id
                        adj = SalaryAdjustment(
                            salary_id=salary.id,
                            adjustment_type=AdjustmentType.ALLOWANCE,
                            amount=sub_pay,
                            reason=f"Dạy thế: {sub_sessions_count} buổi",
                            created_by=created_by_id,
                        )
                        db.add(adj)
                        db.flush()

                    processed += 1
                except Exception as e:
                    errors.append(f"Lỗi tính lương GV {kpi.staff_id}: {str(e)}")

            run.status = JobStatus.COMPLETED
            run.total_processed = processed
            run.finished_at = _now_utc()
            if errors:
                run.error_log = "\n".join(errors)

            audit_service.log(
                db=db,
                action=AuditAction.UPDATE,
                table_name="payroll_runs",
                record_id=run.id,
                user_id=actor_id,
                new_values={
                    "period": period,
                    "status": JobStatus.COMPLETED.value,
                    "total_processed": processed,
                    "error_count": len(errors),
                },
            )

            db.commit()

        except Exception as e:
            run = db.query(PayrollRun).filter(PayrollRun.id == run_id).first()
            if run:
                run.status = JobStatus.FAILED
                run.error_log = str(e)
                run.finished_at = _now_utc()
                db.commit()
        finally:
            db.close()


salary_service = SalaryService()
teacher_payroll_config_service = TeacherPayrollConfigService()
payroll_run_service = PayrollRunService()
