"""
Comprehensive Unit Tests for CSOP Alignment (HC1-HC9, Z_core, GA, CP-SAT, Hybrid, STALE_INPUT)
=============================================================================================
"""
from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException

from app.models.ga_schedule import GARun, GARunStatus
from app.services.schedule.cp_sat_solver import CPSATScheduleSolver
from app.services.schedule.evaluator import evaluate_soft_objective, validate_hard_constraints
from app.services.schedule.ga_csop import run_ga_csop
from app.services.schedule.ga_service import ga_schedule_service
from app.services.schedule.hybrid_solver import run_hybrid_sel, run_hybrid_seq
from app.services.schedule.models import (
    ClassInput,
    OperatingHoursConfig,
    RoomInput,
    ScheduleConfig,
    SessionAssignment,
    TeacherInput,
    UnavailabilityWindow,
)


def _uid(n: int) -> uuid.UUID:
    return uuid.UUID(int=n)


def _base_entities():
    t1 = TeacherInput(teacher_id=_uid(1), name="Native-1", teacher_type="native", max_daily_minutes=240, max_weekly_minutes=900)
    t2 = TeacherInput(teacher_id=_uid(2), name="Local-1", teacher_type="local", max_daily_minutes=240, max_weekly_minutes=900)
    r1 = RoomInput(room_id=_uid(10), name="R-101", capacity=25, room_type="classroom", equipment=["projector"], changeover_buffer_minutes=15)
    r2 = RoomInput(room_id=_uid(11), name="R-102", capacity=30, room_type="computer_lab", equipment=["projector", "pc"], changeover_buffer_minutes=0)
    c1 = ClassInput(
        class_id=_uid(100),
        class_name="IELTS-A",
        eligible_teacher_ids=[_uid(1), _uid(2)],
        current_students=18,
        max_students=25,
        sessions_per_week=2,
        session_duration_minutes=90,
        required_equipment=["projector"],
        preferred_time_period="morning",
    )
    c2 = ClassInput(
        class_id=_uid(101),
        class_name="TOEIC-B",
        eligible_teacher_ids=[_uid(1), _uid(2)],
        current_students=20,
        max_students=25,
        sessions_per_week=2,
        session_duration_minutes=90,
        required_equipment=["projector"],
        preferred_time_period="afternoon",
    )
    op = OperatingHoursConfig(scheduling_mode="fixed_slot")
    dr = (date(2026, 5, 4), date(2026, 5, 10))
    return [t1, t2], [r1, r2], [c1, c2], op, dr


# ── Evaluator HC1-HC9 Tests ──────────────────────────────────────────────────

def test_evaluator_hc3_shared_student_group_overlap():
    teachers, rooms, classes, op, dr = _base_entities()
    classes[0].shared_student_group_ids = ["cohort-2026"]
    classes[1].shared_student_group_ids = ["cohort-2026"]

    assigns = [
        SessionAssignment(_uid(100), 0, _uid(1), date(2026, 5, 4), 480, 570, _uid(10), [1]),
        SessionAssignment(_uid(101), 0, _uid(2), date(2026, 5, 4), 480, 570, _uid(11), [1]),
    ]
    h_count, details = validate_hard_constraints(
        assigns, {t.teacher_id: t for t in teachers}, {r.room_id: r for r in rooms}, {c.class_id: c for c in classes}, op, dr
    )
    assert h_count >= 1
    assert any(d["constraint"] == "HC3" for d in details)


def test_evaluator_hc6_changeover_buffer_and_hc7_equipment():
    teachers, rooms, classes, op, dr = _base_entities()
    classes[0].required_equipment = ["projector", "pc"]  # Only r2 has pc
    # Assign class 0 to r1 (missing pc -> HC7) and two back-to-back sessions in r1 with 0 gap (< 15m buffer -> HC6)
    assigns = [
        SessionAssignment(_uid(100), 0, _uid(1), date(2026, 5, 4), 480, 570, _uid(10), [1]),
        SessionAssignment(_uid(101), 0, _uid(2), date(2026, 5, 4), 570, 660, _uid(10), [2]),
    ]
    h_count, details = validate_hard_constraints(
        assigns, {t.teacher_id: t for t in teachers}, {r.room_id: r for r in rooms}, {c.class_id: c for c in classes}, op, dr
    )
    constraints = {d["constraint"] for d in details}
    assert "HC6" in constraints
    assert "HC7" in constraints


def test_evaluator_hc8_break_window_and_hc9_quota():
    teachers, rooms, classes, op, dr = _base_entities()
    classes[0].teacher_quota = {"native": {"min": 1, "max": 1}, "local": {"min": 1, "max": 1}}
    # Both sessions assigned to local teacher -> violates HC9; first overlaps lunch break (11:30-13:30) -> HC8
    assigns = [
        SessionAssignment(_uid(100), 0, _uid(2), date(2026, 5, 4), 690, 780, _uid(10)),
        SessionAssignment(_uid(100), 1, _uid(2), date(2026, 5, 6), 480, 570, _uid(10)),
    ]
    h_count, details = validate_hard_constraints(
        assigns, {t.teacher_id: t for t in teachers}, {r.room_id: r for r in rooms}, {c.class_id: c for c in classes}, op, dr
    )
    constraints = {d["constraint"] for d in details}
    assert "HC8" in constraints
    assert "HC9" in constraints


