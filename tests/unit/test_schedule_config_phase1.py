"""Unit tests for Phase 1: Schedule operating hours config, API RBAC, and additive schemas."""

from __future__ import annotations

import json
from datetime import date, time
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.core.database import get_db
from app.dependencies import get_current_active_user
from app.models.audit_log import AuditAction
from app.models.user import UserRole
from app.routers import schedule as schedule_router
from app.schemas.academic.classes import ClassBase
from app.schemas.schedule.ga_schedule import TeacherUnavailabilityCreate
from app.schemas.schedule.schedule_config import (
    BreakWindowItem,
    PeriodDefinition,
    ScheduleOperatingConfig,
    ScheduleOperatingConfigUpdate,
    SlotTemplateItem,
)
from app.services.schedule.schedule_config_service import (
    SCHEDULE_CONFIG_KEY,
    ScheduleConfigService,
)


def _valid_payload(**overrides):
    base = {
        "open_time": "08:00",
        "close_time": "21:30",
        "grid_step_minutes": 15,
        "break_windows": [{"start": "11:30", "end": "13:00", "label": "Nghỉ trưa"}],
        "periods": [
            {"key": "morning", "label": "Sáng", "start": "08:00", "end": "12:00"},
            {"key": "afternoon", "label": "Chiều", "start": "13:00", "end": "17:30"},
            {"key": "evening", "label": "Tối", "start": "17:30", "end": "21:30"},
        ],
        "slot_template": [
            {"slot_number": 1, "start_time": "08:00", "end_time": "09:30", "label": "Ca 1", "period": "morning"},
            {"slot_number": 2, "start_time": "09:45", "end_time": "11:15", "label": "Ca 2", "period": "morning"},
            {"slot_number": 3, "start_time": "13:00", "end_time": "14:30", "label": "Ca 3", "period": "afternoon"},
            {"slot_number": 4, "start_time": "14:45", "end_time": "16:15", "label": "Ca 4", "period": "afternoon"},
            {"slot_number": 5, "start_time": "18:00", "end_time": "19:30", "label": "Ca 5", "period": "evening"},
            {"slot_number": 6, "start_time": "19:45", "end_time": "21:15", "label": "Ca 6", "period": "evening"},
        ],
    }
    base.update(overrides)
    return base


class TestScheduleConfigValidation:
    def test_default_config_matches_legacy_six_slots(self):
        svc = ScheduleConfigService()
        cfg = svc.get_config(db=None)
        assert cfg.version == 1
        assert cfg.open_time == "08:00"
        assert cfg.close_time == "21:30"
        assert cfg.grid_step_minutes == 15
        assert [(b.start, b.end) for b in cfg.break_windows] == [("11:30", "13:00")]
        assert [(s.slot_number, s.start_time, s.end_time) for s in cfg.slot_template] == [
            (1, "08:00", "09:30"),
            (2, "09:45", "11:15"),
            (3, "13:00", "14:30"),
            (4, "14:45", "16:15"),
            (5, "18:00", "19:30"),
            (6, "19:45", "21:15"),
        ]

    def test_rejects_open_gte_close(self):
        with pytest.raises(ValidationError):
            ScheduleOperatingConfigUpdate(**_valid_payload(open_time="21:30", close_time="08:00"))

    def test_rejects_invalid_grid_step(self):
        with pytest.raises(ValidationError):
            ScheduleOperatingConfigUpdate(**_valid_payload(grid_step_minutes=20))

    def test_rejects_overlapping_slots(self):
        slots = [
            {"slot_number": 1, "start_time": "08:00", "end_time": "09:30", "label": "Ca 1", "period": "morning"},
            {"slot_number": 2, "start_time": "09:00", "end_time": "10:30", "label": "Ca 2", "period": "morning"},
        ]
        with pytest.raises(ValidationError):
            ScheduleOperatingConfigUpdate(**_valid_payload(slot_template=slots))

    def test_rejects_slot_overlapping_break_window(self):
        slots = [
            {"slot_number": 1, "start_time": "10:30", "end_time": "12:00", "label": "Ca 1", "period": "morning"},
        ]
        with pytest.raises(ValidationError):
            ScheduleOperatingConfigUpdate(**_valid_payload(slot_template=slots))

    def test_rejects_slot_outside_open_close(self):
        slots = [
            {"slot_number": 1, "start_time": "07:00", "end_time": "08:30", "label": "Ca sớm", "period": "morning"},
        ]
        with pytest.raises(ValidationError):
            ScheduleOperatingConfigUpdate(**_valid_payload(slot_template=slots))

    def test_rejects_non_15min_slot_duration(self):
        with pytest.raises(ValidationError):
            SlotTemplateItem(
                slot_number=1,
                start_time="08:00",
                end_time="08:50",
                label="Ca lẻ",
                period="morning",
            )

    def test_rejects_unknown_period_on_slot(self):
        slots = [
            {"slot_number": 1, "start_time": "08:00", "end_time": "09:30", "label": "Ca 1", "period": "night"},
        ]
        with pytest.raises(ValidationError):
            ScheduleOperatingConfigUpdate(**_valid_payload(slot_template=slots))


