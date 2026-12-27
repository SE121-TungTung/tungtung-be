"""
5D CSOP Genetic Algorithm Solver
================================
Implements the revised Mathematical Modeling Report GA on the full 5D
decision space (s, q, d, h, r):
- Teacher `q` is a decision variable drawn from `cls.eligible_teacher_ids` (HC4)
- Supports both `fixed_slot` and `flexible` (15-min grid) modes (HC2, HC8)
- Greedy repair operator for HC1-HC9
- Adaptive mutation rate p_m(t)
- Unified normalized objective Z_core + w_stab*P_stab + w_load*P_load
- Wall-clock time budget & NO_FEASIBLE status if hard_violations > 0
"""
from __future__ import annotations

import copy
import random
import time as _time
from collections import defaultdict
from datetime import date, timedelta
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
from uuid import UUID

from app.services.schedule.evaluator import (
    _window_blocks_assignment,
    evaluate_room_metrics,
    evaluate_soft_objective,
    validate_hard_constraints,
)
from app.services.schedule.models import (
    ClassInput,
    DAY_NAMES,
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
    parse_unavailability_windows,
)

HARD_WEIGHT = 10_000.0


def _build_date_list(date_range: Tuple[date, date]) -> List[date]:
    d, end = date_range
    out: List[date] = []
    while d <= end:
        out.append(d)
        d += timedelta(days=1)
    return out


def _generate_candidate_starts(
    cls: ClassInput,
    op_hours: OperatingHoursConfig,
) -> List[Tuple[int, int, List[int]]]:
    """
    Generate valid (start_minute, end_minute, time_slots) options respecting HC8
    (operating hours & break windows) and scheduling_mode.
    """
    candidates: List[Tuple[int, int, List[int]]] = []
    if op_hours.scheduling_mode == "flexible":
        dur = cls.session_duration_minutes
        step = max(5, op_hours.grid_step_minutes)
        h = op_hours.open_minute
        while h + dur <= op_hours.close_minute:
            e = h + dur
            if not any(intervals_overlap(h, e, bs, be) for bs, be in op_hours.break_windows):
                candidates.append((h, e, []))
            h += step
    else:
        for slot_num, (s_min, e_min) in sorted(op_hours.fixed_slots.items()):
            if (e_min - s_min) != cls.session_duration_minutes:
                continue
            if s_min >= op_hours.open_minute and e_min <= op_hours.close_minute:
                if not any(intervals_overlap(s_min, e_min, bs, be) for bs, be in op_hours.break_windows):
                    candidates.append((s_min, e_min, [slot_num]))
    return candidates


def _eligible_rooms_for_class(
    cls: ClassInput,
    rooms: Dict[UUID, RoomInput],
) -> List[UUID]:
    """Filter rooms satisfying HC7 (capacity, room_type, equipment) and HC5 (available)."""
    valid: List[UUID] = []
    req_eq = set(cls.required_equipment)
    for rid, r in rooms.items():
        if r.status != "available":
            continue
        if r.capacity < cls.current_students:
            continue
        if cls.required_room_type and r.room_type != cls.required_room_type:
            continue
        if req_eq and not req_eq.issubset(set(r.equipment)):
            continue
        valid.append(rid)
    return valid


def _eligible_dates_for_class(
    cls: ClassInput,
    all_dates: List[date],
) -> List[date]:
    if cls.weekly_pattern and cls.weekly_pattern in WEEKLY_PATTERN_DAYS:
        allowed = set(WEEKLY_PATTERN_DAYS[cls.weekly_pattern])
        filtered = [d for d in all_dates if d.weekday() in allowed]
        if filtered:
            return filtered
    return all_dates


