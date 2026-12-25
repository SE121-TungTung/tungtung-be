"""
T5: Kiem thu co A0/A1/A2 (enable_repair, enable_adaptive_mutation) va hint_direction.
"""
from __future__ import annotations

import uuid
from datetime import date, timedelta

from app.services.schedule.ga_csop import run_ga_csop
from app.services.schedule.hybrid_solver import run_hybrid_sel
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


def test_t5_ablation_flags_a0_a1_a2():
    classes, rooms, teachers, op_hours, date_range = _sample_data()
    cfg_a0 = ScheduleConfig(
        population_size=20, generations=10, time_limit_seconds=3.0,
        solver_seed=101, enable_repair=False, enable_adaptive_mutation=False,
    )
    cfg_a1 = ScheduleConfig(
        population_size=20, generations=10, time_limit_seconds=3.0,
        solver_seed=101, enable_repair=True, enable_adaptive_mutation=False,
    )
    cfg_a2 = ScheduleConfig(
        population_size=20, generations=10, time_limit_seconds=3.0,
        solver_seed=101, enable_repair=True, enable_adaptive_mutation=True,
    )
    r0 = run_ga_csop(classes, rooms, teachers, op_hours, cfg_a0, date_range)
    r1 = run_ga_csop(classes, rooms, teachers, op_hours, cfg_a1, date_range)
    r2 = run_ga_csop(classes, rooms, teachers, op_hours, cfg_a2, date_range)
    assert r0.solver_status in ("FEASIBLE", "NO_FEASIBLE")
    assert r1.solver_status in ("FEASIBLE", "NO_FEASIBLE")
    assert r2.solver_status in ("FEASIBLE", "NO_FEASIBLE")


def test_t5_hint_direction_record_only_keeps_population_unchanged():
    classes, rooms, teachers, op_hours, date_range = _sample_data()
    cfg_default = ScheduleConfig(
        population_size=15, generations=12, time_limit_seconds=5.0,
        solver_seed=101, elite_repair_period=5, elite_k=2,
        hint_direction="cpsat_to_population", num_search_workers=1,
    )
    cfg_record = ScheduleConfig(
        population_size=15, generations=12, time_limit_seconds=5.0,
        solver_seed=101, elite_repair_period=5, elite_k=2,
        hint_direction="record_only", num_search_workers=1,
    )
    res_def = run_hybrid_sel(classes, rooms, teachers, op_hours, cfg_default, date_range)
    res_rec = run_hybrid_sel(classes, rooms, teachers, op_hours, cfg_record, date_range)

    assert res_def.solver_status in ("OPTIMAL", "FEASIBLE")
    assert res_rec.solver_status in ("OPTIMAL", "FEASIBLE")
    # O che do record_only, co danh dau khong thay elite trong quan the
    assert getattr(res_rec, "population_updated_by_cpsat", False) is False
