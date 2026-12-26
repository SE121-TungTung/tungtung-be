"""
T7: Kiem thu ngan sach dong ho tong (runtime_total <= 1.05 * T) va Hybrid-Seq stop reason.
"""
from __future__ import annotations

import uuid
from datetime import date, timedelta

import pytest

from app.services.schedule.cp_sat_solver import CPSATScheduleSolver
from app.services.schedule.ga_csop import run_ga_csop
from app.services.schedule.hybrid_solver import run_hybrid_sel, run_hybrid_seq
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
    ]
    rooms = [RoomInput(room_id=uuid.UUID(int=10), name="R1", capacity=20)]
    classes = [
        ClassInput(
            class_id=uuid.UUID(int=20 + i),
            class_name=f"C{i}",
            eligible_teacher_ids=[t.teacher_id for t in teachers],
            current_students=10,
            max_students=20,
            sessions_per_week=2,
            session_duration_minutes=90,
            weekly_pattern="mon_wed_fri",
        )
        for i in range(2)
    ]
    op_hours = OperatingHoursConfig(open_minute=480, close_minute=1290, break_windows=[], scheduling_mode="flexible")
    start = date(2026, 5, 4)
    end = start + timedelta(days=6)
    return classes, rooms, teachers, op_hours, (start, end)


@pytest.mark.parametrize("alg", ["GA", "CP_SAT", "HYBRID_SEQ", "HYBRID_SEL"])
def test_t7_wall_clock_budget_respected(alg: str):
    classes, rooms, teachers, op_hours, date_range = _sample_data()
    T = 4.0
    cfg = ScheduleConfig(
        population_size=20,
        generations=50,
        time_limit_seconds=T,
        elite_repair_period=5,
        elite_k=2,
        solver_seed=101,
        num_search_workers=1,
    )
    if alg == "GA":
        res = run_ga_csop(classes, rooms, teachers, op_hours, cfg, date_range)
    elif alg == "CP_SAT":
        res = CPSATScheduleSolver.from_csop(classes, rooms, teachers, op_hours, cfg, date_range).solve_csop(max_time_in_seconds=T)
    elif alg == "HYBRID_SEQ":
        res = run_hybrid_seq(classes, rooms, teachers, op_hours, cfg, date_range, ga_budget_ratio=0.2)
    else:
        res = run_hybrid_sel(classes, rooms, teachers, op_hours, cfg, date_range)

    assert res.runtime_total <= 1.05 * T

    if alg == "HYBRID_SEQ":
        assert res.ga_stop_reason in ("first_feasible", "max_generations", "budget", "early_convergence")
        assert isinstance(res.hint_used, bool)
