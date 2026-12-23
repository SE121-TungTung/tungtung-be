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
        session_bundles: Optional[List[Dict[str, Any]]] = None,
        fixed_records: Optional[List[SessionAssignment]] = None,
        capture_assignments: bool = True,
    ):
        super().__init__()
        self._start_time = start_time
        self._session_bundles = session_bundles or []
        self._fixed_records = fixed_records or []
        self._capture_assignments = capture_assignments
        self.time_to_first_feasible: Optional[float] = None
        self.solution_count = 0
        self.raw_points: List[Dict[str, Any]] = []

    def _extract_assignments(self) -> List[SessionAssignment]:
        out: List[SessionAssignment] = list(self._fixed_records)
        for b in self._session_bundles:
            chosen_tid = next(tid for tid, uv in b["u_vars"].items() if self.BooleanValue(uv))
            chosen_rid = next(rid for rid, vv in b["v_vars"].items() if self.BooleanValue(vv))
            chosen_dt = next(dt for dt, wv in b["w_vars"].items() if self.BooleanValue(wv))
            d, s_min, e_min, t_slots = chosen_dt
            out.append(
                SessionAssignment(
                    class_id=b["cid"],
                    session_index=b["s_idx"],
                    teacher_id=chosen_tid,
                    session_date=d,
                    start_minute=s_min,
                    end_minute=e_min,
                    room_id=chosen_rid,
                    time_slots=list(t_slots),
                )
            )
        return out

    def on_solution_callback(self) -> None:
        self.solution_count += 1
        t_s = _time.perf_counter() - self._start_time
        if self.time_to_first_feasible is None:
            self.time_to_first_feasible = t_s
        obj_internal = float(self.ObjectiveValue()) / OBJ_SCALE
        if not self.raw_points or obj_internal < self.raw_points[-1]["obj_internal"] - 1e-9:
            assigns = None
            if self._capture_assignments and self._session_bundles:
                assigns = self._extract_assignments()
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

    def _build_csop_model(
        self,
        warm_start: Optional[List[SessionAssignment]] = None,
        fixed_assignments: Optional[List[SessionAssignment]] = None,
        free_session_keys: Optional[Set[Tuple[UUID, int]]] = None,
    ) -> Dict[str, Any]:
        """
        Build factored CP-SAT model (Level 2 equivalence encoding, Section 5.5):
        u[s, q] (teacher), v[s, r] (room), w[s, d, h] (date+start_minute), S_s (start IntVar).
        """
        all_dates = self._all_dates()
        ref_date = all_dates[0]
        num_weeks = max(1, (len(all_dates) + 6) // 7)

        session_keys: List[Tuple[UUID, int]] = []
        for cid, cls in self.classes.items():
            total = max(1, cls.sessions_per_week * num_weeks)
            for idx in range(total):
                session_keys.append((cid, idx))

        fixed_map: Dict[Tuple[UUID, int], SessionAssignment] = {}
        if fixed_assignments and free_session_keys is not None:
            for a in fixed_assignments:
                key = (a.class_id, a.session_index)
                if key not in free_session_keys:
                    fixed_map[key] = a

        hint_map: Dict[Tuple[UUID, int], SessionAssignment] = {}
        if warm_start:
            for a in warm_start:
                hint_map[(a.class_id, a.session_index)] = a

        model = cp_model.CpModel()
        teacher_intervals: Dict[UUID, List[cp_model.IntervalVar]] = defaultdict(list)
        room_intervals: Dict[UUID, List[cp_model.IntervalVar]] = defaultdict(list)
        group_intervals: Dict[str, List[cp_model.IntervalVar]] = defaultdict(list)

        teacher_day_terms: Dict[Tuple[UUID, date], List[Tuple[cp_model.IntVar, int]]] = defaultdict(list)
        teacher_week_terms: Dict[Tuple[UUID, Tuple[int, int]], List[Tuple[cp_model.IntVar, int]]] = defaultdict(list)
        class_type_terms: Dict[Tuple[UUID, str], List[cp_model.IntVar]] = defaultdict(list)
        class_day_vars: Dict[Tuple[UUID, date], List[cp_model.IntVar]] = defaultdict(list)
        class_start_vars: Dict[Tuple[UUID, int], List[cp_model.IntVar]] = defaultdict(list)
        fixed_class_start_minute: Dict[UUID, int] = {}
        teacher_day_active_vars: Dict[Tuple[UUID, date], List[cp_model.IntVar]] = defaultdict(list)

        session_bundles: List[Dict[str, Any]] = []
        fixed_records: List[SessionAssignment] = []
        obj_terms: List[Any] = []
        n_bool_vars = 0
        p_stab_vars_when_w_stab_0 = 0

        baseline_map: Dict[Tuple[str, str], Tuple[int, str]] = {}
        if self.config.w_stab > 0 and self.config.baseline_assignments:
            for b in self.config.baseline_assignments:
                baseline_map[(str(b.get("class_id")), str(b.get("session_date")))] = (
                    int(b.get("start_minute", 0)),
                    str(b.get("room_id", "")),
                )

        n_sessions = max(1, len(session_keys))
        cap_scale = self.config.w_cap * OBJ_SCALE / n_sessions
        pref_half_scale = int(round(0.5 * self.config.w_pref * OBJ_SCALE / n_sessions))

        for skey in session_keys:
            cid, s_idx = skey
            cls = self.classes[cid]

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
                if cls.enforce_same_start_time and cid not in fixed_class_start_minute:
                    fixed_class_start_minute[cid] = fa.start_minute
                teacher_day_active_vars[(fa.teacher_id, fa.session_date)].append(x)
                fixed_records.append(fa)
                continue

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

            cand_day_times: List[Tuple[date, int, int, List[int]]] = []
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
                    if not class_blocked:
                        cand_day_times.append((d, s_min, e_min, t_slots))

            if not cand_rooms or not cand_teachers or not cand_day_times:
                return {"infeasible": True, "n_sessions": len(session_keys), "num_weeks": num_weeks}

            dur = cand_day_times[0][2] - cand_day_times[0][1]
            ha = hint_map.get(skey)

            # 1) Teacher decision vars u[s, q]
            u_vars: Dict[UUID, cp_model.IntVar] = {}
            for t_obj in cand_teachers:
                uv = model.NewBoolVar(f"u_{cid}_{s_idx}_{t_obj.teacher_id}")
                n_bool_vars += 1
                u_vars[t_obj.teacher_id] = uv
                class_type_terms[(cid, t_obj.teacher_type)].append(uv)
                if ha is not None:
                    model.AddHint(uv, 1 if ha.teacher_id == t_obj.teacher_id else 0)
            model.AddExactlyOne(list(u_vars.values()))

            # 2) Room decision vars v[s, r]
            v_vars: Dict[UUID, cp_model.IntVar] = {}
            for r_obj in cand_rooms:
                vv = model.NewBoolVar(f"v_{cid}_{s_idx}_{r_obj.room_id}")
                n_bool_vars += 1
                v_vars[r_obj.room_id] = vv
                if self.config.w_cap > 0:
                    cap_waste = max(0, r_obj.capacity - cls.current_students) / max(1, r_obj.capacity)
                    c_cost = int(round(cap_waste * cap_scale))
                    if c_cost > 0:
                        obj_terms.append(vv * c_cost)
                if ha is not None:
                    model.AddHint(vv, 1 if ha.room_id == r_obj.room_id else 0)
            model.AddExactlyOne(list(v_vars.values()))

            # 3) Date-time decision vars w[s, d, h]
            w_vars: Dict[Tuple[date, int, int, Tuple[int, ...]], cp_model.IntVar] = {}
            by_day_w: Dict[date, List[cp_model.IntVar]] = defaultdict(list)
            by_start_w: Dict[int, List[cp_model.IntVar]] = defaultdict(list)
            abs_vals_set: Set[int] = set()
            s_expr_terms: List[Any] = []
            cls_pref_terms: List[Any] = []
            period_mismatch_w: Dict[str, List[cp_model.IntVar]] = defaultdict(list)

            for d, s_min, e_min, t_slots in cand_day_times:
                dt_key = (d, s_min, e_min, tuple(t_slots))
                wv = model.NewBoolVar(f"w_{cid}_{s_idx}_{d.isoformat()}_{s_min}")
                n_bool_vars += 1
                w_vars[dt_key] = wv
                by_day_w[d].append(wv)
                by_start_w[s_min].append(wv)

                abs_s = tau(d, s_min, ref_date)
                abs_vals_set.add(abs_s)
                s_expr_terms.append(wv * abs_s)

                if ha is not None:
                    model.AddHint(wv, 1 if (ha.session_date == d and ha.start_minute == s_min) else 0)

                dummy_t = SessionAssignment(cid, s_idx, cid, d, s_min, e_min, UUID(int=0), t_slots)
                for t_obj in cand_teachers:
                    if any(_window_blocks_assignment(win, dummy_t, self.op_hours) for win in t_obj.unavailability_windows):
                        model.Add(u_vars[t_obj.teacher_id] + wv <= 1)
                for r_obj in cand_rooms:
                    if any(_window_blocks_assignment(win, dummy_t, self.op_hours) for win in r_obj.unavailability_windows):
                        model.Add(v_vars[r_obj.room_id] + wv <= 1)

                if self.config.w_pref > 0:
                    mid = (s_min + e_min) / 2.0
                    d_name = DAYS[d.weekday()]
                    cls_half = 0
                    if cls.preferred_time_period and cls.preferred_time_period in PERIOD_MINUTE_RANGES:
                        lo, hi = PERIOD_MINUTE_RANGES[cls.preferred_time_period]
                        if not (lo <= mid <= hi):
                            cls_half += 1
                    if cls.preferred_slots:
                        matched = any(
                            str(ps.get("day", "")).lower() == d_name
                            and (not ps.get("slots") or any(sl in ps["slots"] for sl in t_slots))
                            for ps in cls.preferred_slots
                        )
                        if not matched:
                            cls_half += 1
                    if cls_half > 0:
                        cls_pref_terms.append(wv * cls_half)
                    for p_name, (p_lo, p_hi) in PERIOD_MINUTE_RANGES.items():
                        if not (p_lo <= mid <= p_hi):
                            period_mismatch_w[p_name].append(wv)

            model.AddExactlyOne(list(w_vars.values()))

            # 4) Start-time IntVar S_s and intervals (HC3, HC4, HC6)
            abs_vals = sorted(abs_vals_set)
            S_s = model.NewIntVarFromDomain(cp_model.Domain.FromValues(abs_vals), f"S_{cid}_{s_idx}")
            model.Add(S_s == sum(s_expr_terms))

            g_iv = model.NewIntervalVar(S_s, dur, S_s + dur, f"gi_{cid}_{s_idx}")
            group_intervals[f"class:{cid}"].append(g_iv)
            for gid in cls.shared_student_group_ids:
                group_intervals[f"group:{gid}"].append(g_iv)

            for t_obj in cand_teachers:
                t_iv = model.NewOptionalIntervalVar(S_s, dur, S_s + dur, u_vars[t_obj.teacher_id], f"ti_{cid}_{s_idx}_{t_obj.teacher_id}")
                teacher_intervals[t_obj.teacher_id].append(t_iv)

            for r_obj in cand_rooms:
                buf = r_obj.changeover_buffer_minutes
                r_iv = model.NewOptionalIntervalVar(S_s, dur + buf, S_s + dur + buf, v_vars[r_obj.room_id], f"ri_{cid}_{s_idx}_{r_obj.room_id}")
                room_intervals[r_obj.room_id].append(r_iv)

            # 5) Day & start-time helper vars + teacher daily/weekly caps
            for d, d_wlist in by_day_w.items():
                if len(d_wlist) == 1:
                    w_d = d_wlist[0]
                else:
                    w_d = model.NewBoolVar(f"wd_{cid}_{s_idx}_{d.isoformat()}")
                    n_bool_vars += 1
                    model.Add(w_d == sum(d_wlist))
                class_day_vars[(cid, d)].append(w_d)

                iso = d.isocalendar()
                iso_wk = (iso[0], iso[1])
                for t_obj in cand_teachers:
                    qd = model.NewBoolVar(f"qd_{cid}_{s_idx}_{t_obj.teacher_id}_{d.isoformat()}")
                    n_bool_vars += 1
                    uv = u_vars[t_obj.teacher_id]
                    model.Add(qd <= uv)
                    model.Add(qd <= w_d)
                    model.Add(uv + w_d - 1 <= qd)
                    teacher_day_terms[(t_obj.teacher_id, d)].append((qd, dur))
                    teacher_week_terms[(t_obj.teacher_id, iso_wk)].append((qd, dur))
                    teacher_day_active_vars[(t_obj.teacher_id, d)].append(qd)

            if cls.enforce_same_start_time:
                for sm, sm_wlist in by_start_w.items():
                    if len(sm_wlist) == 1:
                        w_sm = sm_wlist[0]
                    else:
                        w_sm = model.NewBoolVar(f"wsm_{cid}_{s_idx}_{sm}")
                        n_bool_vars += 1
                        model.Add(w_sm == sum(sm_wlist))
                    class_start_vars[(cid, sm)].append(w_sm)

            # 6) P_pref exact min(1.0, cls_pref + teacher_pref)
            if self.config.w_pref > 0 and pref_half_scale > 0:
                t_mm_bool = None
                p_u_groups: Dict[str, List[cp_model.IntVar]] = defaultdict(list)
                for t_obj in cand_teachers:
                    if t_obj.preferred_time_period and t_obj.preferred_time_period in PERIOD_MINUTE_RANGES:
                        p_u_groups[t_obj.preferred_time_period].append(u_vars[t_obj.teacher_id])
                if p_u_groups:
                    t_mm_bool = model.NewBoolVar(f"tmm_{cid}_{s_idx}")
                    n_bool_vars += 1
                    for p_name, u_list in p_u_groups.items():
                        w_bad = period_mismatch_w.get(p_name, [])
                        if w_bad:
                            model.Add(sum(u_list) + sum(w_bad) - 1 <= t_mm_bool)
                if cls_pref_terms or t_mm_bool is not None:
                    pref_s_int = model.NewIntVar(0, 2, f"pref_{cid}_{s_idx}")
                    rhs = (sum(cls_pref_terms) if cls_pref_terms else 0) + (t_mm_bool if t_mm_bool is not None else 0)
                    model.Add(pref_s_int <= 2)
                    model.Add(pref_s_int >= rhs)
                    obj_terms.append(pref_s_int * pref_half_scale)

            session_bundles.append({
                "cid": cid,
                "s_idx": s_idx,
                "u_vars": u_vars,
                "v_vars": v_vars,
                "w_vars": w_vars,
            })

        # HC2: Max 1 session per class per day
        for (cid, d), dvars in class_day_vars.items():
            if self.classes[cid].sessions_per_week <= 7 and len(dvars) > 1:
                model.Add(sum(dvars) <= 1)

        # HC2: enforce_same_start_time
        for cid, cls in self.classes.items():
            if not cls.enforce_same_start_time:
                continue
            starts_for_cls = [sm for (c_id, sm) in class_start_vars if c_id == cid]
            if cid in fixed_class_start_minute:
                req_sm = fixed_class_start_minute[cid]
                for sm in starts_for_cls:
                    if sm != req_sm:
                        for xv in class_start_vars[(cid, sm)]:
                            model.Add(xv == 0)
            elif len(starts_for_cls) > 1:
                chosen_start_bools = []
                for sm in starts_for_cls:
                    b = model.NewBoolVar(f"same_start_{cid}_{sm}")
                    n_bool_vars += 1
                    for xv in class_start_vars[(cid, sm)]:
                        model.AddImplication(xv, b)
                    chosen_start_bools.append(b)
                model.AddExactlyOne(chosen_start_bools)

        # HC3, HC4, HC6: AddNoOverlap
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
                    return {"infeasible": True, "n_sessions": len(session_keys), "num_weeks": num_weeks}

        # P_spread (active teacher-days)
        if self.config.w_compact > 0 and teacher_day_active_vars:
            spread_weight = int(round(0.5 * self.config.w_compact * OBJ_SCALE / (7.0 * max(1, len(self.teachers) * num_weeks))))
            if spread_weight > 0:
                for (tid, d), td_vars in teacher_day_active_vars.items():
                    active_d = model.NewBoolVar(f"t_active_{tid}_{d.isoformat()}")
                    n_bool_vars += 1
                    model.AddMaxEquality(active_d, td_vars)
                    obj_terms.append(active_d * spread_weight)

        if obj_terms:
            model.Minimize(sum(obj_terms))

        n_intervals = (
            sum(len(v) for v in teacher_intervals.values())
            + sum(len(v) for v in room_intervals.values())
            + sum(len(v) for v in group_intervals.values())
        )
        return {
            "infeasible": False,
            "model": model,
            "session_bundles": session_bundles,
            "fixed_records": fixed_records,
            "n_sessions": len(session_keys),
            "num_weeks": num_weeks,
            "n_bool_vars": n_bool_vars,
            "n_intervals": n_intervals,
            "p_stab_vars_when_w_stab_0": p_stab_vars_when_w_stab_0,
        }

    def solve_csop(
        self,
        max_time_in_seconds: Optional[float] = None,
        warm_start: Optional[List[SessionAssignment]] = None,
        fixed_assignments: Optional[List[SessionAssignment]] = None,
        free_session_keys: Optional[Set[Tuple[UUID, int]]] = None,
    ) -> SolverResult:
        """
        Build and solve the factored 5D CSOP CP-SAT model.
        """
        t_start = _time.perf_counter()
        time_limit = float(max_time_in_seconds or self.config.time_limit_seconds or 30.0)
        all_dates = self._all_dates()
        if not self.classes or not self.rooms or not self.teachers or not all_dates:
            return SolverResult(solver_status="INFEASIBLE", runtime_total=0.0)

        workers = max(1, int(getattr(self.config, "num_search_workers", 4)))
        built = self._build_csop_model(
            warm_start=warm_start,
            fixed_assignments=fixed_assignments,
            free_session_keys=free_session_keys,
        )
        if built["infeasible"]:
            return SolverResult(
                solver_status="INFEASIBLE",
                runtime_total=_time.perf_counter() - t_start,
                num_search_workers=workers,
                ortools_version=ortools.__version__,
            )

        model = built["model"]
        session_bundles = built["session_bundles"]
        fixed_records = built["fixed_records"]
        n_bool_vars = built["n_bool_vars"]
        n_intervals = built["n_intervals"]
        model_build_s = _time.perf_counter() - t_start

        solver = cp_model.CpSolver()
        reserve = min(2.0, 0.02 * time_limit)
        solver.parameters.max_time_in_seconds = max(0.1, time_limit - model_build_s - reserve)
        solver.parameters.num_search_workers = workers
        if getattr(self.config, "solver_seed", None) is not None:
            solver.parameters.random_seed = int(self.config.solver_seed)
        cb = _FirstSolutionCallback(
            t_start,
            session_bundles=session_bundles,
            fixed_records=fixed_records,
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

        assignments: List[SessionAssignment] = list(fixed_records)
        for b in session_bundles:
            chosen_tid = next(tid for tid, uv in b["u_vars"].items() if solver.Value(uv) == 1)
            chosen_rid = next(rid for rid, vv in b["v_vars"].items() if solver.Value(vv) == 1)
            chosen_dt = next(dt for dt, wv in b["w_vars"].items() if solver.Value(wv) == 1)
            d, s_min, e_min, t_slots = chosen_dt
            assignments.append(
                SessionAssignment(
                    class_id=b["cid"],
                    session_index=b["s_idx"],
                    teacher_id=chosen_tid,
                    session_date=d,
                    start_minute=s_min,
                    end_minute=e_min,
                    room_id=chosen_rid,
                    time_slots=list(t_slots),
                )
            )
        h_count, h_details = validate_hard_constraints(
            assignments, self.teachers, self.rooms, self.classes, self.op_hours, self.date_range
        )
        bd = evaluate_soft_objective(
            assignments, self.teachers, self.rooms, self.classes, self.config, self.op_hours
        )
        rm = evaluate_room_metrics(
            assignments, self.rooms, self.classes, self.op_hours, self.date_range
        )

        # BUG-06 & LOG-01: Evaluate z_full for every held solution in raw_points, measure eval time
        trace: List[Dict[str, Any]] = []
        raw_pts = cb.raw_points
        t_cb_eval0 = _time.perf_counter()
        if raw_pts:
            for pt in raw_pts:
                zp = round(pt["obj_internal"], 6)
                if pt["assignments"] is not None:
                    pt_bd = evaluate_soft_objective(
                        pt["assignments"], self.teachers, self.rooms, self.classes, self.config, self.op_hours
                    )
                    zf = round(pt_bd.z_total, 6)
                    trace.append({
                        "t_s": pt["t_s"],
                        "Z": zf,
                        "z_full": zf,
                        "z_partial": zp,
                        "phase": "cpsat",
                        "evaluated": True,
                    })
                else:
                    trace.append({
                        "t_s": pt["t_s"],
                        "Z": zp,
                        "z_full": None,
                        "z_partial": zp,
                        "phase": "cpsat",
                        "evaluated": False,
                    })
        callback_eval_s = _time.perf_counter() - t_cb_eval0

        final_t = round(runtime_cpsat, 4)
        final_z = round(bd.z_total, 6)
        final_zp = round(float(solver.ObjectiveValue()) / OBJ_SCALE, 6)
        if not trace:
            trace.append({
                "t_s": final_t,
                "Z": final_z,
                "z_full": final_z,
                "z_partial": final_zp,
                "phase": "cpsat",
                "evaluated": True,
            })
        else:
            trace[-1] = {
                "t_s": max(trace[-1]["t_s"], final_t),
                "Z": final_z,
                "z_full": final_z,
                "z_partial": final_zp,
                "phase": "cpsat",
                "evaluated": True,
            }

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
            callback_eval_s=round(callback_eval_s, 4),
            trace=trace,
        )

    def probe_model_size(self) -> Dict[str, Any]:
        """
        K-A19: Build the factored CP-SAT model without solving and report size/build metrics.
        """
        t_start = _time.perf_counter()
        built = self._build_csop_model()
        return {
            "window_weeks": built["num_weeks"],
            "n_sessions": built["n_sessions"],
            "n_bool_vars": built.get("n_bool_vars", 0),
            "n_intervals": built.get("n_intervals", 0),
            "build_time_s": round(_time.perf_counter() - t_start, 4),
            "p_stab_vars_when_w_stab_0": built.get("p_stab_vars_when_w_stab_0", 0),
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