def _session_requirements(
    classes: Dict[UUID, ClassInput],
    all_dates: List[date],
) -> List[Tuple[UUID, int]]:
    """Expand each class into (class_id, session_index) slots across weeks."""
    num_weeks = max(1, (len(all_dates) + 6) // 7)
    reqs: List[Tuple[UUID, int]] = []
    for cid, cls in classes.items():
        total = max(1, cls.sessions_per_week * num_weeks)
        for idx in range(total):
            reqs.append((cid, idx))
    return reqs


def _is_class_slot_blocked(
    cls: ClassInput,
    d: date,
    s_m: int,
    e_m: int,
    slots: List[int],
    op_hours: OperatingHoursConfig,
) -> bool:
    """Match evaluator.py HC5 class unavailable_slots check (supports time ranges & dates)."""
    if not cls.unavailable_slots:
        return False
    dummy = SessionAssignment(cls.class_id, 0, cls.class_id, d, s_m, e_m, cls.class_id, list(slots))
    for win in parse_unavailability_windows(cls.unavailable_slots):
        if _window_blocks_assignment(win, dummy, op_hours):
            return True
    return False


def _eligible_date_starts_for_class(
    cls: ClassInput,
    dates: List[date],
    starts: List[Tuple[int, int, List[int]]],
    op_hours: OperatingHoursConfig,
) -> List[Tuple[date, Tuple[int, int, List[int]]]]:
    pairs = [
        (d, st)
        for d in dates
        for st in starts
        if not _is_class_slot_blocked(cls, d, st[0], st[1], st[2], op_hours)
    ]
    if pairs:
        return pairs
    return [(d, st) for d in dates for st in starts]


def _create_csop_individual(
    reqs: List[Tuple[UUID, int]],
    classes: Dict[UUID, ClassInput],
    teachers: Dict[UUID, TeacherInput],
    rooms: Dict[UUID, RoomInput],
    op_hours: OperatingHoursConfig,
    all_dates: List[date],
    rng: Optional[random.Random] = None,
) -> List[SessionAssignment]:
    rng = rng or random.Random()
    ind: List[SessionAssignment] = []
    class_dates = {cid: _eligible_dates_for_class(c, all_dates) for cid, c in classes.items()}
    class_starts = {cid: _generate_candidate_starts(c, op_hours) for cid, c in classes.items()}
    class_rooms = {cid: _eligible_rooms_for_class(c, rooms) for cid, c in classes.items()}
    class_date_starts = {
        cid: _eligible_date_starts_for_class(c, class_dates[cid], class_starts[cid], op_hours)
        for cid, c in classes.items()
    }

    # If enforce_same_start_time, pick one start time per class
    fixed_start_by_class: Dict[UUID, Tuple[int, int, List[int]]] = {}
    for cid, c in classes.items():
        if c.enforce_same_start_time and class_starts[cid]:
            fixed_start_by_class[cid] = rng.choice(class_starts[cid])

    used_class_dates: Dict[UUID, Set[date]] = defaultdict(set)
    for cid, idx in reqs:
        cls = classes[cid]
        if cid in fixed_start_by_class:
            s_min, e_min, t_slots = fixed_start_by_class[cid]
            valid_d = [d for d in class_dates[cid] if not _is_class_slot_blocked(cls, d, s_min, e_min, t_slots, op_hours)]
            pool_d = valid_d if valid_d else class_dates[cid]
            if cls.sessions_per_week <= 7:
                unused_d = [d for d in pool_d if d not in used_class_dates[cid]]
                if unused_d:
                    pool_d = unused_d
            d = rng.choice(pool_d)
        else:
            pool_ds = class_date_starts[cid]
            if cls.sessions_per_week <= 7:
                unused_ds = [ds for ds in pool_ds if ds[0] not in used_class_dates[cid]]
                if unused_ds:
                    pool_ds = unused_ds
            d, (s_min, e_min, t_slots) = rng.choice(pool_ds)
        used_class_dates[cid].add(d)
        tid = rng.choice(cls.eligible_teacher_ids) if cls.eligible_teacher_ids else next(iter(teachers))
        rid = rng.choice(class_rooms[cid]) if class_rooms[cid] else next(iter(rooms))
        ind.append(SessionAssignment(
            class_id=cid,
            session_index=idx,
            teacher_id=tid,
            session_date=d,
            start_minute=s_min,
            end_minute=e_min,
            room_id=rid,
            time_slots=list(t_slots),
        ))
    return ind


def _repair_csop_individual(
    ind: List[SessionAssignment],
    classes: Dict[UUID, ClassInput],
    teachers: Dict[UUID, TeacherInput],
    rooms: Dict[UUID, RoomInput],
    op_hours: OperatingHoursConfig,
    all_dates: List[date],
    rng: Optional[random.Random] = None,
) -> None:
    """Greedy repair for HC2-HC9 on a 5D CSOP individual."""
    rng = rng or random.Random()
    class_dates = {cid: _eligible_dates_for_class(c, all_dates) for cid, c in classes.items()}
    class_starts = {cid: _generate_candidate_starts(c, op_hours) for cid, c in classes.items()}
    class_rooms = {cid: _eligible_rooms_for_class(c, rooms) for cid, c in classes.items()}
    class_date_starts = {
        cid: _eligible_date_starts_for_class(c, class_dates[cid], class_starts[cid], op_hours)
        for cid, c in classes.items()
    }

    teacher_intervals: Dict[UUID, List[Tuple[int, int]]] = defaultdict(list)
    teacher_day_mins: Dict[Tuple[UUID, date], int] = defaultdict(int)
    teacher_week_mins: Dict[Tuple[UUID, Tuple[int, int]], int] = defaultdict(int)
    room_intervals: Dict[UUID, List[Tuple[int, int, int]]] = defaultdict(list)
    group_intervals: Dict[str, List[Tuple[int, int]]] = defaultdict(list)
    class_dates_used: Dict[UUID, Set[date]] = defaultdict(set)
    class_fixed_start: Dict[UUID, int] = {}

    for a in ind:
        cls = classes[a.class_id]

        def _is_valid(cand_t: UUID, cand_d: date, s_m: int, e_m: int, cand_r: UUID, cslots: List[int]) -> bool:
            # HC2: max 1 session per class per day & enforce_same_start_time
            if cls.sessions_per_week <= 7 and cand_d in class_dates_used[a.class_id]:
                return False
            if cls.enforce_same_start_time and a.class_id in class_fixed_start and s_m != class_fixed_start[a.class_id]:
                return False
            abs_s = cand_d.toordinal() * 1440 + s_m
            abs_e = cand_d.toordinal() * 1440 + e_m
            # HC3: class / shared groups
            if any(intervals_overlap(abs_s, abs_e, xs, xe) for xs, xe in group_intervals[f"class:{a.class_id}"]):
                return False
            for gid in cls.shared_student_group_ids:
                if any(intervals_overlap(abs_s, abs_e, xs, xe) for xs, xe in group_intervals[f"group:{gid}"]):
                    return False
            # HC4: teacher eligibility, overlap, daily & weekly caps
            if cls.eligible_teacher_ids and cand_t not in cls.eligible_teacher_ids:
                return False
            if any(intervals_overlap(abs_s, abs_e, xs, xe) for xs, xe in teacher_intervals[cand_t]):
                return False
            ct = teachers.get(cand_t)
            iso = cand_d.isocalendar()
            wk = (iso[0], iso[1])
            if ct and teacher_day_mins[(cand_t, cand_d)] + (e_m - s_m) > ct.max_daily_minutes:
                return False
            if ct and teacher_week_mins[(cand_t, wk)] + (e_m - s_m) > ct.max_weekly_minutes:
                return False
            # HC7: room capacity, type, equipment
            cr = rooms.get(cand_r)
            if not cr or cr.capacity < cls.current_students:
                return False
            if cls.required_room_type and cr.room_type != cls.required_room_type:
                return False
            if cls.required_equipment and not set(cls.required_equipment).issubset(set(cr.equipment)):
                return False
            # HC6: room overlap + buffer
            cbuf = cr.changeover_buffer_minutes
            if any(intervals_overlap(abs_s, abs_e, xs, xe, buffer=max(cbuf, xbuf)) for xs, xe, xbuf in room_intervals[cand_r]):
                return False
            # HC5: unavailability (teacher, room, class unavailable_slots)
            if _is_class_slot_blocked(cls, cand_d, s_m, e_m, cslots, op_hours):
                return False
            dummy = SessionAssignment(a.class_id, a.session_index, cand_t, cand_d, s_m, e_m, cand_r, list(cslots))
            if ct and any(_window_blocks_assignment(w, dummy, op_hours) for w in ct.unavailability_windows):
                return False
            if cr.status != "available" or any(_window_blocks_assignment(w, dummy, op_hours) for w in cr.unavailability_windows):
                return False
            return True

        if not _is_valid(a.teacher_id, a.session_date, a.start_minute, a.end_minute, a.room_id, a.time_slots):
            c_teachers = cls.eligible_teacher_ids or list(teachers.keys())
            c_date_starts = class_date_starts[a.class_id]
            if cls.enforce_same_start_time and a.class_id in class_fixed_start:
                req_sm = class_fixed_start[a.class_id]
                filtered_ds = [ds for ds in c_date_starts if ds[1][0] == req_sm]
                if filtered_ds:
                    c_date_starts = filtered_ds
            c_rooms = class_rooms[a.class_id]
            if c_teachers and c_date_starts and c_rooms:
                for _ in range(30):
                    ct_id = rng.choice(c_teachers)
                    cd, (cs, ce, cslots) = rng.choice(c_date_starts)
                    cr_id = rng.choice(c_rooms)
                    if _is_valid(ct_id, cd, cs, ce, cr_id, cslots):
                        a.teacher_id = ct_id
                        a.session_date = cd
                        a.start_minute = cs
                        a.end_minute = ce
                        a.time_slots = list(cslots)
                        a.room_id = cr_id
                        break

        abs_s, abs_e = a.abs_start, a.abs_end
        class_dates_used[a.class_id].add(a.session_date)
        if cls.enforce_same_start_time and a.class_id not in class_fixed_start:
            class_fixed_start[a.class_id] = a.start_minute
        group_intervals[f"class:{a.class_id}"].append((abs_s, abs_e))
        for gid in cls.shared_student_group_ids:
            group_intervals[f"group:{gid}"].append((abs_s, abs_e))
        teacher_intervals[a.teacher_id].append((abs_s, abs_e))
        teacher_day_mins[(a.teacher_id, a.session_date)] += (a.end_minute - a.start_minute)
        iso_a = a.session_date.isocalendar()
        teacher_week_mins[(a.teacher_id, (iso_a[0], iso_a[1]))] += (a.end_minute - a.start_minute)
        r_cur = rooms.get(a.room_id)
        room_intervals[a.room_id].append((abs_s, abs_e, r_cur.changeover_buffer_minutes if r_cur else 0))

    # K-A11: Restore HC9 (Native / Local teacher quotas per class in window)
    class_assigns: Dict[UUID, List[SessionAssignment]] = defaultdict(list)
    for a in ind:
        class_assigns[a.class_id].append(a)

    for cid, cls in classes.items():
        if not cls.teacher_quota:
            continue
        c_list = class_assigns.get(cid, [])
        if not c_list:
            continue
        c_teachers = cls.eligible_teacher_ids or list(teachers.keys())
        by_type_teachers: Dict[str, List[UUID]] = defaultdict(list)
        for tid in c_teachers:
            t_obj = teachers.get(tid)
            if t_obj:
                by_type_teachers[t_obj.teacher_type].append(tid)

        def _type_counts() -> Dict[str, int]:
            cnt: Dict[str, int] = defaultdict(int)
            for sa in c_list:
                t_o = teachers.get(sa.teacher_id)
                cnt[t_o.teacher_type if t_o else "local"] += 1
            return cnt

        def _can_swap_teacher(sa: SessionAssignment, new_tid: UUID) -> bool:
            if new_tid == sa.teacher_id:
                return False
            nt = teachers.get(new_tid)
            if not nt:
                return False
            abs_s, abs_e = sa.abs_start, sa.abs_end
            dur = sa.end_minute - sa.start_minute
            iso_s = sa.session_date.isocalendar()
            wk_s = (iso_s[0], iso_s[1])
            if any(intervals_overlap(abs_s, abs_e, xs, xe) for xs, xe in teacher_intervals[new_tid]):
                return False
            if teacher_day_mins[(new_tid, sa.session_date)] + dur > nt.max_daily_minutes:
                return False
            if teacher_week_mins[(new_tid, wk_s)] + dur > nt.max_weekly_minutes:
                return False
            if any(_window_blocks_assignment(w, sa, op_hours) for w in nt.unavailability_windows):
                return False
            return True

        def _apply_teacher_swap(sa: SessionAssignment, new_tid: UUID) -> None:
            old_tid = sa.teacher_id
            abs_s, abs_e = sa.abs_start, sa.abs_end
            dur = sa.end_minute - sa.start_minute
            iso_s = sa.session_date.isocalendar()
            wk_s = (iso_s[0], iso_s[1])
            if (abs_s, abs_e) in teacher_intervals[old_tid]:
                teacher_intervals[old_tid].remove((abs_s, abs_e))
            teacher_day_mins[(old_tid, sa.session_date)] -= dur
            teacher_week_mins[(old_tid, wk_s)] -= dur
            sa.teacher_id = new_tid
            teacher_intervals[new_tid].append((abs_s, abs_e))
            teacher_day_mins[(new_tid, sa.session_date)] += dur
            teacher_week_mins[(new_tid, wk_s)] += dur

        # Try to satisfy min bounds for each teacher type by swapping from over-quota or other types
        for target_type, bounds in cls.teacher_quota.items():
            min_q = int(bounds.get("min", 0))
            candidates_t = by_type_teachers.get(target_type, [])
            if not candidates_t:
                continue
            counts = _type_counts()
            while counts.get(target_type, 0) < min_q:
                swapped = False
                # Prioritize taking sessions from types that exceed their max_q, else any other type
                donor_sessions = sorted(
                    [sa for sa in c_list if (teachers.get(sa.teacher_id).teacher_type if teachers.get(sa.teacher_id) else "local") != target_type],
                    key=lambda sa: (
                        0 if counts.get(teachers.get(sa.teacher_id).teacher_type if teachers.get(sa.teacher_id) else "local", 0)
                        > int(cls.teacher_quota.get(teachers.get(sa.teacher_id).teacher_type if teachers.get(sa.teacher_id) else "local", {}).get("max", 999))
                        else 1
                    ),
                )
                for sa in donor_sessions:
                    t_shuffled = list(candidates_t)
                    rng.shuffle(t_shuffled)
                    for new_tid in t_shuffled:
                        if _can_swap_teacher(sa, new_tid):
                            _apply_teacher_swap(sa, new_tid)
                            swapped = True
                            break
                    if swapped:
                        break
                if not swapped:
                    break
                counts = _type_counts()

        # Also satisfy max bounds for each teacher type by swapping out to under-max types
        for target_type, bounds in cls.teacher_quota.items():
            max_q = int(bounds.get("max", 999))
            counts = _type_counts()
            while counts.get(target_type, 0) > max_q:
                swapped = False
                over_sessions = [
                    sa for sa in c_list
                    if (teachers.get(sa.teacher_id).teacher_type if teachers.get(sa.teacher_id) else "local") == target_type
                ]
                other_types = [
                    ot for ot in by_type_teachers
                    if ot != target_type and counts.get(ot, 0) < int(cls.teacher_quota.get(ot, {}).get("max", 999))
                ]
                candidates_other: List[UUID] = []
                for ot in other_types:
                    candidates_other.extend(by_type_teachers[ot])
                if not candidates_other:
                    break
                for sa in over_sessions:
                    t_shuffled = list(candidates_other)
                    rng.shuffle(t_shuffled)
                    for new_tid in t_shuffled:
                        if _can_swap_teacher(sa, new_tid):
                            _apply_teacher_swap(sa, new_tid)
                            swapped = True
                            break
                    if swapped:
                        break
                if not swapped:
                    break
                counts = _type_counts()


def _evaluate_csop_individual(
    ind: List[SessionAssignment],
    teachers: Dict[UUID, TeacherInput],
    rooms: Dict[UUID, RoomInput],
    classes: Dict[UUID, ClassInput],
    config: ScheduleConfig,
    op_hours: OperatingHoursConfig,
    date_range: Tuple[date, date],
) -> Tuple[float, int, PenaltyBreakdown]:
    h_count, _ = validate_hard_constraints(ind, teachers, rooms, classes, op_hours, date_range)
    bd = evaluate_soft_objective(ind, teachers, rooms, classes, config, op_hours)
    fitness = -(h_count * HARD_WEIGHT + bd.z_total)
    return fitness, h_count, bd


def run_ga_csop(
    classes: List[ClassInput],
    rooms: List[RoomInput],
    teachers: List[TeacherInput],
    op_hours: OperatingHoursConfig,
    config: ScheduleConfig,
    date_range: Tuple[date, date],
    progress_callback: Optional[Callable[[int, float, int], None]] = None,
) -> SolverResult:
    """Run the 5D CSOP Genetic Algorithm returning unified SolverResult."""
    t_start = _time.perf_counter()
    class_map = {c.class_id: c for c in classes}
    room_map = {r.room_id: r for r in rooms}
    teacher_map = {t.teacher_id: t for t in teachers}
    all_dates = _build_date_list(date_range)
    reqs = _session_requirements(class_map, all_dates)

    if not classes or not rooms or not teachers or not all_dates:
        return SolverResult(solver_status="NO_FEASIBLE", runtime_total=0.0)

    class_dates = {cid: _eligible_dates_for_class(c, all_dates) for cid, c in class_map.items()}
    class_starts = {cid: _generate_candidate_starts(c, op_hours) for cid, c in class_map.items()}
    class_rooms = {cid: _eligible_rooms_for_class(c, room_map) for cid, c in class_map.items()}
    req_cids = {cid for cid, _ in reqs}
    for cid in req_cids:
        if not class_dates.get(cid) or not class_starts.get(cid) or not class_rooms.get(cid):
            return SolverResult(
                assignments=[],
                solver_status="INFEASIBLE",
                hard_violations=1,
                runtime_total=_time.perf_counter() - t_start,
            )
    class_date_starts = {
        cid: _eligible_date_starts_for_class(c, class_dates[cid], class_starts[cid], op_hours)
        for cid, c in class_map.items()
    }

    rng = random.Random(config.solver_seed)
    population = [
        _create_csop_individual(reqs, class_map, teacher_map, room_map, op_hours, all_dates, rng=rng)
        for _ in range(config.population_size)
    ]

    best_ind: Optional[List[SessionAssignment]] = None
    best_fit = float("-inf")
    best_hard = 999999
    best_bd = PenaltyBreakdown()
    z_history: List[float] = []
    trace: List[Dict[str, Any]] = []
    stagnation = 0
    time_to_first_feasible: Optional[float] = None
    gen = 0
    stop_reason = "max_generations"
    reserve = min(2.0, 0.02 * config.time_limit_seconds) if config.time_limit_seconds > 0 else 0.0
    enable_repair = getattr(config, "enable_repair", True)
    enable_adaptive = getattr(config, "enable_adaptive_mutation", True)

    for gen in range(config.generations):
        if config.time_limit_seconds > 0 and (_time.perf_counter() - t_start) >= max(0.1, config.time_limit_seconds - reserve):
            stop_reason = "budget"
            break

        evals = [
            _evaluate_csop_individual(ind, teacher_map, room_map, class_map, config, op_hours, date_range)
            for ind in population
        ]
        fits = [e[0] for e in evals]
        gen_best_i = max(range(len(population)), key=lambda i: fits[i])
        g_fit, g_hard, g_bd = evals[gen_best_i]

        if g_fit > best_fit:
            best_fit = g_fit
            best_hard = g_hard
            best_bd = g_bd
            best_ind = copy.deepcopy(population[gen_best_i])
            stagnation = 0
        else:
            stagnation += 1

        if best_hard == 0 and time_to_first_feasible is None:
            time_to_first_feasible = _time.perf_counter() - t_start

        if best_hard == 0 and (not trace or abs(best_bd.z_total - trace[-1]["z_full"]) > 1e-12):
            zf = round(best_bd.z_total, 6)
            trace.append({
                "t_s": round(_time.perf_counter() - t_start, 4),
                "Z": zf,
                "z_full": zf,
                "z_partial": None,
                "phase": "ga",
                "evaluated": True,
            })

        if best_hard == 0:
            z_history.append(best_bd.z_total)
        if progress_callback:
            try:
                progress_callback(gen, best_fit, best_hard)
            except Exception:
                pass

        if getattr(config, "stop_on_first_feasible", False) and best_hard == 0:
            stop_reason = "first_feasible"
            break

        # Convergence check on Z (only when feasible)
        if best_hard == 0 and len(z_history) >= config.convergence_window:
            recent = z_history[-config.convergence_window:]
            if abs(recent[-1] - recent[0]) / max(1.0, abs(recent[-1])) < 0.001:
                stop_reason = "early_convergence"
                break

        # Adaptive mutation rate (K-A15: fixed mutation_rate if enable_adaptive_mutation=False)
        if enable_adaptive:
            sigs = {
                tuple((a.class_id, a.teacher_id, a.session_date, a.start_minute, a.room_id) for a in ind)
                for ind in population
            }
            diversity = len(sigs) / max(1, len(population))
            stag_ratio = min(1.0, stagnation / max(1, config.convergence_window))
            p_m = max(config.p_min, min(config.p_max, config.mutation_rate + config.beta1 * stag_ratio + config.beta2 * (1.0 - diversity)))
        else:
            p_m = config.mutation_rate

        # Elitism
        ranked = sorted(range(len(population)), key=lambda i: fits[i], reverse=True)
        next_gen = [copy.deepcopy(population[i]) for i in ranked[:config.elitism_count]]

        while len(next_gen) < config.population_size:
            t1 = rng.sample(range(len(population)), min(config.tournament_size, len(population)))
            p1 = population[max(t1, key=lambda i: fits[i])]
            t2 = rng.sample(range(len(population)), min(config.tournament_size, len(population)))
            p2 = population[max(t2, key=lambda i: fits[i])]

            if rng.random() < config.crossover_rate and len(p1) > 1:
                pt = rng.randint(1, len(p1) - 1)
                c1 = copy.deepcopy(p1[:pt]) + copy.deepcopy(p2[pt:])
                c2 = copy.deepcopy(p2[:pt]) + copy.deepcopy(p1[pt:])
            else:
                c1, c2 = copy.deepcopy(p1), copy.deepcopy(p2)

            for child in (c1, c2):
                for a in child:
                    if rng.random() < p_m:
                        cls = class_map[a.class_id]
                        pool_ds = class_date_starts[a.class_id]
                        if cls.sessions_per_week <= 7:
                            other_dates = {x.session_date for x in child if x is not a and x.class_id == a.class_id}
                            unused_ds = [ds for ds in pool_ds if ds[0] not in other_dates]
                            if unused_ds:
                                pool_ds = unused_ds
                        if cls.enforce_same_start_time:
                            other_starts = {x.start_minute for x in child if x is not a and x.class_id == a.class_id}
                            if other_starts:
                                same_s = [ds for ds in pool_ds if ds[1][0] in other_starts]
                                if same_s:
                                    pool_ds = same_s
                        cd, (s_m, e_m, slots) = rng.choice(pool_ds)
                        a.session_date = cd
                        a.start_minute, a.end_minute, a.time_slots = s_m, e_m, list(slots)
                        a.teacher_id = rng.choice(cls.eligible_teacher_ids) if cls.eligible_teacher_ids else a.teacher_id
                        if class_rooms[a.class_id]:
                            a.room_id = rng.choice(class_rooms[a.class_id])
                if enable_repair:
                    _repair_csop_individual(child, class_map, teacher_map, room_map, op_hours, all_dates, rng=rng)
                next_gen.append(child)
                if len(next_gen) >= config.population_size:
                    break

        population = next_gen[:config.population_size]

    best_ind = best_ind or population[0]
    h_count, h_details = validate_hard_constraints(best_ind, teacher_map, room_map, class_map, op_hours, date_range)
    bd = evaluate_soft_objective(best_ind, teacher_map, room_map, class_map, config, op_hours)
    rm = evaluate_room_metrics(best_ind, room_map, class_map, op_hours, date_range)
    status = "FEASIBLE" if h_count == 0 else "NO_FEASIBLE"

    runtime_total = _time.perf_counter() - t_start
    unused = max(0.0, config.time_limit_seconds - runtime_total) if config.time_limit_seconds > 0 else 0.0
    if status == "FEASIBLE" and (not trace or abs(trace[-1]["z_full"] - round(bd.z_total, 6)) > 1e-6):
        zf = round(bd.z_total, 6)
        trace.append({
            "t_s": round(runtime_total, 4),
            "Z": zf,
            "z_full": zf,
            "z_partial": None,
            "phase": "ga",
            "evaluated": True,
        })

    return SolverResult(
        assignments=best_ind,
        solver_status=status,
        hard_violations=h_count,
        hard_violation_details=h_details,
        objective_z=bd.z_total,
        objective_z_core=bd.z_core,
        penalty_breakdown=bd,
        runtime_total=runtime_total,
        runtime_ga=runtime_total,
        time_to_first_feasible=time_to_first_feasible,
        generations_run=gen + 1 if z_history else 0,
        ga_stop_reason=stop_reason,
        unused_time_s=unused,
        a_room=rm["A_room"],
        u_room=rm["U_room"],
        f_room=rm["F_room"],
        trace=trace,
    )
