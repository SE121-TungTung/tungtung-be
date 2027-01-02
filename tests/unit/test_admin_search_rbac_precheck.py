"""Unit tests for multi-token full-name search, hierarchical user RBAC, payroll contract sync, defaults, precheck, and salary summary."""

from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql

from app.core.exceptions import APIException
from app.core.search import build_multi_token_ilike_filter
from app.models.kpi import ApprovalStatus, ContractType, DisputeStatus, SalaryStatus
from app.models.user import User, UserRole
from app.services.kpi.payroll_service import (
    DEFAULT_PAYROLL_POLICY,
    derive_payroll_contract_type,
    payroll_run_service,
    salary_service,
    sync_user_columns_from_payroll_contract,
    teacher_payroll_config_service,
)
from app.services.system.user_service import user_service


def _compile_sql(expr):
    return expr.compile(dialect=postgresql.dialect())


class TestMultiTokenSearch:
    def test_empty_or_whitespace_returns_none(self):
        cols = [User.first_name, User.last_name, User.email, User.phone]
        assert build_multi_token_ilike_filter(None, cols) is None
        assert build_multi_token_ilike_filter("", cols) is None
        assert build_multi_token_ilike_filter("   \t  ", cols) is None

    def test_full_name_matches_all_tokens_regardless_of_order(self):
        cols = [User.first_name, User.last_name, User.email, User.phone]

        expr_fl = build_multi_token_ilike_filter("Nam Trần Đức", cols)
        compiled_fl = _compile_sql(expr_fl)
        sql_fl = str(compiled_fl)
        params_fl = set(compiled_fl.params.values())
        assert " AND " in sql_fl
        for token in ("Nam", "Trần", "Đức"):
            assert f"%{token}%" in params_fl
        assert "users.first_name" in sql_fl
        assert "users.last_name" in sql_fl
        assert "users.phone" in sql_fl

        expr_lf = build_multi_token_ilike_filter("  Trần   Đức   Nam  ", cols)
        params_lf = set(_compile_sql(expr_lf).params.values())
        for token in ("Trần", "Đức", "Nam"):
            assert f"%{token}%" in params_lf


class TestUserManagementRBACHierarchy:
    @staticmethod
    def _actor(role: UserRole):
        return SimpleNamespace(id=uuid4(), role=role)

    def test_center_admin_can_manage_lower_roles_but_not_admin_peers_or_system_admin(self):
        ca = self._actor(UserRole.CENTER_ADMIN)
        for allowed_role in (
            UserRole.OFFICE_ADMIN,
            UserRole.TEACHER,
            UserRole.TA,
            UserRole.STUDENT,
            UserRole.GUEST,
            UserRole.GUEST_STUDENT,
        ):
            user_service.assert_can_manage_user(ca, allowed_role, target_user_id=uuid4(), action="update")
            user_service.assert_can_manage_user(ca, allowed_role, action="create")
            user_service.assert_can_manage_user(ca, allowed_role, target_user_id=uuid4(), action="delete")

        user_service.assert_can_manage_user(ca, UserRole.CENTER_ADMIN, target_user_id=ca.id, action="update")
        with pytest.raises(APIException) as exc:
            user_service.assert_can_manage_user(ca, UserRole.CENTER_ADMIN, target_user_id=ca.id, action="delete")
        assert exc.value.status_code == 400

        for blocked_role in (UserRole.SYSTEM_ADMIN, UserRole.CENTER_ADMIN):
            with pytest.raises(APIException) as exc:
                user_service.assert_can_manage_user(ca, blocked_role, target_user_id=uuid4(), action="update")
            assert exc.value.status_code == 403
            with pytest.raises(APIException) as exc:
                user_service.assert_can_manage_user(ca, blocked_role, action="create")
            assert exc.value.status_code == 403

    def test_office_admin_can_create_and_update_non_admin_but_not_delete_or_manage_admins(self):
        oa = self._actor(UserRole.OFFICE_ADMIN)
        for allowed_role in (UserRole.STUDENT, UserRole.TEACHER, UserRole.TA):
            user_service.assert_can_manage_user(oa, allowed_role, action="create")
            user_service.assert_can_manage_user(oa, allowed_role, target_user_id=uuid4(), action="update")
            with pytest.raises(APIException) as exc:
                user_service.assert_can_manage_user(oa, allowed_role, target_user_id=uuid4(), action="delete")
            assert exc.value.status_code == 403

        for blocked_role in (UserRole.OFFICE_ADMIN, UserRole.CENTER_ADMIN, UserRole.SYSTEM_ADMIN):
            with pytest.raises(APIException) as exc:
                user_service.assert_can_manage_user(oa, blocked_role, target_user_id=uuid4(), action="update")
            assert exc.value.status_code == 403

    def test_system_admin_can_manage_all_except_self_delete(self):
        sa = self._actor(UserRole.SYSTEM_ADMIN)
        user_service.assert_can_manage_user(sa, UserRole.CENTER_ADMIN, target_user_id=uuid4(), action="delete")
        user_service.assert_can_manage_user(sa, UserRole.SYSTEM_ADMIN, target_user_id=uuid4(), action="update")
        with pytest.raises(APIException) as exc:
            user_service.assert_can_manage_user(sa, UserRole.SYSTEM_ADMIN, target_user_id=sa.id, action="delete")
        assert exc.value.status_code == 400


