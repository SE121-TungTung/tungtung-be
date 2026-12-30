"""Comprehensive unit tests for Hybrid GA + CP-SAT Solvers (HYBRID_SEQ, HYBRID_SEL, legacy)."""
from __future__ import annotations

from datetime import date, time
from unittest.mock import MagicMock, patch
from uuid import uuid4

from app.services.schedule.genetic_algorithm import (
    GAClassInput,
    GAConfig,
    GAConstraintInput,
    GARoomInput,
    TimeSlotConfig,
)
from app.services.schedule.hybrid_solver import run_hybrid, run_hybrid_sel, run_hybrid_seq
from app.services.schedule.models import (
    ClassInput,
    OperatingHoursConfig,
    RoomInput,
    ScheduleConfig,
    SessionAssignment,
    SolverResult,
    TeacherInput,
)


def _base_entities(enforce_same_start: bool = False):
    t1 = TeacherInput(teacher_id=uuid4(), name="Native-1", teacher_type="native", max_daily_minutes=240, max_weekly_minutes=900)
    t2 = TeacherInput(teacher_id=uuid4(), name="Local-1", teacher_type="local", max_daily_minutes=240, max_weekly_minutes=900)
    r1 = RoomInput(room_id=uuid4(), name="R-101", capacity=30, room_type="classroom")
    r2 = RoomInput(room_id=uuid4(), name="R-102", capacity=30, room_type="classroom")
    c1 = ClassInput(
        class_id=uuid4(),
        class_name="IELTS-A",
        eligible_teacher_ids=[t1.teacher_id, t2.teacher_id],
        current_students=15,
        max_students=25,
        sessions_per_week=2,
        session_duration_minutes=90,
        enforce_same_start_time=enforce_same_start,
    )
    op = OperatingHoursConfig(scheduling_mode="fixed_slot")
    dr = (date(2026, 5, 4), date(2026, 5, 17))
    return [t1, t2], [r1, r2], [c1], op, dr


class TestHybridSeq:
    def test_hybrid_seq_feasible_warm_start_and_trace(self):
        teachers, rooms, classes, op, dr = _base_entities()
        cfg = ScheduleConfig(
            population_size=12,
            generations=15,
            time_limit_seconds=6.0,
            solver_seed=42,
        )
        res = run_hybrid_seq(classes, rooms, teachers, op, cfg, dr)
        assert res.solver_status in ("OPTIMAL", "FEASIBLE")
        assert res.hard_violations == 0
        assert res.hint_used is True
        assert res.runtime_total > 0
        assert len(res.assignments) == 4
        assert any(pt.get("phase") == "cpsat" for pt in res.trace)

    def test_hybrid_seq_infeasible_empty_domain(self):
        teachers, rooms, classes, op, dr = _base_entities()
        classes[0].current_students = 999
        cfg = ScheduleConfig(population_size=8, generations=5, time_limit_seconds=3.0)
        res = run_hybrid_seq(classes, rooms, teachers, op, cfg, dr)
        assert res.solver_status == "INFEASIBLE"
        assert res.assignments == []

    def test_hybrid_seq_fallback_to_feasible_ga_seed_when_cpsat_unknown(self):
        teachers, rooms, classes, op, dr = _base_entities()
        cfg = ScheduleConfig(population_size=10, generations=10, time_limit_seconds=5.0, solver_seed=42)
        fake_cp = SolverResult(assignments=[], solver_status="UNKNOWN", runtime_cpsat=0.2)
        mock_solver = MagicMock()
        mock_solver.solve_csop.return_value = fake_cp
        with patch("app.services.schedule.hybrid_solver.CPSATScheduleSolver.from_csop", return_value=mock_solver):
            res = run_hybrid_seq(classes, rooms, teachers, op, cfg, dr)
        assert res.solver_status == "FEASIBLE"
        assert res.hint_used is True
        assert res.cpsat_call_count == 1

    def test_hybrid_seq_returns_no_feasible_when_both_fail(self):
        teachers, rooms, classes, op, dr = _base_entities()
        cfg = ScheduleConfig(population_size=6, generations=3, time_limit_seconds=3.0, solver_seed=42)
        fake_ga = SolverResult(assignments=[], solver_status="NO_FEASIBLE", hard_violations=2, runtime_total=0.1)
        fake_cp = SolverResult(assignments=[], solver_status="UNKNOWN", runtime_cpsat=0.1)
        mock_solver = MagicMock()
        mock_solver.solve_csop.return_value = fake_cp
        with (
            patch("app.services.schedule.hybrid_solver.run_ga_csop", return_value=fake_ga),
            patch("app.services.schedule.hybrid_solver.CPSATScheduleSolver.from_csop", return_value=mock_solver),
        ):
            res = run_hybrid_seq(classes, rooms, teachers, op, cfg, dr)
        assert res.solver_status == "NO_FEASIBLE"
        assert res.hint_used is False
        assert res.cpsat_call_count == 1


