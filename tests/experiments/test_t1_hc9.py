"""
T1a - T1f: Kiem thu HC9 theo lop trong cua so lich (P1).
"""
from __future__ import annotations

import random
import uuid
from datetime import date, timedelta
from typing import Dict, List, Tuple

import pytest

from app.services.schedule.cp_sat_solver import CPSATScheduleSolver
from app.services.schedule.evaluator import validate_hard_constraints
from app.services.schedule.ga_csop import _repair_csop_individual
from app.services.schedule.models import (
    ClassInput,
    OperatingHoursConfig,
    RoomInput,
    ScheduleConfig,
    SessionAssignment,
    TeacherInput,
)


def _make_base_entities(
    n_native: int = 2,
    n_local: int = 2,
    sessions_per_week: int = 3,
    teacher_quota: Dict[str, Dict[str, int]] | None = None,
) -> Tuple[List[TeacherInput], List[RoomInput], ClassInput, OperatingHoursConfig]:
    teachers: List[TeacherInput] = []
    for i in range(n_native):
        teachers.append(
            TeacherInput(
                teacher_id=uuid.UUID(int=100 + i),
                name=f"Native-{i}",
                teacher_type="native",
                max_daily_minutes=360,
                max_weekly_minutes=1440,
            )
        )
    for i in range(n_local):
        teachers.append(
            TeacherInput(
                teacher_id=uuid.UUID(int=200 + i),
                name=f"Local-{i}",
                teacher_type="local",
                max_daily_minutes=360,
                max_weekly_minutes=1440,
            )
        )
    rooms = [
        RoomInput(room_id=uuid.UUID(int=300), name="R1", capacity=20),
        RoomInput(room_id=uuid.UUID(int=301), name="R2", capacity=20),
    ]
    cls = ClassInput(
        class_id=uuid.UUID(int=400),
        class_name="Comm-01",
        eligible_teacher_ids=[t.teacher_id for t in teachers],
        current_students=12,
        max_students=20,
        sessions_per_week=sessions_per_week,
        session_duration_minutes=90,
        weekly_pattern="mon_wed_fri",
        teacher_quota=teacher_quota or {"native": {"min": 4, "max": 6}, "local": {"min": 6, "max": 8}},
    )
    op_hours = OperatingHoursConfig(
        open_minute=480,
        close_minute=1290,
        break_windows=[],
        grid_step_minutes=15,
        scheduling_mode="flexible",
    )
    return teachers, rooms, cls, op_hours


def _make_12_sessions(
    cls: ClassInput,
    teachers: List[TeacherInput],
    room: RoomInput,
    start_monday: date,
    n_native_sessions: int,
) -> List[SessionAssignment]:
    natives = [t for t in teachers if t.teacher_type == "native"]
    locals_ = [t for t in teachers if t.teacher_type == "local"]
    # 12 sessions across 4 weeks on Mon, Wed, Fri
    dates: List[date] = []
    d = start_monday
    while len(dates) < 12:
        if d.weekday() in (0, 2, 4):
            dates.append(d)
        d += timedelta(days=1)

    assigns: List[SessionAssignment] = []
    for idx, sd in enumerate(dates):
        t = natives[idx % len(natives)] if idx < n_native_sessions else locals_[idx % len(locals_)]
        assigns.append(
            SessionAssignment(
                class_id=cls.class_id,
                session_index=idx,
                teacher_id=t.teacher_id,
                session_date=sd,
                start_minute=540,
                end_minute=630,
                room_id=room.room_id,
            )
        )
    return assigns


@pytest.mark.parametrize(
    "n_native,expected_hc9",
    [
        (4, 0),  # N_min
        (3, 2),  # N_min - 1 (native thieu 1, local vuot 1 -> 2 vi pham HC9)
        (6, 0),  # N_max
        (7, 2),  # N_max + 1 (native vuot 1, local thieu 1 -> 2 vi pham HC9)
    ],
)
def test_t1a_hc9_boundary(n_native: int, expected_hc9: int):
    """T1a: Kiem tra bien HC9 (N_min, N_min-1, N_max, N_max+1) tren toan cua so 4 tuan."""
    teachers, rooms, cls, op_hours = _make_base_entities()
    t_map = {t.teacher_id: t for t in teachers}
    r_map = {r.room_id: r for r in rooms}
    c_map = {cls.class_id: cls}
    start = date(2026, 5, 4)  # Monday
    end = start + timedelta(days=27)

    assigns = _make_12_sessions(cls, teachers, rooms[0], start, n_native)
    n_viol, details = validate_hard_constraints(assigns, t_map, r_map, c_map, op_hours, (start, end))
    hc9_viol = [v for v in details if v["constraint"] == "HC9"]
    assert n_viol == expected_hc9
    assert len(hc9_viol) == expected_hc9