class TestContractSyncAndPayrollDefaults:
    def test_derive_and_sync_two_way_contract_type(self):
        u_ft = SimpleNamespace(role=UserRole.TEACHER, teacher_type="local", contract_type="full_time")
        assert derive_payroll_contract_type(u_ft) == ContractType.FULL_TIME

        u_pt = SimpleNamespace(role=UserRole.TEACHER, teacher_type="local", contract_type="part_time")
        assert derive_payroll_contract_type(u_pt) == ContractType.PART_TIME

        u_nat = SimpleNamespace(role=UserRole.TEACHER, teacher_type="native", contract_type="full_time")
        assert derive_payroll_contract_type(u_nat) == ContractType.NATIVE

        u_ta = SimpleNamespace(role=UserRole.TA, teacher_type="local", contract_type="full_time")
        assert derive_payroll_contract_type(u_ta) == ContractType.PART_TIME

        sync_user_columns_from_payroll_contract(u_ft, ContractType.PART_TIME, 0)
        assert (u_ft.teacher_type, u_ft.contract_type) == ("local", "part_time")

        sync_user_columns_from_payroll_contract(u_ft, ContractType.NATIVE, 20_000_000)
        assert (u_ft.teacher_type, u_ft.contract_type) == ("native", "full_time")

        sync_user_columns_from_payroll_contract(u_ft, ContractType.NATIVE, 0)
        assert (u_ft.teacher_type, u_ft.contract_type) == ("native", "part_time")

        sync_user_columns_from_payroll_contract(u_ft, ContractType.FULL_TIME, 12_000_000)
        assert (u_ft.teacher_type, u_ft.contract_type) == ("local", "full_time")

    def test_resolve_effective_config_inherits_defaults_and_respects_custom_override(self):
        db = MagicMock()
        defaults = {**DEFAULT_PAYROLL_POLICY, "native_multiplier": 1.2}
        u_nat = SimpleNamespace(id=uuid4(), role=UserRole.TEACHER, teacher_type="native", contract_type="full_time")

        # No explicit row -> inherits system default tier for NATIVE
        db.query.return_value.filter.return_value.first.return_value = None
        eff_default = teacher_payroll_config_service.resolve_effective_config(
            db, u_nat.id, user=u_nat, explicit_cfg=None, defaults=defaults
        )
        assert eff_default["is_custom"] is False
        assert eff_default["contract_type"] == ContractType.NATIVE
        assert eff_default["base_salary"] == Decimal("20000000.0")

        # Explicit row -> overrides defaults
        override = SimpleNamespace(
            teacher_id=u_nat.id,
            contract_type=ContractType.NATIVE,
            base_salary=Decimal("25000000"),
            lesson_rate=Decimal("500000"),
            max_kpi_bonus=Decimal("6000000"),
            fixed_allowance=Decimal("3000000"),
            updated_at=None,
        )
        eff_custom = teacher_payroll_config_service.resolve_effective_config(
            db, u_nat.id, user=u_nat, explicit_cfg=override, defaults=defaults
        )
        assert eff_custom["is_custom"] is True
        assert eff_custom["base_salary"] == Decimal("25000000")


