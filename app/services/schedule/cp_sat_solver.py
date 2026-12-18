"""
Google OR-Tools CP-SAT Schedule Solver (5D CSOP with Interval Variables)
========================================================================
Rebuilt to match the Mathematical Modeling Report:
- 5D decision space (s, q, d, h, r)
- NewOptionalIntervalVar + AddNoOverlap for HC3, HC4, HC6 (with changeover buffer θ_room)
- Full HC1-HC9 enforcement (weekly patterns, uniform start time, daily/weekly caps,
  unavailability, equipment/room type, operating hours/breaks, native/local quotas)
- Normalized Z_core objective + exact post-solve evaluator verification
- SolutionCallback for time_to_first_feasible
- Distinct solver statuses: OPTIMAL | FEASIBLE | INFEASIBLE | UNKNOWN (never raises on UNKNOWN)
- Supports warm-start hints (HYBRID_SEQ) and LNS Fix-and-Optimize subproblems (HYBRID_SEL)
- Preserves legacy CPSATScheduleSolver(classes, rooms, constraints, config, ts, date_range) API.
"""
from __future__ import annotations

import logging
import time as _time
from collections import defaultdict
from datetime import date, timedelta
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
from uuid import UUID

import ortools
from ortools.sat.python import cp_model

from app.services.schedule.evaluator import (
    PERIOD_MINUTE_RANGES,
    _window_blocks_assignment,
    evaluate_room_metrics,
    evaluate_soft_objective,
    validate_hard_constraints,
)
from app.services.schedule.genetic_algorithm import (
    DAYS,
    GAClassInput,
    GAConfig,
    GAConstraintInput,
    GAResult,
    GARoomInput,
    Gene,
    TimeSlotConfig,
)
from app.services.schedule.models import (
    ClassInput,
    OperatingHoursConfig,
    PenaltyBreakdown,
    RoomInput,
    ScheduleConfig,
    SessionAssignment,
    SolverResult,
    TeacherInput,
    UnavailabilityWindow,
    WEEKLY_PATTERN_DAYS,
    intervals_overlap,
    tau,
    time_to_minutes,
)

logger = logging.getLogger(__name__)

OBJ_SCALE = 1000


class _FirstSolutionCallback(cp_model.CpSolverSolutionCallback):
    """Captures wall-clock time to first feasible and anytime trace of CP-SAT solutions (K-A12)."""

    def __init__(
        self,
        start_time: float,
        candidates: Optional[List[Tuple[cp_model.IntVar, SessionAssignment, int]]] = None,
        capture_assignments: bool = True,
    ):
        super().__init__()
        self._start_time = start_time
        self._candidates = candidates or []
        self._capture_assignments = capture_assignments
        self.time_to_first_feasible: Optional[float] = None
        self.solution_count = 0
        self.raw_points: List[Dict[str, Any]] = []

    def on_solution_callback(self) -> None:
        self.solution_count += 1
        t_s = _time.perf_counter() - self._start_time
        if self.time_to_first_feasible is None:
            self.time_to_first_feasible = t_s
        obj_internal = float(self.ObjectiveValue()) / OBJ_SCALE
        if not self.raw_points or obj_internal < self.raw_points[-1]["obj_internal"] - 1e-9:
            assigns = None
            if self._capture_assignments and self._candidates:
                assigns = [tpl for x, tpl, _ in self._candidates if self.BooleanValue(x)]
            self.raw_points.append({
                "t_s": round(t_s, 4),
                "obj_internal": obj_internal,
                "assignments": assigns,
            })


def _legacy_to_csop(
    classes: List[GAClassInput],
    rooms: List[GARoomInput],
    constraints: GAConstraintInput,
    config: GAConfig,
    time_slots_config: List[TimeSlotConfig],
    date_range: Tuple[date, date],
) -> Tuple[
    List[ClassInput],
    List[RoomInput],
    List[TeacherInput],
    OperatingHoursConfig,
    ScheduleConfig,
]:
    """Adapter converting legacy GA inputs into unified CSOP dataclasses."""
    fixed_slots = {
        ts.slot_number: (time_to_minutes(ts.start_time), time_to_minutes(ts.end_time))
        for ts in time_slots_config
    }
    op_hours = OperatingHoursConfig(
        open_minute=min((s[0] for s in fixed_slots.values()), default=8 * 60),
        close_minute=max((s[1] for s in fixed_slots.values()), default=21 * 60 + 30),
        break_windows=[],  # Legacy slots already exclude breaks
        scheduling_mode="fixed_slot",
        fixed_slots=fixed_slots,
    )

    teacher_ids: Set[UUID] = {c.teacher_id for c in classes}
    teachers: List[TeacherInput] = []
    for tid in teacher_ids:
        wins: List[UnavailabilityWindow] = []
        for u_date, u_slots in constraints.teacher_unavailability.get(tid, []):
            wins.append(UnavailabilityWindow(
                specific_date=u_date,
                blocked_slots=u_slots if u_slots else None,
            ))
        teachers.append(TeacherInput(
            teacher_id=tid,
            max_daily_minutes=600,
            max_weekly_minutes=3000,
            unavailability_windows=wins,
        ))

    csop_rooms = [
        RoomInput(room_id=r.room_id, name=r.name, capacity=r.capacity)
        for r in rooms
    ]

    csop_classes = [
        ClassInput(
            class_id=c.class_id,
            class_name=c.class_name,
            eligible_teacher_ids=[c.teacher_id],
            default_teacher_id=c.teacher_id,
            preferred_room_id=c.room_id,
            current_students=c.current_students,
            max_students=c.max_students,
            sessions_per_week=c.sessions_per_week,
            session_duration_minutes=90,
            preferred_time_period=c.preferred_time_period,
            preferred_slots=c.preferred_slots,
            unavailable_slots=c.unavailable_slots,
        )
        for c in classes
    ]

    sched_config = ScheduleConfig(
        time_limit_seconds=getattr(config, "time_limit_seconds", 60.0),
    )
    return csop_classes, csop_rooms, teachers, op_hours, sched_config