class TestHybridSel:
    def test_hybrid_sel_empty_and_infeasible_inputs(self):
        teachers, rooms, classes, op, dr = _base_entities()
        assert run_hybrid_sel([], rooms, teachers, op, ScheduleConfig(), dr).solver_status == "NO_FEASIBLE"
        classes[0].current_students = 999
        assert run_hybrid_sel(classes, rooms, teachers, op, ScheduleConfig(), dr).solver_status == "INFEASIBLE"

    def test_hybrid_sel_memetic_lns_and_flags(self):
        teachers, rooms, classes, op, dr = _base_entities(enforce_same_start=True)
        cfg = ScheduleConfig(
            population_size=8,
            generations=3,
            time_limit_seconds=8.0,
            elite_k=2,
            elite_repair_period=1,
            lns_window_days=3,
            lns_time_limit_seconds=1.0,
            mutation_rate=0.9,
            solver_seed=42,
        )
        res = run_hybrid_sel(classes, rooms, teachers, op, cfg, dr)
        assert res.solver_status == "FEASIBLE"
        assert res.hard_violations == 0
        assert res.cpsat_call_count >= 1
        assert len(res.sel_calls) == res.cpsat_call_count
        assert res.rho_free_mean is not None

        # Test budget stop, record_only, enable_repair=False, enable_adaptive_mutation=False
        cfg_alt = ScheduleConfig(
            population_size=6,
            generations=5,
            time_limit_seconds=2.5,
            elite_k=1,
            elite_repair_period=1,
            lns_time_limit_seconds=0.5,
            mutation_rate=0.8,
            enable_repair=False,
            enable_adaptive_mutation=False,
            hint_direction="record_only",
            solver_seed=42,
        )
        res_alt = run_hybrid_sel(classes, rooms, teachers, op, cfg_alt, dr)
        assert res_alt.solver_status in ("FEASIBLE", "NO_FEASIBLE")
        assert res_alt.generations_run >= 1

    def test_hybrid_sel_budget_exhausted_immediately(self):
        teachers, rooms, classes, op, dr = _base_entities()
        cfg = ScheduleConfig(
            population_size=4,
            generations=5000,
            time_limit_seconds=0.05,
            solver_seed=42,
        )
        res = run_hybrid_sel(classes, rooms, teachers, op, cfg, dr)
        assert res.ga_stop_reason == "budget"

    def test_hybrid_sel_accepts_improved_lns_solution(self):
        teachers, rooms, classes, op, dr = _base_entities()
        cfg = ScheduleConfig(
            population_size=6,
            generations=3,
            time_limit_seconds=6.0,
            elite_k=1,
            elite_repair_period=1,
            lns_time_limit_seconds=0.5,
            solver_seed=42,
        )
        dummy_assign = SessionAssignment(
            class_id=classes[0].class_id,
            session_index=0,
            teacher_id=teachers[0].teacher_id,
            session_date=dr[0],
            start_minute=480,
            end_minute=570,
            room_id=rooms[0].room_id,
            time_slots=[1],
        )
        fake_lns = SolverResult(assignments=[dummy_assign], solver_status="OPTIMAL", runtime_cpsat=0.1)
        mock_solver = MagicMock()
        mock_solver.solve_csop.return_value = fake_lns
        with (
            patch("app.services.schedule.hybrid_solver.CPSATScheduleSolver.from_csop", return_value=mock_solver),
            patch(
                "app.services.schedule.hybrid_solver._evaluate_csop_individual",
                side_effect=lambda ind, *a, **k: (100.0 if len(ind) == 1 else 1.0, 0, MagicMock(z_total=0.1 if len(ind) == 1 else 1.0)),
            ),
        ):
            res = run_hybrid_sel(classes, rooms, teachers, op, cfg, dr)
        assert res.population_updated_by_cpsat is True
        assert any(c["accepted"] for c in res.sel_calls)


def test_legacy_run_hybrid_wrapper():
    tid = uuid4()
    rid = uuid4()
    cid = uuid4()
    classes = [
        GAClassInput(
            class_id=cid,
            class_name="Legacy-1",
            teacher_id=tid,
            room_id=rid,
            max_students=20,
            sessions_per_week=2,
            preferred_slots=[],
            unavailable_slots=[],
            current_students=10,
        )
    ]
    rooms = [GARoomInput(room_id=rid, name="R1", capacity=20)]
    constraints = GAConstraintInput()
    config = GAConfig(population_size=8, generations=5)
    slots = [
        TimeSlotConfig(slot_number=1, start_time=time(8, 0), end_time=time(9, 30)),
        TimeSlotConfig(slot_number=2, start_time=time(10, 0), end_time=time(11, 30)),
    ]
    dr = (date(2026, 5, 4), date(2026, 5, 17))
    res = run_hybrid(classes, rooms, constraints, config, slots, dr, ga_max_generations=5, cp_sat_max_time=3)
    assert res.solver_status in ("OPTIMAL", "FEASIBLE")
    assert len(res.best_individual) == 4