class TestScheduleConfigService:
    def test_update_config_persists_bumps_version_audits_and_refreshes_cache(self):
        svc = ScheduleConfigService(cache_ttl_seconds=300.0)
        store = {}
        db = MagicMock()
        actor_id = uuid4()

        def fake_get_setting(_db, key, default=None):
            return store.get(key, default)

        def fake_set_setting(_db, key, value, description=None):
            store[key] = value
            return SimpleNamespace(setting_key=key, setting_value=value)

        with (
            patch("app.services.schedule.schedule_config_service.system_setting_service") as mock_settings,
            patch("app.services.schedule.schedule_config_service.audit_service") as mock_audit,
        ):
            mock_settings.get_setting.side_effect = fake_get_setting
            mock_settings.set_setting.side_effect = fake_set_setting

            # Initial read returns default v1 and caches it
            first = svc.get_config(db)
            assert first.version == 1
            assert mock_settings.get_setting.call_count == 1
            _ = svc.get_config(db)
            assert mock_settings.get_setting.call_count == 1  # cached

            # Update bumps version 1 -> 2, logs audit with record_id=None, refreshes cache
            payload = ScheduleOperatingConfigUpdate(**_valid_payload(grid_step_minutes=30))
            updated = svc.update_config(db, payload, actor_id=actor_id)
            assert updated.version == 2
            assert updated.grid_step_minutes == 30

            saved_json = json.loads(store[SCHEDULE_CONFIG_KEY])
            assert saved_json["version"] == 2
            assert saved_json["grid_step_minutes"] == 30

            mock_audit.log.assert_called_once()
            audit_kwargs = mock_audit.log.call_args.kwargs
            assert audit_kwargs["action"] == AuditAction.UPDATE
            assert audit_kwargs["table_name"] == "system_settings"
            assert audit_kwargs["record_id"] is None
            assert audit_kwargs["user_id"] == actor_id
            db.commit.assert_called_once()

            # Cached read returns updated v2 immediately
            cached_after = svc.get_config(db)
            assert cached_after.version == 2
            assert cached_after.grid_step_minutes == 30

    def test_get_config_falls_back_on_corrupt_json(self):
        svc = ScheduleConfigService()
        db = MagicMock()
        with patch("app.services.schedule.schedule_config_service.system_setting_service") as mock_settings:
            mock_settings.get_setting.return_value = "{not-valid-json"
            cfg = svc.get_config(db)
            assert cfg.version == 1
            assert len(cfg.slot_template) == 6

    def test_time_range_to_slots_default_and_custom(self):
        svc = ScheduleConfigService()
        assert svc.time_range_to_slots(time(8, 0), time(9, 30)) == [1]
        assert svc.time_range_to_slots(time(8, 0), time(8, 45)) == [1]
        assert svc.time_range_to_slots(time(8, 30), time(10, 15)) == [1, 2]
        assert svc.time_range_to_slots(time(11, 30), time(12, 30)) == []

        custom_cfg = ScheduleOperatingConfig(
            version=3,
            open_time="07:30",
            close_time="21:30",
            grid_step_minutes=15,
            break_windows=[BreakWindowItem(start="12:00", end="13:00", label="Nghỉ trưa")],
            periods=[
                PeriodDefinition(key="morning", label="Sáng", start="07:30", end="12:00"),
                PeriodDefinition(key="afternoon", label="Chiều", start="13:00", end="21:30"),
            ],
            slot_template=[
                SlotTemplateItem(slot_number=1, start_time="07:30", end_time="09:00", label="Ca 1", period="morning"),
                SlotTemplateItem(slot_number=2, start_time="09:15", end_time="10:45", label="Ca 2", period="morning"),
            ],
        )
        assert svc.time_range_to_slots(time(8, 45), time(9, 30), config=custom_cfg) == [1, 2]


