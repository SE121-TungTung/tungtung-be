"""
Kiem thu doi chung tuong duong giua ma hoa tach bien (Muc 2 muc 5.5) va evaluator/mo hinh cu.
"""
from __future__ import annotations

import uuid
from datetime import date, timedelta

import pytest

from app.services.schedule.cp_sat_solver import CPSATScheduleSolver
from app.services.schedule.evaluator import validate_hard_constraints
from app.services.schedule.models import (
    ClassInput,
    OperatingHoursConfig,
    RoomInput,
    ScheduleConfig,
    SessionAssignment,
    TeacherInput,
    UnavailabilityWindow,
)


def _equiv_instance(mode: str = "flexible"):
    teachers = [
        TeacherInput(
            teacher_id=uuid.UUID(int=1),
            name="Native-1",
            teacher_type="native",
            max_daily_minutes=180,
            max_weekly_minutes=360,
            preferred_time_period="morning",
            unavailability_windows=[UnavailabilityWindow(day_of_week=0, start_minute=480, end_minute=600)],
        ),
        TeacherInput(
            teacher_id=uuid.UUID(int=2),
            name="Local-1",
            teacher_type="local",
            max_daily_minutes=240,
            max_weekly_minutes=480,
            preferred_time_period="evening",
        ),
    ]
    rooms = [
        RoomInput(
            room_id=uuid.UUID(int=10),
            name="R1",
            capacity=16,
            changeover_buffer_minutes=15,
            unavailability_windows=[UnavailabilityWindow(day_of_week=2, start_minute=1080, end_minute=1290)],
        ),
        RoomInput(room_id=uuid.UUID(int=11), name="R2", capacity=20),
    ]
    classes = [
        ClassInput(
            class_id=uuid.UUID(int=20),
            class_name="C1",
            eligible_teacher_ids=[t.teacher_id for t in teachers],
            current_students=14,
            max_students=16,
            sessions_per_week=2,
            session_duration_minutes=90,
            weekly_pattern="mon_wed_fri",
            enforce_same_start_time=True,
            teacher_quota={"native": {"min": 1, "max": 1}, "local": {"min": 1, "max": 1}},
            preferred_time_period="morning",
        ),
        ClassInput(
            class_id=uuid.UUID(int=21),
            class_name="C2",
            eligible_teacher_ids=[t.teacher_id for t in teachers],
            current_students=18,
            max_students=20,
            sessions_per_week=2,
            session_duration_minutes=90,
            weekly_pattern="tue_thu_sat",
            teacher_quota={"native": {"min": 1, "max": 1}, "local": {"min": 1, "max": 1}},
            preferred_time_period="evening",
        ),
    ]
    op_hours = OperatingHoursConfig(
        open_minute=480,
        close_minute=1290,
        break_windows=[(720, 780)],
        grid_step_minutes=15,
        scheduling_mode=mode,
    )
    start = date(2026, 5, 4)
    end = start + timedelta(days=6)
    return classes, rooms, teachers, op_hours, (start, end)


@pytest.mark.parametrize("mode", ["fixed_slot", "flexible"])
def test_t8_factored_encoding_optimal_feasible_and_hc_valid(mode: str):
    classes, rooms, teachers, op_hours, date_range = _equiv_instance(mode)
    cfg = ScheduleConfig(time_limit_seconds=10.0, solver_seed=42, num_search_workers=1)
    solver = CPSATScheduleSolver.from_csop(classes, rooms, teachers, op_hours, cfg, date_range)
    res = solver.solve_csop(max_time_in_seconds=10.0)

    assert res.solver_status in ("OPTIMAL", "FEASIBLE")
    assert res.hard_violations == 0

    t_map = {t.teacher_id: t for t in teachers}
    r_map = {r.room_id: r for r in rooms}
    c_map = {c.class_id: c for c in classes}
    n_viol, details = validate_hard_constraints(res.assignments, t_map, r_map, c_map, op_hours, date_range)
    assert n_viol == 0, f"Hard violations: {details}"
    # enforce_same_start_time on C1
    c1_starts = {a.start_minute for a in res.assignments if a.class_id == uuid.UUID(int=20)}
    assert len(c1_starts) == 1
