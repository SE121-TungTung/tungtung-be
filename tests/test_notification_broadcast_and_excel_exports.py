"""Tests for notification broadcast RBAC/targeting and styled Excel (.xlsx) exports."""

import io
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import openpyxl
import pytest
from fastapi import BackgroundTasks

from app.core.exceptions import APIException
from app.models.kpi import ContractType, SalaryStatus
from app.models.notification import NotificationPriority
from app.models.user import UserRole
from app.routers.notification import broadcast_notification
from app.schemas.system.notification import BroadcastNotificationCreate
from app.services.analytics.analytics_export_service import (
    COLOR_DANGER_TEXT,
    COLOR_PRIMARY,
    analytics_export_service,
)
from app.services.kpi.payslip_pdf_service import payslip_pdf_service


def _mock_user_query(user_ids):
    q = MagicMock()
    q.filter.return_value = q
    q.all.return_value = [SimpleNamespace(id=uid) for uid in user_ids]
    return q


class TestBroadcastNotification:
    def _payload(self, target_type="all", target_role=None):
        return BroadcastNotificationCreate(
            target_type=target_type,
            target_role=target_role,
            title="Thông báo test",
            content="Nội dung test",
            priority=NotificationPriority.NORMAL,
            channels=["in_app"],
        )

    def test_system_admin_broadcast_all_succeeds(self):
        uid1, uid2 = uuid4(), uuid4()
        db = MagicMock()
        db.query.return_value = _mock_user_query([uid1, uid2])
        bg = BackgroundTasks()
        current_user = SimpleNamespace(id=uuid4(), role=UserRole.SYSTEM_ADMIN)

        resp = broadcast_notification(
            payload=self._payload(target_type="all"),
            background_tasks=bg,
            db=db,
            current_user=current_user,
        )

        assert resp.data["success"] is True
        assert resp.data["target_count"] == 2
        assert len(bg.tasks) == 1
        assert bg.tasks[0].kwargs["user_ids"] == [uid1, uid2]

    def test_center_admin_broadcast_by_role_uses_enum(self):
        uid = uuid4()
        db = MagicMock()
        q = _mock_user_query([uid])
        db.query.return_value = q
        bg = BackgroundTasks()
        current_user = SimpleNamespace(id=uuid4(), role=UserRole.CENTER_ADMIN)

        resp = broadcast_notification(
            payload=self._payload(target_type="role", target_role="student"),
            background_tasks=bg,
            db=db,
            current_user=current_user,
        )

        assert resp.data["success"] is True
        assert resp.data["target_count"] == 1
        # Verify filter received UserRole enum comparison (not raw string)
        filter_args = q.filter.call_args.args
        assert len(filter_args) >= 1
        assert getattr(filter_args[0].right, "value", None) == UserRole.STUDENT

    def test_legacy_admin_target_role_maps_to_system_admin(self):
        uid = uuid4()
        db = MagicMock()
        q = _mock_user_query([uid])
        db.query.return_value = q
        bg = BackgroundTasks()
        current_user = SimpleNamespace(id=uuid4(), role=UserRole.SYSTEM_ADMIN)

        resp = broadcast_notification(
            payload=self._payload(target_type="role", target_role="admin"),
            background_tasks=bg,
            db=db,
            current_user=current_user,
        )

        assert resp.data["success"] is True
        assert resp.data["target_count"] == 1
        filter_args = q.filter.call_args.args
        assert getattr(filter_args[0].right, "value", None) == UserRole.SYSTEM_ADMIN

    def test_invalid_target_role_raises_400(self):
        db = MagicMock()
        bg = BackgroundTasks()
        current_user = SimpleNamespace(id=uuid4(), role=UserRole.SYSTEM_ADMIN)

        with pytest.raises(APIException) as exc:
            broadcast_notification(
                payload=self._payload(target_type="role", target_role="invalid_role"),
                background_tasks=bg,
                db=db,
                current_user=current_user,
            )

        assert exc.value.status_code == 400
        assert exc.value.code == "BAD_REQUEST"

    @pytest.mark.parametrize(
        "role",
        [UserRole.OFFICE_ADMIN, UserRole.TEACHER, UserRole.STUDENT],
    )
    def test_non_admin_roles_forbidden(self, role):
        db = MagicMock()
        bg = BackgroundTasks()
        current_user = SimpleNamespace(id=uuid4(), role=role)

        with pytest.raises(APIException) as exc:
            broadcast_notification(
                payload=self._payload(target_type="all"),
                background_tasks=bg,
                db=db,
                current_user=current_user,
            )

        assert exc.value.status_code == 403
        assert exc.value.code == "FORBIDDEN"