class TestAdditiveSchemasPhase1:
    def test_teacher_unavailability_accepts_legacy_freeform_and_fullday(self):
        tid = uuid4()
        # Legacy slot-based
        legacy = TeacherUnavailabilityCreate(
            teacher_id=tid,
            is_recurring=True,
            day_of_week=1,
            time_slots=[1, 2],
            reason="Họp",
        )
        assert legacy.time_slots == [1, 2]
        assert legacy.start_time is None and legacy.end_time is None

        # Free-form time range
        freeform = TeacherUnavailabilityCreate(
            teacher_id=tid,
            is_recurring=False,
            unavailable_date=date(2027, 1, 5),
            start_time=time(8, 0),
            end_time=time(10, 15),
            reason="Bận sáng",
        )
        assert freeform.start_time == time(8, 0)
        assert freeform.end_time == time(10, 15)

        # Full day
        fullday = TeacherUnavailabilityCreate(
            teacher_id=tid,
            is_recurring=True,
            day_of_week=6,
            reason="Nghỉ chủ nhật",
        )
        assert fullday.time_slots is None
        assert fullday.start_time is None and fullday.end_time is None

    def test_teacher_unavailability_rejects_half_or_reversed_time_range(self):
        tid = uuid4()
        with pytest.raises(ValidationError):
            TeacherUnavailabilityCreate(
                teacher_id=tid,
                is_recurring=True,
                day_of_week=0,
                start_time=time(8, 0),
            )
        with pytest.raises(ValidationError):
            TeacherUnavailabilityCreate(
                teacher_id=tid,
                is_recurring=True,
                day_of_week=0,
                start_time=time(10, 0),
                end_time=time(9, 0),
            )

    def test_class_base_duration_override_validation(self):
        base = {
            "name": "IELTS K27",
            "course_id": uuid4(),
            "teacher_id": uuid4(),
            "start_date": date(2027, 1, 1),
            "end_date": date(2027, 3, 1),
            "max_students": 20,
            "current_students": 10,
            "fee_amount": Decimal("5000000"),
            "sessions_per_week": 3,
            "status": "scheduled",
            "notes": None,
        }
        assert ClassBase(**base, session_duration_minutes=None).session_duration_minutes is None
        assert ClassBase(**base, session_duration_minutes=105).session_duration_minutes == 105

        with pytest.raises(ValidationError):
            ClassBase(**base, session_duration_minutes=100)
        with pytest.raises(ValidationError):
            ClassBase(**base, session_duration_minutes=10)