def test_t1b_hc9_window_independent_of_iso_weeks():
    """T1b: 12 buoi trai 4 tuan, doi ngay bat dau cua so khong lam doi verdict HC9."""
    teachers, rooms, cls, op_hours = _make_base_entities()
    t_map = {t.teacher_id: t for t in teachers}
    r_map = {r.room_id: r for r in rooms}
    c_map = {cls.class_id: cls}

    # Dat 4 buoi dau toan Native (tuan 1-2), 8 buoi sau toan Local (tuan 2-4): tong = 4 Native, 8 Local -> hop le [4,6], [6,8]
    for start in (date(2026, 5, 4), date(2026, 5, 6)):  # Monday vs Wednesday
        end = start + timedelta(days=27)
        assigns = _make_12_sessions(cls, teachers, rooms[0], start, n_native_sessions=4)
        n_viol, details = validate_hard_constraints(assigns, t_map, r_map, c_map, op_hours, (start, end))
        hc9_viol = [v for v in details if v["constraint"] == "HC9"]
        assert len(hc9_viol) == 0, f"Unexpected HC9 violation for start={start}: {hc9_viol}"
        assert n_viol == 0


def test_t1c_hc9_missing_qualified_teacher_conflict():
    """T1c: Lop co N_min(Native) > 0 nhung khong co giao vien Native du dieu kien phai bi bao xung dot."""
    from app.services.schedule.evaluator import validate_hc9_input_data

    teachers, _, cls, _ = _make_base_entities(n_native=0, n_local=2)
    t_map = {t.teacher_id: t for t in teachers}
    errors, weak_classes = validate_hc9_input_data({cls.class_id: cls}, t_map, total_sessions_by_class={cls.class_id: 12})
    assert len(errors) > 0
    assert weak_classes == []


def test_t1d_hc9_differential_evaluator_vs_cpsat():
    """T1d: Sinh >= 200 lich nho ngau nhien (co va khong vi pham HC9), so verdict giua evaluator va CP-SAT."""
    rng = random.Random(202612)
    teachers, rooms, cls, op_hours = _make_base_entities(
        n_native=2,
        n_local=2,
        sessions_per_week=3,
        teacher_quota={"native": {"min": 1, "max": 2}, "local": {"min": 1, "max": 2}},
    )
    # 1 tuan (3 buoi) hoac 2 tuan (6 buoi) - dung 1 tuan 3 buoi xuyen bien tuan (Thu 6, Thu 2, Thu 4)
    start = date(2026, 5, 8)  # Friday -> crosses ISO week boundary into next week!
    end = start + timedelta(days=6)
    dates = [date(2026, 5, 8), date(2026, 5, 11), date(2026, 5, 13)]  # Fri, Mon, Wed

    t_map = {t.teacher_id: t for t in teachers}
    r_map = {r.room_id: r for r in rooms}
    c_map = {cls.class_id: cls}
    cfg = ScheduleConfig(time_limit_seconds=5.0, num_search_workers=1)

    for trial in range(200):
        assigns: List[SessionAssignment] = []
        for idx, sd in enumerate(dates):
            t = rng.choice(teachers)
            assigns.append(
                SessionAssignment(
                    class_id=cls.class_id,
                    session_index=idx,
                    teacher_id=t.teacher_id,
                    session_date=sd,
                    start_minute=540,
                    end_minute=630,
                    room_id=rooms[0].room_id,
                )
            )
        n_viol, _ = validate_hard_constraints(assigns, t_map, r_map, c_map, op_hours, (start, end))
        eval_feasible = n_viol == 0

        solver = CPSATScheduleSolver.from_csop([cls], rooms, teachers, op_hours, cfg, (start, end))
        cp_res = solver.solve_csop(
            max_time_in_seconds=2.0,
            fixed_assignments=assigns,
            free_session_keys=set(),
        )
        cp_feasible = cp_res.solver_status in ("OPTIMAL", "FEASIBLE")
        assert eval_feasible == cp_feasible, (
            f"Trial {trial}: eval_feasible={eval_feasible} (n_viol={n_viol}) != cp_feasible={cp_feasible}"
        )


