"""
T4: Kiem thu tach seed (solver_seed) va num_search_workers trong ScheduleConfig.
"""
from __future__ import annotations

import uuid
from datetime import date, timedelta

from app.services.schedule.cp_sat_solver import CPSATScheduleSolver
from app.services.schedule.ga_csop import run_ga_csop
from app.services.schedule.models import (
    ClassInput,
    OperatingHoursConfig,
    RoomInput,
    ScheduleConfig,
    TeacherInput,
)


def _sample_data():
    teachers = [
        TeacherInput(teacher_id=uuid.UUID(int=1), name="T1", teacher_type="native", max_daily_minutes=360, max_weekly_minutes=1440),
        TeacherInput(teacher_id=uuid.UUID(int=2), name="T2", teacher_type="local", max_daily_minutes=360, max_weekly_minutes=1440),
        TeacherInput(teacher_id=uuid.UUID(int=3), name="T3", teacher_type="local", max_daily_minutes=360, max_weekly_minutes=1440),
    ]
    rooms = [
        RoomInput(room_id=uuid.UUID(int=10), name="R1", capacity=20),
        RoomInput(room_id=uuid.UUID(int=11), name="R2", capacity=25),
    ]
    classes = [
        ClassInput(
            class_id=uuid.UUID(int=20 + i),
            class_name=f"C{i}",
            eligible_teacher_ids=[t.teacher_id for t in teachers],
            current_students=12,
            max_students=20,
            sessions_per_week=2,
            session_duration_minutes=90,
            weekly_pattern="mon_wed_fri",
        )
        for i in range(3)
    ]
    op_hours = OperatingHoursConfig(open_minute=480, close_minute=1290, break_windows=[], scheduling_mode="flexible")
    start = date(2026, 5, 4)
    end = start + timedelta(days=6)
    return classes, rooms, teachers, op_hours, (start, end)


def test_t4_ga_reproducible_with_solver_seed():
    classes, rooms, teachers, op_hours, date_range = _sample_data()
    cfg1 = ScheduleConfig(population_size=20, generations=20, time_limit_seconds=5.0, solver_seed=101)
    cfg2 = ScheduleConfig(population_size=20, generations=20, time_limit_seconds=5.0, solver_seed=101)
    res1 = run_ga_csop(classes, rooms, teachers, op_hours, cfg1, date_range)
    res2 = run_ga_csop(classes, rooms, teachers, op_hours, cfg2, date_range)

    assert res1.objective_z == res2.objective_z
    sig1 = [(a.class_id, a.session_index, a.teacher_id, a.session_date, a.start_minute, a.room_id) for a in res1.assignments]
    sig2 = [(a.class_id, a.session_index, a.teacher_id, a.session_date, a.start_minute, a.room_id) for a in res2.assignments]
    assert sig1 == sig2


def test_t4_cpsat_num_workers_in_config_and_deterministic_single_worker():
    classes, rooms, teachers, op_hours, date_range = _sample_data()
    cfg1 = ScheduleConfig(time_limit_seconds=5.0, solver_seed=101, num_search_workers=1)
    cfg2 = ScheduleConfig(time_limit_seconds=5.0, solver_seed=101, num_search_workers=1)
    res1 = CPSATScheduleSolver.from_csop(classes, rooms, teachers, op_hours, cfg1, date_range).solve_csop(max_time_in_seconds=5.0)
    res2 = CPSATScheduleSolver.from_csop(classes, rooms, teachers, op_hours, cfg2, date_range).solve_csop(max_time_in_seconds=5.0)

    assert res1.num_search_workers == 1
    assert res1.objective_z == res2.objective_z