class TestActionablePayrollPrecheckAndSalarySummary:
    def test_precheck_counts_default_vs_custom_and_returns_named_items(self):
        period_id = uuid4()
        kpi_period = SimpleNamespace(
            id=period_id,
            name="Tháng 12/2026",
            start_date=date(2026, 12, 1),
            end_date=date(2026, 12, 31),
        )
        u_custom = SimpleNamespace(id=uuid4(), first_name="An", last_name="Nguyễn", email="an@lotus.edu.vn", role=UserRole.TEACHER, teacher_type="local", contract_type="full_time")
        u_default = SimpleNamespace(id=uuid4(), first_name="Bình", last_name="Trần", email="binh@lotus.edu.vn", role=UserRole.TEACHER, teacher_type="native", contract_type="full_time")
        u_submitted = SimpleNamespace(id=uuid4(), first_name="Chi", last_name="Lê", email="chi@lotus.edu.vn", role=UserRole.TA, teacher_type="local", contract_type="part_time")

        r_custom = SimpleNamespace(id=uuid4(), staff_id=u_custom.id, approval_status=ApprovalStatus.APPROVED, total_score=Decimal("0.92"))
        r_default = SimpleNamespace(id=uuid4(), staff_id=u_default.id, approval_status=ApprovalStatus.APPROVED, total_score=Decimal("0.88"))
        r_submitted = SimpleNamespace(id=uuid4(), staff_id=u_submitted.id, approval_status=ApprovalStatus.SUBMITTED, total_score=Decimal("0.80"))

        cfg_custom = SimpleNamespace(
            teacher_id=u_custom.id,
            contract_type=ContractType.FULL_TIME,
            base_salary=Decimal("15000000"),
            lesson_rate=Decimal("250000"),
            max_kpi_bonus=Decimal("4000000"),
            fixed_allowance=Decimal("500000"),
            updated_at=None,
        )
        dispute = SimpleNamespace(
            id=uuid4(),
            kpi_record_id=r_default.id,
            teacher_id=u_default.id,
            reason="Thiếu 2 giờ dạy thay",
            status=DisputeStatus.PENDING,
        )

        def _q(first_val=None, all_val=None):
            q = MagicMock()
            q.filter.return_value = q
            q.order_by.return_value = q
            q.first.return_value = first_val
            q.all.return_value = all_val if all_val is not None else []
            return q

        db = MagicMock()
        db.query.side_effect = [
            _q(first_val=kpi_period),                        # KPIPeriod
            _q(all_val=[r_custom, r_default, r_submitted]),  # KPIRecord
            _q(all_val=[dispute]),                           # KpiDispute
            _q(all_val=[cfg_custom]),                        # TeacherPayrollConfig
            _q(all_val=[u_custom, u_default, u_submitted]),  # User batch lookup
            _q(first_val=None),                              # resolve_effective_config for u_default checks TeacherPayrollConfig
        ]

        with patch.object(
            teacher_payroll_config_service,
            "get_system_defaults",
            return_value={**DEFAULT_PAYROLL_POLICY, "native_multiplier": 1.0},
        ):
            res = payroll_run_service.precheck_run(db, "2026-12")

        assert res["approved_kpi_count"] == 2
        assert res["unapproved_kpi_count"] == 1
        assert res["custom_config_count"] == 1
        assert res["default_config_count"] == 1
        assert res["missing_payroll_config_count"] == 0
        assert res["ready_to_pay_count"] == 2
        assert res["can_run"] is True
        assert res["unapproved_kpi_items"][0]["staff_name"] == "Chi Lê"
        assert res["pending_disputes"][0]["teacher_name"] == "Bình Trần"

    def test_salary_summary_aggregates_filtered_rows(self):
        fake_row = SimpleNamespace(
            total_records=3,
            draft_count=1,
            approved_count=1,
            paid_count=1,
            total_base_salary=Decimal("32000000"),
            total_kpi_bonus=Decimal("7500000"),
            total_allowance_and_adjustments=Decimal("2000000"),
            total_net_salary=Decimal("41500000"),
        )
        db = MagicMock()
        base_q = MagicMock()
        base_q.filter.return_value = base_q
        base_q.join.return_value = base_q
        base_q.with_entities.return_value.subquery.return_value = MagicMock()

        agg_q = MagicMock()
        agg_q.one.return_value = fake_row

        dispute_q = MagicMock()
        dispute_q.filter.return_value = dispute_q
        dispute_q.scalar.return_value = 2

        db.query.side_effect = [base_q, agg_q, dispute_q, MagicMock()]
        summary = salary_service.get_summary(
            db,
            period="2026-06",
            status=SalaryStatus.DRAFT,
            contract_type=ContractType.FULL_TIME,
            search="Trần An",
        )
        assert summary["total_records"] == 3
        assert summary["draft_count"] == 1
        assert summary["approved_count"] == 1
        assert summary["paid_count"] == 1
        assert summary["open_disputes_count"] == 2
        assert summary["total_net_salary"] == 41_500_000.0