class TestScheduleConfigRouterRBAC:
    def _build_client(self, role: UserRole):
        app = FastAPI()
        app.include_router(schedule_router.router, prefix="/api/v1")
        user = SimpleNamespace(id=uuid4(), role=role)
        fake_db = MagicMock()

        def override_db():
            yield fake_db

        app.dependency_overrides[get_db] = override_db
        app.dependency_overrides[get_current_active_user] = lambda: user
        return TestClient(app)

    def test_get_config_allows_authenticated_roles(self):
        expected = ScheduleOperatingConfig(version=1)
        with patch.object(schedule_router.schedule_config_service, "get_config", return_value=expected):
            for role in (UserRole.TEACHER, UserRole.OFFICE_ADMIN, UserRole.CENTER_ADMIN):
                client = self._build_client(role)
                res = client.get("/api/v1/schedule/config")
                assert res.status_code == 200
                assert res.json()["data"]["version"] == 1

    def test_put_config_rbac(self):
        updated = ScheduleOperatingConfig(**_valid_payload(), version=2)
        with patch.object(schedule_router.schedule_config_service, "update_config", return_value=updated) as mock_upd:
            # Denied for teacher and office_admin
            for role in (UserRole.TEACHER, UserRole.OFFICE_ADMIN):
                client = self._build_client(role)
                res = client.put("/api/v1/schedule/config", json=_valid_payload())
                assert res.status_code == 403
            mock_upd.assert_not_called()

            # Allowed for center_admin
            client = self._build_client(UserRole.CENTER_ADMIN)
            res = client.put("/api/v1/schedule/config", json=_valid_payload())
            assert res.status_code == 200
            assert res.json()["data"]["version"] == 2
            mock_upd.assert_called_once()

    def test_get_config_history_rbac_and_service(self):
        from datetime import datetime, timezone
        from app.schemas.schedule.schedule_config import ScheduleConfigHistoryItem

        fake_item = ScheduleConfigHistoryItem(
            audit_id=uuid4(),
            version=2,
            previous_version=1,
            changed_at=datetime.now(timezone.utc),
            actor_id=uuid4(),
            actor_name="Nguyễn Admin",
            config=ScheduleOperatingConfig(**_valid_payload(), version=2),
        )
        with patch.object(schedule_router.schedule_config_service, "get_history", return_value=[fake_item]):
            teacher_client = self._build_client(UserRole.TEACHER)
            assert teacher_client.get("/api/v1/schedule/config/history").status_code == 403

            admin_client = self._build_client(UserRole.CENTER_ADMIN)
            res = admin_client.get("/api/v1/schedule/config/history?limit=10")
            assert res.status_code == 200
            data = res.json()["data"]
            assert len(data) == 1
            assert data[0]["version"] == 2
            assert data[0]["actor_name"] == "Nguyễn Admin"

        # Service filters by setting_key and parses actor name
        svc = ScheduleConfigService()
        db = MagicMock()
        log_other = SimpleNamespace(
            id=uuid4(),
            user_id=uuid4(),
            timestamp=datetime.now(timezone.utc),
            old_values={"setting_key": "other.key", "value": {}},
            new_values={"setting_key": "other.key", "value": {}},
        )
        log_match = SimpleNamespace(
            id=uuid4(),
            user_id=uuid4(),
            timestamp=datetime.now(timezone.utc),
            old_values={"setting_key": "schedule.operating_hours", "value": {"version": 1}},
            new_values={
                "setting_key": "schedule.operating_hours",
                "value": ScheduleOperatingConfig(**_valid_payload(), version=2).model_dump(),
            },
        )
        db.query.return_value.outerjoin.return_value.filter.return_value.order_by.return_value.limit.return_value.all.return_value = [
            (log_other, "A", "B", "a@b.com"),
            (log_match, "Minh", "Nguyễn", "admin@tt.vn"),
        ]
        items = svc.get_history(db, limit=10)
        assert len(items) == 1
        assert items[0].version == 2
        assert items[0].previous_version == 1
        assert items[0].actor_name == "Nguyễn Minh"


