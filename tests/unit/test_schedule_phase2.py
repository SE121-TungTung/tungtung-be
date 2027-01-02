"""Phase 2 unit tests: telemetry, room unavailability, CSOP config wiring, async noti, AI service, legacy router."""
from __future__ import annotations

import asyncio
import json
from datetime import date, datetime, time, timezone
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import BackgroundTasks

from app.core.exceptions import AIServiceException
from app.models.academic import Class, Course, Room, RoomStatus, RoomType
from app.models.ga_schedule import GARun, GARunStatus, GAScheduleProposal, TeacherUnavailability
from app.models.session_attendance import ClassSession
from app.models.user import User
from app.routers import ga_schedule as ga_router
from app.schemas.schedule.ai_schedule import AIAnalyzeRequest
from app.schemas.schedule.ga_schedule import GAScheduleRequest
from app.services.schedule.ai_service import AIScheduleService
from app.services.schedule.ga_service import ga_schedule_service
from app.services.schedule.models import PenaltyBreakdown, SolverResult


def test_parse_room_unavailability_windows():
    raw = [
        {"day": "monday", "slots": [1, 2], "reason": "Weekly maintenance"},
        {"date": "2026-12-28", "slots": [3, 4]},
        {"day_of_week": 4},  # whole Friday
        {"day": "saturday", "start_minute": 480, "end_minute": 600},
        {"invalid": "ignored"},
    ]
    windows = ga_schedule_service._parse_room_unavailability_windows(raw)
    assert len(windows) == 4
    assert windows[0].day_of_week == 0
    assert windows[0].blocked_slots == [1, 2]
    assert windows[1].specific_date == date(2026, 12, 28)
    assert windows[1].blocked_slots == [3, 4]
    assert windows[2].day_of_week == 4
    assert windows[2].blocked_slots is None
    assert windows[3].start_minute == 480
    assert windows[3].end_minute == 600


def test_extract_solver_telemetry():
    res = SolverResult(
        solver_status="OPTIMAL",
        penalty_breakdown=PenaltyBreakdown(z_core=1.5, z_total=1.5),
        a_room=0.625,
        u_room=0.45,
        f_room=0.12,
        trace=[{"t": 0.1, "z": 2.0, "hard": 0, "source": "CP_SAT"}],
        ga_stop_reason="converged",
        hint_used=True,
        unused_time_s=4.5,
        n_bool_vars=300,
        n_intervals=40,
        num_search_workers=2,
        ortools_version="9.12",
    )
    room_metrics, trace, telemetry = ga_schedule_service._extract_solver_telemetry(res)
    assert room_metrics == {"a_room": 0.625, "u_room": 0.45, "f_room": 0.12}
    assert len(trace) == 1
    assert telemetry["ga_stop_reason"] == "converged"
    assert telemetry["hint_used"] is True
    assert telemetry["n_bool_vars"] == 300
    assert telemetry["ortools_version"] == "9.12"