def test_t1e_hc9_repair_restores_or_reports():
    """T1e: Sau _repair_csop_individual, ca the phai het vi pham HC9."""
    teachers, rooms, cls, op_hours = _make_base_entities(
        n_native=2,
        n_local=2,
        sessions_per_week=3,
        teacher_quota={"native": {"min": 2, "max": 2}, "local": {"min": 1, "max": 1}},
    )
    start = date(2026, 5, 4)
    end = start + timedelta(days=6)
    all_dates = [start + timedelta(days=i) for i in range(7)]
    dates = [date(2026, 5, 4), date(2026, 5, 6), date(2026, 5, 8)]

    # Tao ca the co 3 giao vien Local (vi pham HC9: native=0 < 2, local=3 > 1)
    locals_ = [t for t in teachers if t.teacher_type == "local"]
    ind = [
        SessionAssignment(
            class_id=cls.class_id,
            session_index=idx,
            teacher_id=locals_[0].teacher_id,
            session_date=sd,
            start_minute=540,
            end_minute=630,
            room_id=rooms[0].room_id,
        )
        for idx, sd in enumerate(dates)
    ]

    t_map = {t.teacher_id: t for t in teachers}
    r_map = {r.room_id: r for r in rooms}
    c_map = {cls.class_id: cls}

    _repair_csop_individual(ind, c_map, t_map, r_map, op_hours, all_dates)
    n_viol, details = validate_hard_constraints(ind, t_map, r_map, c_map, op_hours, (start, end))
    assert n_viol == 0, f"Expected 0 violations after HC9 repair, got: {details}"


def test_t1f_hc9_fix_and_optimize_counts_fixed_sessions():
    """T1f: Trong co-dinh-va-toi-uu, cac buoi co dinh phai duoc tinh vao m_c(l) tren toan cua so."""
    teachers, rooms, cls, op_hours = _make_base_entities(
        n_native=1,
        n_local=1,
        sessions_per_week=3,
        teacher_quota={"native": {"min": 1, "max": 1}, "local": {"min": 2, "max": 2}},
    )
    native = [t for t in teachers if t.teacher_type == "native"][0]
    local = [t for t in teachers if t.teacher_type == "local"][0]

    start = date(2026, 5, 8)  # Fri, Mon, Wed (crosses ISO week boundary)
    end = start + timedelta(days=6)
    dates = [date(2026, 5, 8), date(2026, 5, 11), date(2026, 5, 13)]

    # Co dinh 1 buoi dau la Native (o tuan ISO cu), chi mo khoa 2 buoi sau (o tuan ISO moi)
    # CP-SAT phai tinh buoi co dinh la Native => 2 buoi sau bat buoc phai la Local!
    fixed = [
        SessionAssignment(cls.class_id, 0, native.teacher_id, dates[0], 540, 630, rooms[0].room_id),
        SessionAssignment(cls.class_id, 1, native.teacher_id, dates[1], 540, 630, rooms[0].room_id),
        SessionAssignment(cls.class_id, 2, native.teacher_id, dates[2], 540, 630, rooms[0].room_id),
    ]
    cfg = ScheduleConfig(time_limit_seconds=5.0, num_search_workers=1)
    solver = CPSATScheduleSolver.from_csop([cls], rooms, teachers, op_hours, cfg, (start, end))
    res = solver.solve_csop(
        max_time_in_seconds=3.0,
        fixed_assignments=fixed,
        free_session_keys={(cls.class_id, 1), (cls.class_id, 2)},
    )
    assert res.solver_status in ("OPTIMAL", "FEASIBLE")
    t_map = {t.teacher_id: t for t in teachers}
    native_count = sum(1 for a in res.assignments if t_map[a.teacher_id].teacher_type == "native")
    assert native_count == 1