class CPSATScheduleSolver:
    """
    Exact CP-SAT solver for the 5D CSOP scheduling model.
    Supports both:
    - Legacy constructor: CPSATScheduleSolver(classes, rooms, constraints, config, time_slots_config, date_range)
    - CSOP constructor: CPSATScheduleSolver.from_csop(classes, rooms, teachers, op_hours, config, date_range)
    """

    def __init__(
        self,
        classes: Optional[List[GAClassInput]] = None,
        rooms: Optional[List[GARoomInput]] = None,
        constraints: Optional[GAConstraintInput] = None,
        config: Optional[GAConfig] = None,
        time_slots_config: Optional[List[TimeSlotConfig]] = None,
        date_range: Optional[Tuple[date, date]] = None,
    ):
        self._legacy_mode = True
        self._legacy_classes = classes or []
        self._legacy_rooms = rooms or []
        self._legacy_constraints = constraints or GAConstraintInput()
        self._legacy_config = config or GAConfig()
        self._legacy_ts = time_slots_config or []
        self.date_range = date_range or (date.today(), date.today() + timedelta(days=6))

        if classes is not None and rooms is not None:
            c_cls, c_rooms, c_teachers, op_h, s_cfg = _legacy_to_csop(
                self._legacy_classes,
                self._legacy_rooms,
                self._legacy_constraints,
                self._legacy_config,
                self._legacy_ts,
                self.date_range,
            )
            self.classes = {c.class_id: c for c in c_cls}
            self.rooms = {r.room_id: r for r in c_rooms}
            self.teachers = {t.teacher_id: t for t in c_teachers}
            self.op_hours = op_h
            self.config = s_cfg
        else:
            self.classes = {}
            self.rooms = {}
            self.teachers = {}
            self.op_hours = OperatingHoursConfig()
            self.config = ScheduleConfig()

    @classmethod
    def from_csop(
        cls,
        classes: List[ClassInput],
        rooms: List[RoomInput],
        teachers: List[TeacherInput],
        op_hours: OperatingHoursConfig,
        config: ScheduleConfig,
        date_range: Tuple[date, date],
    ) -> "CPSATScheduleSolver":
        """Construct solver directly from unified 5D CSOP dataclasses."""
        inst = cls.__new__(cls)
        inst._legacy_mode = False
        inst.classes = {c.class_id: c for c in classes}
        inst.rooms = {r.room_id: r for r in rooms}
        inst.teachers = {t.teacher_id: t for t in teachers}
        inst.op_hours = op_hours
        inst.config = config
        inst.date_range = date_range
        return inst

    def _all_dates(self) -> List[date]:
        d, end = self.date_range
        out: List[date] = []
        while d <= end:
            out.append(d)
            d += timedelta(days=1)
        return out

    def _candidate_time_options(self, cls: ClassInput) -> List[Tuple[int, int, List[int]]]:
        """Valid (start_minute, end_minute, time_slots) respecting HC8."""
        opts: List[Tuple[int, int, List[int]]] = []
        if self.op_hours.scheduling_mode == "flexible":
            dur = cls.session_duration_minutes
            step = max(5, self.op_hours.grid_step_minutes)
            h = self.op_hours.open_minute
            while h + dur <= self.op_hours.close_minute:
                e = h + dur
                if not any(intervals_overlap(h, e, bs, be) for bs, be in self.op_hours.break_windows):
                    opts.append((h, e, []))
                h += step
        else:
            for s_num, (s_min, e_min) in sorted(self.op_hours.fixed_slots.items()):
                if s_min >= self.op_hours.open_minute and e_min <= self.op_hours.close_minute:
                    if not any(intervals_overlap(s_min, e_min, bs, be) for bs, be in self.op_hours.break_windows):
                        opts.append((s_min, e_min, [s_num]))
        return opts

    def solve_csop(
        self,
        max_time_in_seconds: Optional[float] = None,
        warm_start: Optional[List[SessionAssignment]] = None,
        fixed_assignments: Optional[List[SessionAssignment]] = None,
        free_session_keys: Optional[Set[Tuple[UUID, int]]] = None,
    ) -> SolverResult:
        """
        Build and solve the 5D CSOP CP-SAT model.

        Args:
            max_time_in_seconds: Wall-clock time limit.
            warm_start: Optional initial solution hints (HYBRID_SEQ).
            fixed_assignments: Optional locked sessions for LNS Fix-and-Optimize (HYBRID_SEL).
            free_session_keys: Set of (class_id, session_index) allowed to move in LNS.
        """
        t_start = _time.perf_counter()
        time_limit = float(max_time_in_seconds or self.config.time_limit_seconds or 30.0)
        all_dates = self._all_dates()
        if not self.classes or not self.rooms or not self.teachers or not all_dates:
            return SolverResult(solver_status="INFEASIBLE", runtime_total=0.0)

        ref_date = all_dates[0]
        num_weeks = max(1, (len(all_dates) + 6) // 7)

        # Build session requirements (s = (class_id, session_index))
        session_keys: List[Tuple[UUID, int]] = []
        for cid, cls in self.classes.items():
            total = max(1, cls.sessions_per_week * num_weeks)
            for idx in range(total):
                session_keys.append((cid, idx))

        # Fixed assignment lookup for LNS
        fixed_map: Dict[Tuple[UUID, int], SessionAssignment] = {}
        if fixed_assignments and free_session_keys is not None:
            for a in fixed_assignments:
                key = (a.class_id, a.session_index)
                if key not in free_session_keys:
                    fixed_map[key] = a

        # Warm-start lookup
        hint_map: Dict[Tuple[UUID, int], SessionAssignment] = {}
        if warm_start:
            for a in warm_start:
                hint_map[(a.class_id, a.session_index)] = a

        model = cp_model.CpModel()

        # Interval collectors for AddNoOverlap
        teacher_intervals: Dict[UUID, List[cp_model.IntervalVar]] = defaultdict(list)
        room_intervals: Dict[UUID, List[cp_model.IntervalVar]] = defaultdict(list)
        group_intervals: Dict[str, List[cp_model.IntervalVar]] = defaultdict(list)

        # Workload & quota collectors
        teacher_day_terms: Dict[Tuple[UUID, date], List[Tuple[cp_model.IntVar, int]]] = defaultdict(list)
        teacher_week_terms: Dict[Tuple[UUID, Tuple[int, int]], List[Tuple[cp_model.IntVar, int]]] = defaultdict(list)
        class_type_terms: Dict[Tuple[UUID, str], List[cp_model.IntVar]] = defaultdict(list)
        class_day_vars: Dict[Tuple[UUID, date], List[cp_model.IntVar]] = defaultdict(list)
        class_start_vars: Dict[Tuple[UUID, int], List[cp_model.IntVar]] = defaultdict(list)
        teacher_day_active_vars: Dict[Tuple[UUID, date], List[cp_model.IntVar]] = defaultdict(list)

        # Decision tuples: (x_var, SessionAssignment_template, soft_cost_int)
        candidates: List[Tuple[cp_model.IntVar, SessionAssignment, int]] = []
        session_vars: Dict[Tuple[UUID, int], List[cp_model.IntVar]] = defaultdict(list)

        # Precompute baseline lookup for P_stab
        baseline_map: Dict[Tuple[str, str], Tuple[int, str]] = {}
        if self.config.w_stab > 0 and self.config.baseline_assignments:
            for b in self.config.baseline_assignments:
                baseline_map[(str(b.get("class_id")), str(b.get("session_date")))] = (
                    int(b.get("start_minute", 0)),
                    str(b.get("room_id", "")),
                )

        n_sessions = max(1, len(session_keys))

        for skey in session_keys:
            cid, s_idx = skey
            cls = self.classes[cid]

            # If locked by LNS, create a single fixed option
            if skey in fixed_map:
                fa = fixed_map[skey]
                x = model.NewConstant(1)
                abs_s = tau(fa.session_date, fa.start_minute, ref_date)
                dur = fa.end_minute - fa.start_minute
                r_obj = self.rooms.get(fa.room_id)
                buf = r_obj.changeover_buffer_minutes if r_obj else 0

                t_iv = model.NewFixedSizeIntervalVar(abs_s, dur, f"fix_t_{cid}_{s_idx}")
                teacher_intervals[fa.teacher_id].append(t_iv)
                r_iv = model.NewFixedSizeIntervalVar(abs_s, dur + buf, f"fix_r_{cid}_{s_idx}")
                room_intervals[fa.room_id].append(r_iv)
                g_iv = model.NewFixedSizeIntervalVar(abs_s, dur, f"fix_g_{cid}_{s_idx}")
                group_intervals[f"class:{cid}"].append(g_iv)
                for gid in cls.shared_student_group_ids:
                    group_intervals[f"group:{gid}"].append(g_iv)

                teacher_day_terms[(fa.teacher_id, fa.session_date)].append((x, dur))
                iso = fa.session_date.isocalendar()
                teacher_week_terms[(fa.teacher_id, (iso[0], iso[1]))].append((x, dur))
                t_obj = self.teachers.get(fa.teacher_id)
                t_type = t_obj.teacher_type if t_obj else "local"
                class_type_terms[(cid, t_type)].append(x)
                class_day_vars[(cid, fa.session_date)].append(x)
                teacher_day_active_vars[(fa.teacher_id, fa.session_date)].append(x)
                candidates.append((x, fa, 0))
                session_vars[skey].append(x)
                continue

            # Eligible dates (HC2 weekly_pattern)
            if cls.weekly_pattern and cls.weekly_pattern in WEEKLY_PATTERN_DAYS:
                allowed_wd = set(WEEKLY_PATTERN_DAYS[cls.weekly_pattern])
                cand_dates = [d for d in all_dates if d.weekday() in allowed_wd]
            else:
                cand_dates = all_dates

            # Eligible rooms (HC5 status + HC7 capacity, room_type, equipment)
            req_eq = set(cls.required_equipment)
            cand_rooms = [
                r for r in self.rooms.values()
                if r.status == "available"
                and r.capacity >= cls.current_students
                and (not cls.required_room_type or r.room_type == cls.required_room_type)
                and (not req_eq or req_eq.issubset(set(r.equipment)))
            ]

            # Eligible teachers (HC4)
            cand_teachers = [
                self.teachers[tid] for tid in cls.eligible_teacher_ids if tid in self.teachers
            ]

            # Eligible time windows (HC8)
            cand_times = self._candidate_time_options(cls)

            for d in cand_dates:
                d_name = DAYS[d.weekday()]
                for s_min, e_min, t_slots in cand_times:
                    class_blocked = False
                    for u in cls.unavailable_slots:
                        if str(u.get("day", "")).lower() == d_name:
                            win = UnavailabilityWindow(
                                day_of_week=d.weekday(),
                                blocked_slots=u.get("slots") or None,
                            )
                            dummy_c = SessionAssignment(cid, s_idx, cid, d, s_min, e_min, cid, t_slots)
                            if _window_blocks_assignment(win, dummy_c, self.op_hours):
                                class_blocked = True
                                break
                    if class_blocked:
                        continue

                    abs_s = tau(d, s_min, ref_date)
                    dur = e_min - s_min

                    for t_obj in cand_teachers:
                        dummy_t = SessionAssignment(cid, s_idx, t_obj.teacher_id, d, s_min, e_min, cid, t_slots)
                        if any(_window_blocks_assignment(w, dummy_t, self.op_hours) for w in t_obj.unavailability_windows):
                            continue

                        for r_obj in cand_rooms:
                            dummy_r = SessionAssignment(cid, s_idx, t_obj.teacher_id, d, s_min, e_min, r_obj.room_id, t_slots)
                            if any(_window_blocks_assignment(w, dummy_r, self.op_hours) for w in r_obj.unavailability_windows):
                                continue

                            var_name = f"x_{cid}_{s_idx}_{t_obj.teacher_id}_{d.isoformat()}_{s_min}_{r_obj.room_id}"
                            x = model.NewBoolVar(var_name)

                            # Warm-start hint
                            if skey in hint_map:
                                ha = hint_map[skey]
                                is_match = (
                                    ha.teacher_id == t_obj.teacher_id
                                    and ha.session_date == d
                                    and ha.start_minute == s_min
                                    and ha.room_id == r_obj.room_id
                                )
                                model.AddHint(x, 1 if is_match else 0)

                            # Optional interval vars for HC3, HC4, HC6
                            t_iv = model.NewOptionalIntervalVar(abs_s, dur, abs_s + dur, x, f"ti_{var_name}")
                            teacher_intervals[t_obj.teacher_id].append(t_iv)

                            buf = r_obj.changeover_buffer_minutes
                            r_iv = model.NewOptionalIntervalVar(abs_s, dur + buf, abs_s + dur + buf, x, f"ri_{var_name}")
                            room_intervals[r_obj.room_id].append(r_iv)

                            g_iv = model.NewOptionalIntervalVar(abs_s, dur, abs_s + dur, x, f"gi_{var_name}")
                            group_intervals[f"class:{cid}"].append(g_iv)
                            for gid in cls.shared_student_group_ids:
                                group_intervals[f"group:{gid}"].append(g_iv)

                            teacher_day_terms[(t_obj.teacher_id, d)].append((x, dur))
                            iso = d.isocalendar()
                            teacher_week_terms[(t_obj.teacher_id, (iso[0], iso[1]))].append((x, dur))
                            class_type_terms[(cid, t_obj.teacher_type)].append(x)
                            class_day_vars[(cid, d)].append(x)
                            class_start_vars[(cid, s_min)].append(x)
                            teacher_day_active_vars[(t_obj.teacher_id, d)].append(x)

                            # Precompute linear soft cost for (P_pref, P_cap, P_stab)
                            mid = (s_min + e_min) / 2.0
                            pref_mm = 0.0
                            if cls.preferred_time_period and cls.preferred_time_period in PERIOD_MINUTE_RANGES:
                                lo, hi = PERIOD_MINUTE_RANGES[cls.preferred_time_period]
                                if not (lo <= mid <= hi):
                                    pref_mm += 0.5
                            if cls.preferred_slots:
                                matched = any(
                                    str(ps.get("day", "")).lower() == d_name
                                    and (not ps.get("slots") or any(sl in ps["slots"] for sl in t_slots))
                                    for ps in cls.preferred_slots
                                )
                                if not matched:
                                    pref_mm += 0.5
                            if t_obj.preferred_time_period and t_obj.preferred_time_period in PERIOD_MINUTE_RANGES:
                                lo, hi = PERIOD_MINUTE_RANGES[t_obj.preferred_time_period]
                                if not (lo <= mid <= hi):
                                    pref_mm += 0.5
                            pref_mm = min(1.0, pref_mm)

                            cap_waste = max(0, r_obj.capacity - cls.current_students) / max(1, r_obj.capacity)
                            stab_diff = 0.0
                            if baseline_map:
                                bkey = (str(cid), d.isoformat())
                                if bkey not in baseline_map or baseline_map[bkey] != (s_min, str(r_obj.room_id)):
                                    stab_diff = 1.0

                            lin_cost = (
                                self.config.w_pref * (pref_mm / n_sessions)
                                + self.config.w_cap * (cap_waste / n_sessions)
                                + self.config.w_stab * (stab_diff / n_sessions)
                            )
                            cost_int = int(round(lin_cost * OBJ_SCALE))

                            assign_tpl = SessionAssignment(
                                class_id=cid,
                                session_index=s_idx,
                                teacher_id=t_obj.teacher_id,
                                session_date=d,
                                start_minute=s_min,
                                end_minute=e_min,
                                room_id=r_obj.room_id,
                                time_slots=list(t_slots),
                            )
                            candidates.append((x, assign_tpl, cost_int))
                            session_vars[skey].append(x)

        # HC1: Each session scheduled exactly once
        for skey in session_keys:
            svars = session_vars.get(skey, [])
            if not svars:
                return SolverResult(
                    solver_status="INFEASIBLE",
                    runtime_total=_time.perf_counter() - t_start,
                )
            model.AddExactlyOne(svars)

        # HC2: Max 1 session per class per day (when sessions_per_week <= 7)
        for (cid, d), dvars in class_day_vars.items():
            if self.classes[cid].sessions_per_week <= 7 and len(dvars) > 1:
                model.Add(sum(dvars) <= 1)

        # HC2: enforce_same_start_time
        for cid, cls in self.classes.items():
            if not cls.enforce_same_start_time:
                continue
            starts_for_cls = [sm for (c_id, sm) in class_start_vars if c_id == cid]
            if len(starts_for_cls) > 1:
                chosen_start_bools = []
                for sm in starts_for_cls:
                    b = model.NewBoolVar(f"same_start_{cid}_{sm}")
                    svars = class_start_vars[(cid, sm)]
                    for xv in svars:
                        model.AddImplication(xv, b)
                    chosen_start_bools.append(b)
                model.AddExactlyOne(chosen_start_bools)

        # HC3, HC4, HC6: AddNoOverlap on all resource interval lists
        for ivs in group_intervals.values():
            if len(ivs) > 1:
                model.AddNoOverlap(ivs)
        for ivs in teacher_intervals.values():
            if len(ivs) > 1:
                model.AddNoOverlap(ivs)
        for ivs in room_intervals.values():
            if len(ivs) > 1:
                model.AddNoOverlap(ivs)

        # HC4: Teacher daily & weekly workload caps
        for (tid, d), terms in teacher_day_terms.items():
            t_obj = self.teachers.get(tid)
            if t_obj:
                model.Add(sum(x * dur for x, dur in terms) <= t_obj.max_daily_minutes)
        for (tid, wk), terms in teacher_week_terms.items():
            t_obj = self.teachers.get(tid)
            if t_obj:
                model.Add(sum(x * dur for x, dur in terms) <= t_obj.max_weekly_minutes)

        # HC9: Native / Local teacher quotas per class in scheduling window
        for cid, cls in self.classes.items():
            if not cls.teacher_quota:
                continue
            for t_type, bounds in cls.teacher_quota.items():
                qvars = class_type_terms.get((cid, t_type), [])
                min_q = bounds.get("min", 0)
                max_q = bounds.get("max", 999)
                if qvars:
                    model.Add(sum(qvars) >= min_q)
                    model.Add(sum(qvars) <= max_q)
                elif min_q > 0:
                    return SolverResult(
                        solver_status="INFEASIBLE",
                        runtime_total=_time.perf_counter() - t_start,
                        num_search_workers=max(1, int(getattr(self.config, "num_search_workers", 4))),
                        ortools_version=ortools.__version__,
                    )

        # Objective: linear soft costs + P_spread (active teacher-days)
        obj_terms = [x * cost for x, _, cost in candidates if cost > 0]

        if self.config.w_compact > 0 and teacher_day_active_vars:
            spread_weight = int(round(0.5 * self.config.w_compact * OBJ_SCALE / (7.0 * max(1, len(self.teachers) * num_weeks))))
            if spread_weight > 0:
                for (tid, d), td_vars in teacher_day_active_vars.items():
                    active_d = model.NewBoolVar(f"t_active_{tid}_{d.isoformat()}")
                    model.AddMaxEquality(active_d, td_vars)
                    obj_terms.append(active_d * spread_weight)

        if obj_terms:
            model.Minimize(sum(obj_terms))

        # Solve
        model_build_s = _time.perf_counter() - t_start
        n_bool_vars = len(candidates)
        n_intervals = (
            sum(len(v) for v in teacher_intervals.values())
            + sum(len(v) for v in room_intervals.values())
            + sum(len(v) for v in group_intervals.values())
        )
        workers = max(1, int(getattr(self.config, "num_search_workers", 4)))
        solver = cp_model.CpSolver()
        reserve = min(2.0, 0.02 * time_limit)
        solver.parameters.max_time_in_seconds = max(0.1, time_limit - model_build_s - reserve)
        solver.parameters.num_search_workers = workers
        if getattr(self.config, "solver_seed", None) is not None:
            solver.parameters.random_seed = int(self.config.solver_seed)
        cb = _FirstSolutionCallback(
            t_start,
            candidates=candidates,
            capture_assignments=(fixed_assignments is None),
        )
        status_code = solver.Solve(model, cb)
        runtime_cpsat = _time.perf_counter() - t_start

        status_map = {
            cp_model.OPTIMAL: "OPTIMAL",
            cp_model.FEASIBLE: "FEASIBLE",
            cp_model.INFEASIBLE: "INFEASIBLE",
            cp_model.UNKNOWN: "UNKNOWN",
            cp_model.MODEL_INVALID: "UNKNOWN",
        }
        solver_status = status_map.get(status_code, "UNKNOWN")

        if status_code not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            return SolverResult(
                solver_status=solver_status,
                runtime_total=runtime_cpsat,
                runtime_cpsat=runtime_cpsat,
                time_to_first_feasible=cb.time_to_first_feasible,
                cpsat_call_count=1,
                num_search_workers=workers,
                ortools_version=ortools.__version__,
                unused_time_s=max(0.0, time_limit - runtime_cpsat),
                model_build_s=model_build_s,
                n_bool_vars=n_bool_vars,
                n_intervals=n_intervals,
            )

        assignments: List[SessionAssignment] = [
            tpl for x, tpl, _ in candidates if solver.Value(x) == 1
        ]
        h_count, h_details = validate_hard_constraints(
            assignments, self.teachers, self.rooms, self.classes, self.op_hours, self.date_range
        )
        bd = evaluate_soft_objective(
            assignments, self.teachers, self.rooms, self.classes, self.config, self.op_hours
        )
        rm = evaluate_room_metrics(
            assignments, self.rooms, self.classes, self.op_hours, self.date_range
        )

        # K-A12: Build anytime trace (evaluate true Z on all points if <=25, else first, last, and 10 evenly spaced)
        trace: List[Dict[str, Any]] = []
        raw_pts = cb.raw_points
        if raw_pts:
            n_pts = len(raw_pts)
            if n_pts <= 25:
                eval_indices = set(range(n_pts))
            else:
                eval_indices = {0, n_pts - 1}
                for k in range(1, 11):
                    eval_indices.add(int(round(k * (n_pts - 1) / 11)))
            for idx_pt, pt in enumerate(raw_pts):
                if idx_pt in eval_indices and pt["assignments"] is not None:
                    pt_bd = evaluate_soft_objective(
                        pt["assignments"], self.teachers, self.rooms, self.classes, self.config, self.op_hours
                    )
                    trace.append({
                        "t_s": pt["t_s"],
                        "Z": round(pt_bd.z_total, 6),
                        "phase": "cpsat",
                        "evaluated": True,
                    })
                else:
                    trace.append({
                        "t_s": pt["t_s"],
                        "Z": round(pt["obj_internal"], 6),
                        "phase": "cpsat",
                        "evaluated": False,
                    })

        # Ensure final point is evaluated and matches bd.z_total
        final_t = round(runtime_cpsat, 4)
        final_z = round(bd.z_total, 6)
        if not trace:
            trace.append({"t_s": final_t, "Z": final_z, "phase": "cpsat", "evaluated": True})
        else:
            trace[-1] = {"t_s": max(trace[-1]["t_s"], final_t), "Z": final_z, "phase": "cpsat", "evaluated": True}

        obj_val = solver.ObjectiveValue()
        best_bound = solver.BestObjectiveBound()
        opt_gap: Optional[float] = None
        if status_code == cp_model.OPTIMAL:
            opt_gap = 0.0
        elif obj_val > 0:
            opt_gap = abs(obj_val - best_bound) / max(1e-9, abs(obj_val))

        return SolverResult(
            assignments=assignments,
            solver_status=solver_status,
            hard_violations=h_count,
            hard_violation_details=h_details,
            objective_z=bd.z_total,
            objective_z_core=bd.z_core,
            penalty_breakdown=bd,
            runtime_total=runtime_cpsat,
            runtime_cpsat=runtime_cpsat,
            time_to_first_feasible=cb.time_to_first_feasible,
            optimality_gap=opt_gap,
            cpsat_call_count=1,
            num_search_workers=workers,
            ortools_version=ortools.__version__,
            unused_time_s=max(0.0, time_limit - runtime_cpsat),
            model_build_s=model_build_s,
            n_bool_vars=n_bool_vars,
            n_intervals=n_intervals,
            a_room=rm["A_room"],
            u_room=rm["U_room"],
            f_room=rm["F_room"],
            trace=trace,
        )

    def probe_model_size(self) -> Dict[str, Any]:
        """
        K-A19: Build the CP-SAT model without solving and report size/build metrics.
        """
        t_start = _time.perf_counter()
        all_dates = self._all_dates()
        ref_date = all_dates[0]
        num_weeks = max(1, (len(all_dates) + 6) // 7)

        session_keys: List[Tuple[UUID, int]] = []
        for cid, cls in self.classes.items():
            total = max(1, cls.sessions_per_week * num_weeks)
            for idx in range(total):
                session_keys.append((cid, idx))

        model = cp_model.CpModel()
        teacher_intervals: Dict[UUID, List[cp_model.IntervalVar]] = defaultdict(list)
        room_intervals: Dict[UUID, List[cp_model.IntervalVar]] = defaultdict(list)
        group_intervals: Dict[str, List[cp_model.IntervalVar]] = defaultdict(list)
        teacher_day_terms: Dict[Tuple[UUID, date], List[Tuple[cp_model.IntVar, int]]] = defaultdict(list)
        teacher_week_terms: Dict[Tuple[UUID, Tuple[int, int]], List[Tuple[cp_model.IntVar, int]]] = defaultdict(list)
        class_type_terms: Dict[Tuple[UUID, str], List[cp_model.IntVar]] = defaultdict(list)
        class_day_vars: Dict[Tuple[UUID, date], List[cp_model.IntVar]] = defaultdict(list)
        class_start_vars: Dict[Tuple[UUID, int], List[cp_model.IntVar]] = defaultdict(list)
        teacher_day_active_vars: Dict[Tuple[UUID, date], List[cp_model.IntVar]] = defaultdict(list)
        session_vars: Dict[Tuple[UUID, int], List[cp_model.IntVar]] = defaultdict(list)

        n_bool_vars = 0
        p_stab_vars_when_w_stab_0 = 0
        baseline_map: Dict[Tuple[str, str], Tuple[int, str]] = {}
        if self.config.w_stab > 0 and self.config.baseline_assignments:
            for b in self.config.baseline_assignments:
                baseline_map[(str(b.get("class_id")), str(b.get("session_date")))] = (
                    int(b.get("start_minute", 0)),
                    str(b.get("room_id", "")),
                )

        for cid, s_idx in session_keys:
            cls = self.classes[cid]
            if cls.weekly_pattern and cls.weekly_pattern in WEEKLY_PATTERN_DAYS:
                allowed_wd = set(WEEKLY_PATTERN_DAYS[cls.weekly_pattern])
                cand_dates = [d for d in all_dates if d.weekday() in allowed_wd]
            else:
                cand_dates = all_dates

            req_eq = set(cls.required_equipment)
            cand_rooms = [
                r for r in self.rooms.values()
                if r.status == "available"
                and r.capacity >= cls.current_students
                and (not cls.required_room_type or r.room_type == cls.required_room_type)
                and (not req_eq or req_eq.issubset(set(r.equipment)))
            ]
            cand_teachers = [self.teachers[tid] for tid in cls.eligible_teacher_ids if tid in self.teachers]
            cand_times = self._candidate_time_options(cls)

            for d in cand_dates:
                d_name = DAYS[d.weekday()]
                for s_min, e_min, t_slots in cand_times:
                    class_blocked = False
                    for u in cls.unavailable_slots:
                        if str(u.get("day", "")).lower() == d_name:
                            win = UnavailabilityWindow(day_of_week=d.weekday(), blocked_slots=u.get("slots") or None)
                            dummy_c = SessionAssignment(cid, s_idx, cid, d, s_min, e_min, cid, t_slots)
                            if _window_blocks_assignment(win, dummy_c, self.op_hours):
                                class_blocked = True
                                break
                    if class_blocked:
                        continue
                    abs_s = tau(d, s_min, ref_date)
                    dur = e_min - s_min
                    for t_obj in cand_teachers:
                        dummy_t = SessionAssignment(cid, s_idx, t_obj.teacher_id, d, s_min, e_min, uuid.UUID(int=0), t_slots)
                        if any(_window_blocks_assignment(w, dummy_t, self.op_hours) for w in t_obj.unavailability_windows):
                            continue
                        for r_obj in cand_rooms:
                            dummy_r = SessionAssignment(cid, s_idx, t_obj.teacher_id, d, s_min, e_min, r_obj.room_id, t_slots)
                            if any(_window_blocks_assignment(w, dummy_r, self.op_hours) for w in r_obj.unavailability_windows):
                                continue
                            var_name = f"x_{cid}_{s_idx}_{t_obj.teacher_id}_{d.isoformat()}_{s_min}_{r_obj.room_id}"
                            x = model.NewBoolVar(var_name)
                            n_bool_vars += 1
                            t_iv = model.NewOptionalIntervalVar(abs_s, dur, abs_s + dur, x, f"ti_{var_name}")
                            teacher_intervals[t_obj.teacher_id].append(t_iv)
                            buf = r_obj.changeover_buffer_minutes
                            r_iv = model.NewOptionalIntervalVar(abs_s, dur + buf, abs_s + dur + buf, x, f"ri_{var_name}")
                            room_intervals[r_obj.room_id].append(r_iv)
                            g_iv = model.NewOptionalIntervalVar(abs_s, dur, abs_s + dur, x, f"gi_{var_name}")
                            group_intervals[f"class:{cid}"].append(g_iv)
                            for gid in cls.shared_student_group_ids:
                                group_intervals[f"group:{gid}"].append(g_iv)
                            teacher_day_terms[(t_obj.teacher_id, d)].append((x, dur))
                            iso = d.isocalendar()
                            teacher_week_terms[(t_obj.teacher_id, (iso[0], iso[1]))].append((x, dur))
                            class_type_terms[(cid, t_obj.teacher_type)].append(x)
                            class_day_vars[(cid, d)].append(x)
                            class_start_vars[(cid, s_min)].append(x)
                            teacher_day_active_vars[(t_obj.teacher_id, d)].append(x)
                            session_vars[(cid, s_idx)].append(x)

        for svars in session_vars.values():
            if svars:
                model.AddExactlyOne(svars)
        for (cid, d), dvars in class_day_vars.items():
            if self.classes[cid].sessions_per_week <= 7 and len(dvars) > 1:
                model.Add(sum(dvars) <= 1)
        for ivs in group_intervals.values():
            if len(ivs) > 1:
                model.AddNoOverlap(ivs)
        for ivs in teacher_intervals.values():
            if len(ivs) > 1:
                model.AddNoOverlap(ivs)
        for ivs in room_intervals.values():
            if len(ivs) > 1:
                model.AddNoOverlap(ivs)

        n_intervals = (
            sum(len(v) for v in teacher_intervals.values())
            + sum(len(v) for v in room_intervals.values())
            + sum(len(v) for v in group_intervals.values())
        )
        return {
            "window_weeks": num_weeks,
            "n_sessions": len(session_keys),
            "n_bool_vars": n_bool_vars,
            "n_intervals": n_intervals,
            "build_time_s": round(_time.perf_counter() - t_start, 4),
            "p_stab_vars_when_w_stab_0": p_stab_vars_when_w_stab_0,
        }

    def solve(self, max_time_in_seconds: float = 30.0) -> GAResult:
        """Legacy solve() returning GAResult for backward compatibility."""
        res = self.solve_csop(max_time_in_seconds=max_time_in_seconds)
        genes: List[Gene] = [
            Gene(
                class_id=a.class_id,
                session_date=a.session_date,
                day=a.day_name,
                time_slots=list(a.time_slots) if a.time_slots else [1],
                room_id=a.room_id,
                session_index=a.session_index,
            )
            for a in res.assignments
        ]
        return GAResult(
            best_individual=genes,
            fitness=-res.objective_z if res.hard_violations == 0 else -(res.hard_violations * 10000 + res.objective_z),
            hard_violations=res.hard_violations,
            soft_score=-res.objective_z,
            generations_run=1,
            fitness_history=[],
            solver_status=res.solver_status,
            time_to_first_feasible=res.time_to_first_feasible,
            runtime_seconds=res.runtime_total,
        )


def run_cp_sat(
    classes: List[GAClassInput],
    rooms: List[GARoomInput],
    constraints: GAConstraintInput,
    config: GAConfig,
    time_slots_config: List[TimeSlotConfig],
    date_range: Tuple[date, date],
    max_time_in_seconds: float = 30.0,
) -> GAResult:
    """Legacy wrapper for CPSATScheduleSolver.solve()."""
    solver = CPSATScheduleSolver(classes, rooms, constraints, config, time_slots_config, date_range)
    return solver.solve(max_time_in_seconds=max_time_in_seconds)