def test_load_csop_inputs_wires_weights_seed_rooms_and_baseline():
    teacher_id = uuid4()
    course_id = uuid4()
    class_id = uuid4()
    room_id = uuid4()

    cls = MagicMock(spec=Class)
    cls.id = class_id
    cls.name = "IELTS-6.5"
    cls.course_id = course_id
    cls.teacher_id = teacher_id
    cls.room_id = room_id
    cls.current_students = 12
    cls.max_students = 20
    cls.sessions_per_week = 2
    cls.preferred_slots = []
    cls.unavailable_slots = []
    cls.eligible_teacher_ids = [teacher_id]
    cls.weekly_pattern = None
    cls.enforce_same_start_time = False
    cls.shared_student_group_id = None

    course = MagicMock(spec=Course)
    course.id = course_id
    course.session_duration_minutes = 90
    course.required_room_type = None
    course.required_equipment = []
    course.teacher_quota = {}

    room = MagicMock(spec=Room)
    room.id = room_id
    room.name = "R101"
    room.capacity = 25
    room.room_type = RoomType.CLASSROOM
    room.equipment = []
    room.changeover_buffer_minutes = 15
    room.status = RoomStatus.AVAILABLE
    room.unavailable_slots = [{"day": "tuesday", "slots": [5, 6]}]

    teacher = MagicMock(spec=User)
    teacher.id = teacher_id
    teacher.first_name = "An"
    teacher.last_name = "Nguyen"
    teacher.teacher_type = "native"
    teacher.contract_type = "full_time"
    teacher.scheduling_profile = {}

    baseline_sess = MagicMock(spec=ClassSession)
    baseline_sess.class_id = class_id
    baseline_sess.session_date = date(2026, 5, 4)
    baseline_sess.start_time = time(8, 0)
    baseline_sess.room_id = room_id

    def fake_query(model):
        q = MagicMock()
        if model is Class:
            q.filter.return_value.all.return_value = [cls]
        elif model is Course:
            q.filter.return_value.all.return_value = [course]
        elif model is Room:
            q.filter.return_value.all.return_value = [room]
        elif model is TeacherUnavailability:
            q.filter.return_value.all.return_value = []
        elif model is User:
            q.filter.return_value.all.return_value = [teacher]
        elif model is ClassSession:
            q.filter.return_value.filter.return_value.all.return_value = [baseline_sess]
            q.filter.return_value.all.return_value = [baseline_sess]
        return q

    db = MagicMock()
    db.query.side_effect = fake_query

    req = GAScheduleRequest(
        start_date=date(2026, 5, 4),
        end_date=date(2026, 5, 10),
        w_consec=15.0,
        w_compact=12.0,
        w_pref=7.0,
        w_cap=4.0,
        w_stab=6.0,
        w_load=3.0,
        solver_seed=42,
        num_search_workers=2,
        hint_direction="record_only",
        enable_repair=False,
        enable_adaptive_mutation=False,
    )

    _, csop_rooms, _, op_hours, cfg = ga_schedule_service._load_csop_inputs(db, req)
    assert len(csop_rooms[0].unavailability_windows) == 1
    assert csop_rooms[0].unavailability_windows[0].day_of_week == 1
    assert cfg.w_consec == 15.0
    assert cfg.w_compact == 12.0
    assert cfg.w_pref == 7.0
    assert cfg.w_cap == 4.0
    assert cfg.w_stab == 6.0
    assert cfg.w_load == 3.0
    assert cfg.solver_seed == 42
    assert cfg.num_search_workers == 2
    assert cfg.hint_direction == "record_only"
    assert cfg.enable_repair is False
    assert cfg.enable_adaptive_mutation is False
    assert len(cfg.baseline_assignments) == 1
    assert cfg.baseline_assignments[0]["start_minute"] == 480
    assert cfg.baseline_assignments[0]["room_id"] == str(room_id)
    assert op_hours.fixed_slots[3] == (13 * 60, 14 * 60 + 30)


def test_get_run_history_exposes_csop_metrics():
    r = MagicMock(spec=GARun)
    r.id = uuid4()
    r.status = GARunStatus.COMPLETED
    r.config = {"algorithm_type": "CP_SAT"}
    r.best_fitness = -1.25
    r.hard_violations = 0
    r.soft_score = 1.25
    r.result_summary = {"total_sessions": 8, "conflict_count": 0}
    r.generations_run = 0
    r.start_date = date(2026, 5, 4)
    r.end_date = date(2026, 5, 10)
    r.started_at = datetime.now(timezone.utc)
    r.completed_at = datetime.now(timezone.utc)
    r.created_at = datetime.now(timezone.utc)
    r.error_message = None
    r.runtime_total = 3.2
    r.solver_status = "OPTIMAL"
    r.penalty_breakdown = {"z_core": 1.25}
    r.room_metrics = {"a_room": 0.5, "u_room": 0.4, "f_room": 0.1}
    r.runtime_ga = 0.0
    r.runtime_cpsat = 3.2
    r.time_to_first_feasible = 0.4
    r.optimality_gap = 0.0
    r.cpsat_call_count = 1

    db = MagicMock()
    q = db.query.return_value.filter.return_value
    q.count.return_value = 1
    q.order_by.return_value.offset.return_value.limit.return_value.all.return_value = [r]

    res = ga_schedule_service.get_run_history(db, page=1, limit=10)
    assert len(res.data) == 1
    item = res.data[0]
    assert item.runtime == 3.2
    assert item.solver_status == "OPTIMAL"
    assert item.room_metrics == {"a_room": 0.5, "u_room": 0.4, "f_room": 0.1}
    assert item.optimality_gap == 0.0
    assert item.cpsat_call_count == 1