class TestAnalyticsExcelExports:
    def test_build_center_analytics_xlsx_formatting(self):
        overview = {
            "kpi": {
                "active_students": 120,
                "active_classes": 8,
                "avg_attendance_rate": 88.5,
                "avg_streak": 4.2,
                "wau_count": 95,
                "participation_rate": 79.2,
                "at_risk_students_count": 5,
                "certificates_issued": 34,
            },
            "enrollment_funnel": [
                {"stage": "Leads tiếp nhận", "count": 200},
                {"stage": "Học viên đang học", "count": 120},
            ],
            "streak_distribution": [
                {"bucket": "0 ngày", "count": 15},
                {"bucket": "7-13 ngày", "count": 40},
            ],
            "activity_summary": {
                "tests_submitted": 310,
                "flashcard_reviews": 1450,
                "pronunciation_practices": 520,
                "substitutions_count": 3,
            },
        }
        classes = [
            {
                "class_name": "IELTS Intensive 6.5 - K01",
                "course_name": "IELTS 6.5",
                "teacher_name": "Nguyễn Minh Anh",
                "status": "ACTIVE",
                "current_students": 18,
                "max_students": 20,
                "fill_rate": 90.0,
                "avg_attendance_rate": 91.5,
                "avg_streak": 6.4,
                "avg_grade": 7.65,
                "at_risk_count": 2,
            },
            {
                "class_name": "IELTS Foundation - K02",
                "course_name": "IELTS Foundation",
                "teacher_name": "Trần Quốc Bảo",
                "status": "OPEN",
                "current_students": 14,
                "max_students": 20,
                "fill_rate": 70.0,
                "avg_attendance_rate": 86.0,
                "avg_streak": 3.1,
                "avg_grade": None,
                "at_risk_count": 0,
            },
        ]

        xlsx_bytes, filename = analytics_export_service.build_center_analytics_xlsx(
            overview=overview, classes=classes, days=30
        )

        assert filename.endswith(".xlsx")
        assert filename.isascii()

        wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes))
        assert wb.sheetnames == ["Tổng quan trung tâm", "So sánh lớp học"]

        ws1 = wb["Tổng quan trung tâm"]
        assert ws1["A1"].font.bold is True
        assert COLOR_PRIMARY in (ws1["A1"].fill.start_color.rgb or "")
        # Attendance KPI stored as percentage decimal with 0.0% format
        assert ws1["B8"].number_format == "0.0%"
        assert ws1["B8"].value == pytest.approx(0.885)
        # At-Risk KPI (> 0) highlighted in crimson
        assert COLOR_DANGER_TEXT in (ws1["B12"].font.color.rgb or "")

        ws2 = wb["So sánh lớp học"]
        assert ws2.freeze_panes == "A5"
        assert ws2.auto_filter.ref == "A4:L6"
        assert COLOR_PRIMARY in (ws2["A4"].fill.start_color.rgb or "")
        assert ws2["H5"].number_format == "0.0%"
        assert COLOR_DANGER_TEXT in (ws2["L5"].font.color.rgb or "")
        # Footer total row
        assert ws2["F7"].value == 32
        assert ws2["G7"].value == 40
        assert ws2["L7"].value == 2

    def test_build_class_analytics_xlsx_formatting(self):
        s1_id, s2_id = uuid4(), uuid4()
        class_obj = SimpleNamespace(
            name="IELTS 6.5 - Evening",
            course=SimpleNamespace(name="IELTS 6.5"),
            teacher=SimpleNamespace(full_name="Lê Thu Hà"),
        )
        active_enrolls = [
            SimpleNamespace(
                student_id=s1_id,
                student=SimpleNamespace(id=s1_id, full_name="An Nguyễn", email="an@example.com"),
                attendance_rate=Decimal("72.5"),
                final_grade=Decimal("6.2"),
            ),
            SimpleNamespace(
                student_id=s2_id,
                student=SimpleNamespace(id=s2_id, full_name="Bình Trần", email="binh@example.com"),
                attendance_rate=Decimal("95.0"),
                final_grade=Decimal("8.1"),
            ),
        ]
        streak_map = {
            s1_id: SimpleNamespace(current_streak=1, longest_streak=5),
            s2_id: SimpleNamespace(current_streak=12, longest_streak=18),
        }
        insights_data = {
            "skill_averages": {"reading": 6.5, "listening": 7.0, "writing": 6.0, "speaking": 6.5},
            "pronunciation_summary": {"average_score": 78.4},
            "students": [
                {
                    "student_id": str(s1_id),
                    "skill_scores": {"reading": 5.5, "listening": 6.0, "writing": 5.5, "speaking": 5.5},
                    "tests_completed": 3,
                    "unresolved_mistakes": 7,
                    "avg_pronunciation_score": 68.0,
                },
                {
                    "student_id": str(s2_id),
                    "skill_scores": {"reading": 7.5, "listening": 8.0, "writing": 6.5, "speaking": 7.5},
                    "tests_completed": 6,
                    "unresolved_mistakes": 1,
                    "avg_pronunciation_score": 88.8,
                },
            ],
        }

        xlsx_bytes, filename = analytics_export_service.build_class_analytics_xlsx(
            class_obj=class_obj,
            insights_data=insights_data,
            active_enrolls=active_enrolls,
            streak_map=streak_map,
        )

        assert filename.endswith(".xlsx")
        assert filename.isascii()

        wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes))
        assert wb.sheetnames == ["Báo cáo lớp học"]
        ws = wb["Báo cáo lớp học"]
        assert ws.freeze_panes == "A8"
        assert ws.auto_filter.ref == "A7:O9"
        assert COLOR_PRIMARY in (ws["A7"].fill.start_color.rgb or "")
        assert ws["O8"].value == "Có"
        assert COLOR_DANGER_TEXT in (ws["O8"].font.color.rgb or "")
        assert ws["O9"].value == "Không"
        assert ws.column_dimensions["C"].width > 12

    def test_export_payroll_xlsx_formatting(self):
        salary = SimpleNamespace(
            period="2026-12",
            teacher_name="Phạm Lan Anh",
            contract_type=ContractType.FULL_TIME,
            lesson_count=32,
            base_salary_calc=Decimal("12000000"),
            kpi_bonus_calc=Decimal("1500000"),
            fixed_allowance=Decimal("800000"),
            total_adjustments=Decimal("200000"),
            net_salary=Decimal("14500000"),
            status=SalaryStatus.APPROVED,
            approved_at=datetime(2026, 12, 25, 10, 30, tzinfo=timezone.utc),
        )
        db = MagicMock()
        q = MagicMock()
        q.filter.return_value = q
        q.order_by.return_value = q
        q.all.return_value = [salary]
        db.query.return_value = q

        with patch(
            "app.services.kpi.payslip_pdf_service.salary_service._enrich_with_teacher_name",
            return_value=[salary],
        ):
            xlsx_bytes, filename = payslip_pdf_service.export_payroll_xlsx(db, period="2026-12")

        assert filename == "bang-luong-2026-12.xlsx"
        wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes))
        assert wb.sheetnames == ["Bảng lương"]
        ws = wb["Bảng lương"]
        assert ws.freeze_panes == "A5"
        assert ws.auto_filter.ref == "A4:L5"
        assert ws["D5"].value == "Toàn thời gian (Full-time)"
        assert ws["K5"].value == "Đã duyệt (APPROVED)"
        assert ws["J5"].number_format == '#,##0" đ"'
        # Totals row
        assert ws["E6"].value == 32
        assert ws["J6"].value == 14500000