def test_evaluator_z_core_normalization():
    teachers, rooms, classes, op, _ = _base_entities()
    cfg = ScheduleConfig(w_stab=0.0, w_load=0.0)
    assigns = [
        SessionAssignment(_uid(100), 0, _uid(1), date(2026, 5, 4), 480, 570, _uid(10), [1]),
        SessionAssignment(_uid(100), 1, _uid(1), date(2026, 5, 6), 480, 570, _uid(10), [1]),
    ]
    bd = evaluate_soft_objective(
        assigns, {t.teacher_id: t for t in teachers}, {r.room_id: r for r in rooms}, {c.class_id: c for c in classes}, cfg, op
    )
    assert bd.z_core >= 0.0
    assert bd.z_total == pytest.approx(bd.z_core, abs=1e-6)


# ── CP-SAT CSOP Tests ────────────────────────────────────────────────────────

def test_cpsat_csop_hc9_and_changeover_buffer():
    teachers, rooms, classes, op, dr = _base_entities()
    classes[0].teacher_quota = {"native": {"min": 1, "max": 1}, "local": {"min": 1, "max": 1}}
    classes[0].weekly_pattern = "mon_wed_fri"
    classes[0].enforce_same_start_time = True

    cfg = ScheduleConfig(time_limit_seconds=10.0)
    res = CPSATScheduleSolver.from_csop(classes, rooms, teachers, op, cfg, dr).solve_csop()
    assert res.solver_status in ("OPTIMAL", "FEASIBLE")
    assert res.hard_violations == 0
    assert res.optimality_gap is not None


def test_cpsat_csop_infeasible_returns_infeasible_status():
    teachers, rooms, classes, op, dr = _base_entities()
    classes[0].current_students = 999  # Exceeds all room capacities
    res = CPSATScheduleSolver.from_csop(classes, rooms, teachers, op, ScheduleConfig(), dr).solve_csop()
    assert res.solver_status == "INFEASIBLE"
    assert res.assignments == []


# ── GA CSOP & Hybrid Tests ───────────────────────────────────────────────────

def test_ga_csop_feasible_and_no_feasible():
    teachers, rooms, classes, op, dr = _base_entities()
    cfg = ScheduleConfig(population_size=20, generations=30, time_limit_seconds=5.0)
    res = run_ga_csop(classes, rooms, teachers, op, cfg, dr)
    assert res.solver_status == "FEASIBLE"
    assert res.hard_violations == 0

    # Impossible constraint -> INFEASIBLE (empty room domain)
    classes[0].current_students = 999
    res_inf = run_ga_csop(classes, rooms, teachers, op, ScheduleConfig(population_size=10, generations=10, time_limit_seconds=2.0), dr)
    assert res_inf.solver_status == "INFEASIBLE"
    assert res_inf.hard_violations > 0


def test_hybrid_seq_and_hybrid_sel():
    teachers, rooms, classes, op, dr = _base_entities()
    cfg = ScheduleConfig(population_size=16, generations=25, time_limit_seconds=8.0, elite_k=2, elite_repair_period=10, lns_time_limit_seconds=1.5)

    res_seq = run_hybrid_seq(classes, rooms, teachers, op, cfg, dr)
    assert res_seq.solver_status in ("OPTIMAL", "FEASIBLE")
    assert res_seq.hard_violations == 0
    assert res_seq.runtime_total > 0

    res_sel = run_hybrid_sel(classes, rooms, teachers, op, cfg, dr)
    assert res_sel.solver_status == "FEASIBLE"
    assert res_sel.hard_violations == 0
    assert res_sel.cpsat_call_count >= 1


# ── STALE_INPUT Detection Test ───────────────────────────────────────────────

def test_apply_ga_proposal_detects_stale_input():
    run_id = uuid.uuid4()
    mock_run = MagicMock(spec=GARun)
    mock_run.id = run_id
    mock_run.status = GARunStatus.COMPLETED
    mock_run.hard_violations = 0
    mock_run.start_date = date(2026, 5, 4)
    mock_run.end_date = date(2026, 5, 10)
    mock_run.class_ids = None
    mock_run.input_version = "old_hash_value"
    mock_run.input_snapshot = {
        "start_date": "2026-05-04",
        "end_date": "2026-05-10",
        "classes": [{"id": "c1", "teacher_id": "t1", "current_students": 15, "sessions_per_week": 2, "weekly_pattern": None}],
        "rooms": [],
        "unavailability_count": 0,
    }

    mock_db = MagicMock()
    new_snap = {
        "start_date": "2026-05-04",
        "end_date": "2026-05-10",
        "classes": [{"id": "c1", "teacher_id": "t2", "current_students": 15, "sessions_per_week": 2, "weekly_pattern": None}],
        "rooms": [],
        "unavailability_count": 0,
    }

    with patch("app.services.schedule.ga_service.schedule_apply_repository") as mock_repo, \
         patch.object(ga_schedule_service, "_build_input_snapshot", return_value=(new_snap, "new_hash_value")):
        mock_repo.get_run_for_update.return_value = mock_run
        with pytest.raises(HTTPException) as exc_info:
            ga_schedule_service.apply_ga_proposal(mock_db, run_id)
        assert exc_info.value.status_code == 409
        assert exc_info.value.detail["code"] == "STALE_INPUT"
        assert "changed_classes" in exc_info.value.detail["diff"]