def test_apply_ga_proposal_defers_notifications_to_background_tasks():
    run_id = uuid4()
    cls_id, t_id, r_id = uuid4(), uuid4(), uuid4()

    mock_run = MagicMock(spec=GARun)
    mock_run.id = run_id
    mock_run.status = GARunStatus.COMPLETED
    mock_run.hard_violations = 0
    mock_run.input_version = None
    mock_run.input_snapshot = None
    mock_run.result_summary = {"total_sessions": 1}

    prop = MagicMock(spec=GAScheduleProposal)
    prop.id = uuid4()
    prop.class_id = cls_id
    prop.teacher_id = t_id
    prop.room_id = r_id
    prop.session_date = date(2026, 5, 4)
    prop.start_time = time(8, 0)
    prop.end_time = time(9, 30)
    prop.time_slots = [1]
    prop.lesson_topic = "Unit 1"
    prop.is_conflict = False

    cls_obj = MagicMock(spec=Class)
    cls_obj.id = cls_id
    cls_obj.name = "IELTS-A"

    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = [cls_obj]
    db.query.return_value.filter.return_value.first.return_value = cls_obj

    bg = BackgroundTasks()
    with patch("app.services.schedule.ga_service.schedule_apply_repository") as mock_repo, \
         patch.object(ga_schedule_service, "_send_apply_notifications") as mock_noti:
        mock_repo.get_run_for_update.return_value = mock_run
        mock_repo.get_proposals.return_value = [prop]
        mock_repo.get_capacity_map.return_value = {(cls_id, r_id): (10, 20)}
        mock_repo.get_sessions_for_dates.return_value = []
        mock_repo.get_sessions_for_classes_in_range.return_value = []

        resp = ga_schedule_service.apply_ga_proposal(db, run_id, background_tasks=bg)

    assert resp.success is True
    assert resp.created_count == 1
    assert mock_noti.call_count == 0
    assert len(bg.tasks) == 1
    assert bg.tasks[0].func is mock_noti


def test_ai_service_raises_ai_service_exception_and_parses_csop_fields():
    svc = AIScheduleService()
    svc.api_key = "fake-key"

    # 1. Unexpected error must raise AIServiceException (not NameError)
    with patch.object(svc, "_get_context_data", return_value=[]), \
         patch.object(svc, "_generate_text", new=AsyncMock(side_effect=RuntimeError("boom"))):
        with pytest.raises(AIServiceException) as exc:
            asyncio.run(svc.analyze_schedule_constraints(MagicMock(), AIAnalyzeRequest(natural_language_text="test")))
        assert "boom" in exc.value.message

    # 2. Parses scheduling_mode / w_stab / w_load cleanly
    llm_payload = {
        "paired_class_ids": [],
        "class_preferences": [],
        "class_unavailabilities": [],
        "penalties_override": {"w_compact": 15},
        "scheduling_mode": "flexible",
        "w_stab": 8.0,
        "w_load": 5.5,
        "ai_explanation": "ok",
        "warnings": [],
    }
    with patch.object(svc, "_get_context_data", return_value=[]), \
         patch.object(svc, "_generate_text", new=AsyncMock(return_value={"candidates": [{"content": {"parts": [{"text": json.dumps(llm_payload)}]}}]})):
        out = asyncio.run(svc.analyze_schedule_constraints(MagicMock(), AIAnalyzeRequest(natural_language_text="linh hoạt")))
        assert out.scheduling_mode == "flexible"
        assert out.w_stab == 8.0
        assert out.w_load == 5.5
        assert out.penalties_override == {"w_compact": 15}


def test_legacy_ga_run_router_uses_dispatch_ga_task():
    req = GAScheduleRequest(start_date=date(2026, 5, 4), end_date=date(2026, 5, 10))
    bg = BackgroundTasks()
    fake_res = MagicMock()
    fake_res.run_id = uuid4()

    with patch.object(ga_router.ga_schedule_service, "run_ga_schedule", return_value=fake_res), \
         patch.object(ga_router, "dispatch_ga_task") as mock_dispatch:
        resp = asyncio.run(ga_router.run_ga_schedule(req, bg, MagicMock(), MagicMock()))

    assert resp.data is fake_res
    mock_dispatch.assert_called_once_with(bg, fake_res.run_id, req)