class TestAuditFixesRegression:
    def test_teacher_unavailability_missing_day_of_week_rejected(self):
        with pytest.raises(ValidationError):
            TeacherUnavailabilityCreate(
                teacher_id=uuid4(),
                is_recurring=True,
                reason="Missing weekday",
            )

    def test_class_update_allows_clearing_duration_and_rejects_invalid_multiple(self):
        from app.routers import classes as classes_router
        from app.dependencies import require_non_guest
        from app.models.academic import ClassStatus

        app = FastAPI()
        app.include_router(classes_router.router, prefix="/api/v1")
        user = SimpleNamespace(id=uuid4(), role=UserRole.CENTER_ADMIN)
        cid = uuid4()
        course_obj = SimpleNamespace(name="IELTS", session_duration_minutes=90)
        cls_obj = SimpleNamespace(
            id=cid,
            name="IELTS A1",
            course_id=uuid4(),
            teacher_id=uuid4(),
            substitute_teacher_id=None,
            ta_id=None,
            room_id=None,
            start_date=date(2027, 1, 1),
            end_date=date(2027, 3, 1),
            preferred_slots=[],
            unavailable_slots=[],
            max_students=20,
            current_students=10,
            fee_amount=1000000,
            sessions_per_week=2,
            session_duration_minutes=120,
            weekly_pattern=None,
            enforce_same_start_time=False,
            eligible_teacher_ids=None,
            shared_student_group_id=None,
            is_online=False,
            online_meeting_url=None,
            status=ClassStatus.SCHEDULED.value,
            notes=None,
            created_at="2027-01-01T00:00:00Z",
            updated_at=None,
            deleted_at=None,
            created_by=None,
            updated_by=None,
            course=course_obj,
            teacher=SimpleNamespace(full_name="GV A"),
            substitute_teacher=None,
            room=None,
        )

        fake_db = MagicMock()
        fake_db.query.return_value.filter.return_value.first.return_value = cls_obj

        app.dependency_overrides[get_db] = lambda: fake_db
        app.dependency_overrides[get_current_active_user] = lambda: user
        app.dependency_overrides[require_non_guest] = lambda: user

        client = TestClient(app)

        # Invalid non-multiple of 15 -> 422
        bad = client.put(f"/api/v1/classes/{cid}", json={"session_duration_minutes": 20})
        assert bad.status_code == 422

        # Explicit null resets override back to None
        with patch.object(classes_router, "_load_class_with_relations", return_value=cls_obj):
            ok = client.put(f"/api/v1/classes/{cid}", json={"session_duration_minutes": None})
            assert ok.status_code == 200
            assert cls_obj.session_duration_minutes is None
            assert ok.json()["data"]["effective_session_duration_minutes"] == 90

    def test_ga_and_hybrid_return_infeasible_on_empty_candidate_starts(self):
        from app.services.schedule.ga_csop import run_ga_csop
        from app.services.schedule.hybrid_solver import run_hybrid_sel
        from app.services.schedule.models import (
            ClassInput,
            OperatingHoursConfig,
            RoomInput,
            ScheduleConfig,
            TeacherInput,
        )

        cid, tid, rid = uuid4(), uuid4(), uuid4()
        cls = ClassInput(
            class_id=cid,
            class_name="C1",
            eligible_teacher_ids=[tid],
            default_teacher_id=tid,
            current_students=10,
            sessions_per_week=2,
            session_duration_minutes=105,  # Does not match 90m fixed slots
            start_date=date(2027, 1, 4),
            end_date=date(2027, 1, 10),
        )
        room = RoomInput(room_id=rid, name="R1", capacity=20, status="available")
        teacher = TeacherInput(teacher_id=tid, name="T1")
        op_hours = OperatingHoursConfig(scheduling_mode="fixed_slot")
        cfg = ScheduleConfig(population_size=6, generations=3, time_limit_seconds=2.0)
        dr = (date(2027, 1, 4), date(2027, 1, 10))

        assert run_ga_csop([cls], [room], [teacher], op_hours, cfg, dr).solver_status == "INFEASIBLE"
        assert run_hybrid_sel([cls], [room], [teacher], op_hours, cfg, dr).solver_status == "INFEASIBLE"

    def test_preflight_reports_invalid_when_class_100pct_blocked(self):
        from app.services.schedule.ga_service import GAScheduleService
        from app.schemas.schedule.ga_schedule import GAScheduleRequest
        from app.services.schedule.models import (
            ClassInput,
            OperatingHoursConfig,
            RoomInput,
            ScheduleConfig,
            TeacherInput,
        )

        cid, tid, rid = uuid4(), uuid4(), uuid4()
        days = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
        cls = ClassInput(
            class_id=cid,
            class_name="BlockedClass",
            eligible_teacher_ids=[tid],
            default_teacher_id=tid,
            current_students=10,
            sessions_per_week=2,
            session_duration_minutes=90,
            unavailable_slots=[{"day": d, "slots": []} for d in days],
            start_date=date(2027, 1, 4),
            end_date=date(2027, 1, 10),
        )
        room = RoomInput(room_id=rid, name="R1", capacity=20, status="available")
        teacher = TeacherInput(teacher_id=tid, name="T1")
        op_hours = OperatingHoursConfig(scheduling_mode="fixed_slot")
        cfg = ScheduleConfig()
        svc = GAScheduleService()
        req = GAScheduleRequest(
            start_date=date(2027, 1, 4),
            end_date=date(2027, 1, 10),
            class_ids=[cid],
            scheduling_mode="fixed_slot",
        )
        with patch.object(svc, "_load_csop_inputs", return_value=([cls], [room], [teacher], op_hours, cfg)):
            res = svc.preflight_schedule(MagicMock(), req)
            assert res.valid is False
            assert any("0 ngày" in e for e in res.hc9_errors)
