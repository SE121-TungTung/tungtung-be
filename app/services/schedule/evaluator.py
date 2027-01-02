"""
Unified CSOP Hard-Constraint Validator & Soft-Objective Evaluator
=================================================================
Single source of truth for HC1-HC9 validation and normalized Z_core / Z
evaluation across GA, CP-SAT, HYBRID_SEQ, and HYBRID_SEL.

All interval checks use absolute minutes τ(d, h) and [τ(d, h), τ(d, h) + L_s).
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date
from typing import Any, Dict, List, Optional, Set, Tuple
from uuid import UUID

from app.services.schedule.models import (
    ClassInput,
    DAY_NAMES,
    OperatingHoursConfig,
    PenaltyBreakdown,
    RoomInput,
    ScheduleConfig,
    SessionAssignment,
    TeacherInput,
    UnavailabilityWindow,
    WEEKLY_PATTERN_DAYS,
    intervals_overlap,
    parse_unavailability_windows,
)

# Period minute ranges for P_pref evaluation
PERIOD_MINUTE_RANGES: Dict[str, Tuple[int, int]] = {
    "morning": (6 * 60, 12 * 60),
    "afternoon": (12 * 60, 17 * 60 + 30),
    "evening": (17 * 60 + 30, 23 * 60),
}


def _window_blocks_assignment(
    win: UnavailabilityWindow,
    a: SessionAssignment,
    op_hours: OperatingHoursConfig,
) -> bool:
    """Return True if an UnavailabilityWindow blocks SessionAssignment `a`."""
    # Match date or recurring day_of_week
    if win.specific_date is not None:
        if a.session_date != win.specific_date:
            return False
    elif win.day_of_week is not None:
        if a.session_date.weekday() != win.day_of_week:
            return False
    else:
        return False

    # Full-day block if no minute range and no blocked_slots
    if win.start_minute is None and win.end_minute is None and not win.blocked_slots:
        return True

    # Minute range block
    if win.start_minute is not None and win.end_minute is not None:
        if intervals_overlap(a.start_minute, a.end_minute, win.start_minute, win.end_minute):
            return True

    # Slot-based block (backward compat)
    if win.blocked_slots:
        if a.time_slots and any(s in win.blocked_slots for s in a.time_slots):
            return True
        for slot_num in win.blocked_slots:
            if slot_num in op_hours.fixed_slots:
                s_min, e_min = op_hours.fixed_slots[slot_num]
                if intervals_overlap(a.start_minute, a.end_minute, s_min, e_min):
                    return True

    return False


def validate_hard_constraints(
    assignments: List[SessionAssignment],
    teachers: Dict[UUID, TeacherInput],
    rooms: Dict[UUID, RoomInput],
    classes: Dict[UUID, ClassInput],
    op_hours: OperatingHoursConfig,
    date_range: Optional[Tuple[date, date]] = None,
) -> Tuple[int, List[Dict[str, Any]]]:
    """
    Validate all 9 Hard Constraints (HC1-HC9) on a candidate timetable.

    Returns:
        (total_violations, list_of_violation_dicts)
    """
    violations: List[Dict[str, Any]] = []

    def add_v(hc: str, reason: str, **meta: Any) -> None:
        violations.append({"constraint": hc, "reason": reason, **meta})

    # ── HC1: Completeness, date range, valid entities ────────────────────────
    seen_session_keys: Set[Tuple[UUID, int]] = set()
    for a in assignments:
        key = (a.class_id, a.session_index)
        if key in seen_session_keys:
            add_v("HC1", f"Duplicate session {a.session_index} for class {a.class_id}", class_id=str(a.class_id))
        seen_session_keys.add(key)

        if a.class_id not in classes:
            add_v("HC1", f"Unknown class {a.class_id}", class_id=str(a.class_id))
            continue
        if a.teacher_id not in teachers:
            add_v("HC1", f"Unknown teacher {a.teacher_id}", teacher_id=str(a.teacher_id))
        if a.room_id not in rooms:
            add_v("HC1", f"Unknown room {a.room_id}", room_id=str(a.room_id))
        if date_range is not None:
            if a.session_date < date_range[0] or a.session_date > date_range[1]:
                add_v("HC1", f"Session date {a.session_date} outside [{date_range[0]}, {date_range[1]}]", class_id=str(a.class_id))
        if a.end_minute <= a.start_minute:
            add_v("HC1", f"Invalid time interval [{a.start_minute}, {a.end_minute})", class_id=str(a.class_id))

    # ── HC2: Duration, Weekly Pattern & Same Start Time ──────────────────────
    class_sessions: Dict[UUID, List[SessionAssignment]] = defaultdict(list)
    for a in assignments:
        class_sessions[a.class_id].append(a)

    for cid, cls_assigns in class_sessions.items():
        cls = classes.get(cid)
        if not cls:
            continue

        allowed_days: Optional[Set[int]] = None
        if cls.weekly_pattern and cls.weekly_pattern in WEEKLY_PATTERN_DAYS:
            allowed_days = set(WEEKLY_PATTERN_DAYS[cls.weekly_pattern])

        start_minutes_seen: Set[int] = set()
        sessions_per_day: Dict[date, int] = defaultdict(int)
        for a in cls_assigns:
            sessions_per_day[a.session_date] += 1
            # Duration check in both flexible and fixed_slot modes
            dur = a.end_minute - a.start_minute
            if dur != cls.session_duration_minutes:
                add_v(
                    "HC2",
                    f"Class {cls.class_name} duration {dur} != required {cls.session_duration_minutes}",
                    class_id=str(cid),
                )
            # Weekly pattern check
            if allowed_days is not None and a.session_date.weekday() not in allowed_days:
                add_v(
                    "HC2",
                    f"Class {cls.class_name} scheduled on {a.day_name}, violates pattern {cls.weekly_pattern}",
                    class_id=str(cid),
                )
            start_minutes_seen.add(a.start_minute)

        if cls.sessions_per_week <= 7:
            for d_day, d_cnt in sessions_per_day.items():
                if d_cnt > 1:
                    for _ in range(d_cnt - 1):
                        add_v(
                            "HC2",
                            f"Class {cls.class_name} has {d_cnt} > 1 sessions on {d_day}",
                            class_id=str(cid),
                        )

        if cls.enforce_same_start_time and len(start_minutes_seen) > 1:
            add_v(
                "HC2",
                f"Class {cls.class_name} violates enforce_same_start_time ({sorted(start_minutes_seen)})",
                class_id=str(cid),
            )

    # ── HC3: No Class / Shared Student-Group Overlap ─────────────────────────
    group_sessions: Dict[str, List[SessionAssignment]] = defaultdict(list)
    for a in assignments:
        group_sessions[f"class:{a.class_id}"].append(a)
        cls = classes.get(a.class_id)
        if cls:
            for gid in cls.shared_student_group_ids:
                group_sessions[f"group:{gid}"].append(a)

    for gkey, g_assigns in group_sessions.items():
        g_sorted = sorted(g_assigns, key=lambda x: x.abs_start)
        for i in range(len(g_sorted) - 1):
            a1, a2 = g_sorted[i], g_sorted[i + 1]
            if intervals_overlap(a1.abs_start, a1.abs_end, a2.abs_start, a2.abs_end):
                v_kwargs: Dict[str, Any] = {
                    "group": gkey,
                    "session_date": str(a1.session_date),
                }
                if gkey.startswith("class:"):
                    v_kwargs["class_id"] = str(a1.class_id)
                add_v(
                    "HC3",
                    f"Student group/class overlap on {gkey} at {a1.session_date}",
                    **v_kwargs,
                )

    # ── HC4: Teacher Eligibility, No Overlap & Daily/Weekly Caps ─────────────
    teacher_sessions: Dict[UUID, List[SessionAssignment]] = defaultdict(list)
    for a in assignments:
        teacher_sessions[a.teacher_id].append(a)
        cls = classes.get(a.class_id)
        if cls and cls.eligible_teacher_ids and a.teacher_id not in cls.eligible_teacher_ids:
            add_v(
                "HC4",
                f"Teacher {a.teacher_id} not eligible for class {cls.class_name}",
                class_id=str(a.class_id),
                teacher_id=str(a.teacher_id),
                session_date=str(a.session_date),
            )

    for tid, t_assigns in teacher_sessions.items():
        teacher = teachers.get(tid)
        t_sorted = sorted(t_assigns, key=lambda x: x.abs_start)
        # Overlap
        for i in range(len(t_sorted) - 1):
            a1, a2 = t_sorted[i], t_sorted[i + 1]
            if intervals_overlap(a1.abs_start, a1.abs_end, a2.abs_start, a2.abs_end):
                add_v(
                    "HC4",
                    f"Teacher {tid} double-booked on {a1.session_date}",
                    teacher_id=str(tid),
                    session_date=str(a1.session_date),
                )
        if teacher:
            # Daily cap
            by_day: Dict[date, int] = defaultdict(int)
            by_week: Dict[Tuple[int, int], int] = defaultdict(int)
            for a in t_assigns:
                dur = a.end_minute - a.start_minute
                by_day[a.session_date] += dur
                iso = a.session_date.isocalendar()
                by_week[(iso[0], iso[1])] += dur

            for d, total_min in by_day.items():
                if total_min > teacher.max_daily_minutes:
                    add_v(
                        "HC4",
                        f"Teacher {tid} daily load {total_min}m > cap {teacher.max_daily_minutes}m on {d}",
                        teacher_id=str(tid),
                        session_date=str(d),
                    )
            for wk, total_min in by_week.items():
                if total_min > teacher.max_weekly_minutes:
                    add_v(
                        "HC4",
                        f"Teacher {tid} weekly load {total_min}m > cap {teacher.max_weekly_minutes}m in week {wk}",
                        teacher_id=str(tid),
                    )

    # ── HC5: Teacher, Room & Class Unavailability Windows ────────────────────
    for a in assignments:
        teacher = teachers.get(a.teacher_id)
        if teacher:
            for win in teacher.unavailability_windows:
                if _window_blocks_assignment(win, a, op_hours):
                    add_v(
                        "HC5",
                        f"Teacher {a.teacher_id} unavailable on {a.session_date} ({win.reason or 'blocked'})",
                        teacher_id=str(a.teacher_id),
                        session_date=str(a.session_date),
                    )
                    break

        room = rooms.get(a.room_id)
        if room:
            if room.status != "available":
                add_v(
                    "HC5",
                    f"Room {room.name} status is {room.status}",
                    room_id=str(a.room_id),
                    session_date=str(a.session_date),
                )
            for win in room.unavailability_windows:
                if _window_blocks_assignment(win, a, op_hours):
                    add_v(
                        "HC5",
                        f"Room {room.name} unavailable on {a.session_date}",
                        room_id=str(a.room_id),
                        session_date=str(a.session_date),
                    )
                    break

        cls = classes.get(a.class_id)
        if cls and cls.unavailable_slots:
            for win in parse_unavailability_windows(cls.unavailable_slots):
                if _window_blocks_assignment(win, a, op_hours):
                    add_v(
                        "HC5",
                        f"Class {cls.class_name} unavailable on {a.session_date} ({win.reason or 'blocked'})",
                        class_id=str(a.class_id),
                        session_date=str(a.session_date),
                    )
                    break

    # ── HC6: No Room Overlap + Changeover Buffer θ_room ──────────────────────
    room_sessions: Dict[UUID, List[SessionAssignment]] = defaultdict(list)
    for a in assignments:
        room_sessions[a.room_id].append(a)

    for rid, r_assigns in room_sessions.items():
        room = rooms.get(rid)
        buf = room.changeover_buffer_minutes if room else 0
        r_sorted = sorted(r_assigns, key=lambda x: x.abs_start)
        for i in range(len(r_sorted) - 1):
            a1, a2 = r_sorted[i], r_sorted[i + 1]
            if intervals_overlap(a1.abs_start, a1.abs_end, a2.abs_start, a2.abs_end, buffer=buf):
                add_v(
                    "HC6",
                    f"Room {rid} overlap/buffer({buf}m) violation on {a1.session_date}",
                    room_id=str(rid),
                    session_date=str(a1.session_date),
                )

    # ── HC7: Room Capacity, Room Type & Equipment ────────────────────────────
    for a in assignments:
        cls = classes.get(a.class_id)
        room = rooms.get(a.room_id)
        if not cls or not room:
            continue
        if room.capacity < cls.current_students:
            add_v(
                "HC7",
                f"Room {room.name} capacity {room.capacity} < students {cls.current_students}",
                class_id=str(a.class_id),
                room_id=str(a.room_id),
            )
        if cls.required_room_type and room.room_type != cls.required_room_type:
            add_v(
                "HC7",
                f"Room {room.name} type {room.room_type} != required {cls.required_room_type}",
                class_id=str(a.class_id),
                room_id=str(a.room_id),
            )
        if cls.required_equipment:
            missing = set(cls.required_equipment) - set(room.equipment)
            if missing:
                add_v(
                    "HC7",
                    f"Room {room.name} missing equipment {sorted(missing)}",
                    class_id=str(a.class_id),
                    room_id=str(a.room_id),
                )

    # ── HC8: Operating Hours & Break Windows ─────────────────────────────────
    for a in assignments:
        if a.start_minute < op_hours.open_minute or a.end_minute > op_hours.close_minute:
            add_v(
                "HC8",
                f"Session [{a.start_minute}, {a.end_minute}) outside operating hours [{op_hours.open_minute}, {op_hours.close_minute})",
                class_id=str(a.class_id),
            )
        for b_start, b_end in op_hours.break_windows:
            if intervals_overlap(a.start_minute, a.end_minute, b_start, b_end):
                add_v(
                    "HC8",
                    f"Session [{a.start_minute}, {a.end_minute}) overlaps break [{b_start}, {b_end})",
                    class_id=str(a.class_id),
                )

    # ── HC9: Native / Local Teacher Quotas per Class in Scheduling Window ───
    for cid, cls in classes.items():
        if not cls.teacher_quota:
            continue
        cls_assigns = class_sessions.get(cid, [])
        if not cls_assigns:
            continue
        counts: Dict[str, int] = defaultdict(int)
        for a in cls_assigns:
            t = teachers.get(a.teacher_id)
            t_type = t.teacher_type if t else "local"
            counts[t_type] += 1
        for t_type, bounds in cls.teacher_quota.items():
            c = counts.get(t_type, 0)
            min_q = bounds.get("min", 0)
            max_q = bounds.get("max", 999)
            if c < min_q:
                for _ in range(min_q - c):
                    add_v(
                        "HC9",
                        f"Class {cls.class_name} {t_type} teacher count {c} < min {min_q}",
                        class_id=str(cid),
                    )
            elif c > max_q:
                for _ in range(c - max_q):
                    add_v(
                        "HC9",
                        f"Class {cls.class_name} {t_type} teacher count {c} > max {max_q}",
                        class_id=str(cid),
                    )

    return len(violations), violations


def validate_hc9_input_data_detailed(
    classes: Dict[UUID, ClassInput],
    teachers: Dict[UUID, TeacherInput],
    total_sessions_by_class: Dict[UUID, int],
) -> Tuple[List[Tuple[UUID, str, str]], List[UUID]]:
    """
    Validate HC9 input quota consistency (Report Section 3.2 conditions 1-4).
    Returns (list of (class_id, class_name, error_message), weak_quota_class_ids).
    """
    detailed_errors: List[Tuple[UUID, str, str]] = []
    weak_classes: List[UUID] = []

    for cid, cls in classes.items():
        if not cls.teacher_quota:
            continue
        n_s = total_sessions_by_class.get(cid, 0)
        n_bounds = cls.teacher_quota.get("native", {"min": 0, "max": n_s})
        l_bounds = cls.teacher_quota.get("local", {"min": 0, "max": n_s})
        n_min, n_max = int(n_bounds.get("min", 0)), int(n_bounds.get("max", n_s))
        l_min, l_max = int(l_bounds.get("min", 0)), int(l_bounds.get("max", n_s))

        # Condition 1: arithmetic validity
        if not (0 <= n_min <= n_max <= n_s) or not (0 <= l_min <= l_max <= n_s):
            detailed_errors.append((
                cid,
                cls.class_name,
                f"Lớp {cls.class_name}: định mức số buổi GV nước ngoài/GV Việt Nam không hợp lệ với {n_s} buổi trong kỳ.",
            ))
            continue

        # Condition 2: sum compatibility
        if n_min + l_min > n_s or n_s > n_max + l_max:
            detailed_errors.append((
                cid,
                cls.class_name,
                f"Lớp {cls.class_name}: tổng số buổi tối thiểu/tối đa của GV nước ngoài và GV Việt Nam không khớp với {n_s} buổi trong kỳ.",
            ))
            continue

        # Condition 3: effective native interval [a_c, b_c]
        a_c = max(n_min, n_s - l_max)
        b_c = min(n_max, n_s - l_min)
        if a_c > b_c:
            detailed_errors.append((
                cid,
                cls.class_name,
                f"Lớp {cls.class_name}: không tìm được số buổi GV nước ngoài hợp lệ từ định mức hiện tại.",
            ))
            continue

        # Condition 4: sufficient eligible teachers by type
        elig = [teachers[tid] for tid in cls.eligible_teacher_ids if tid in teachers]
        has_native = any(t.teacher_type == "native" for t in elig)
        has_local = any(t.teacher_type == "local" for t in elig)
        e_n = n_s if has_native else 0
        e_l = n_s if has_local else 0
        if max(a_c, n_s - e_l) > min(b_c, e_n):
            detailed_errors.append((
                cid,
                cls.class_name,
                f"Lớp {cls.class_name}: chưa có đủ giáo viên nước ngoài hoặc giáo viên Việt Nam đủ điều kiện dạy theo định mức đã đặt.",
            ))
            continue

        if n_min == 0 or l_min == 0:
            weak_classes.append(cid)

    return detailed_errors, weak_classes


def validate_hc9_input_data(
    classes: Dict[UUID, ClassInput],
    teachers: Dict[UUID, TeacherInput],
    total_sessions_by_class: Dict[UUID, int],
) -> Tuple[List[str], List[UUID]]:
    """
    Validate HC9 input quota consistency (Report Section 3.2 conditions 1-4).
    Returns (error_messages, weak_quota_class_ids).
    """
    detailed_errors, weak_classes = validate_hc9_input_data_detailed(
        classes, teachers, total_sessions_by_class
    )
    return [msg for _, _, msg in detailed_errors], weak_classes


# ============================================================================
# UNIFIED SOFT OBJECTIVE EVALUATOR (Section III)
# ============================================================================

def evaluate_soft_objective(
    assignments: List[SessionAssignment],
    teachers: Dict[UUID, TeacherInput],
    rooms: Dict[UUID, RoomInput],
    classes: Dict[UUID, ClassInput],
    config: ScheduleConfig,
    op_hours: OperatingHoursConfig,
) -> PenaltyBreakdown:
    """
    Compute normalized soft objective:
        Z_core = w_consec * P_consec + w_compact * P_compact + w_pref * P_pref + w_cap * P_cap
        Z      = Z_core + w_stab * P_stab + w_load * P_load
    All components P_* are normalized in [0, 1] (or ~[0, 1]).
    """
    if not assignments:
        return PenaltyBreakdown()

    n_sessions = len(assignments)
    op_span = max(1, op_hours.close_minute - op_hours.open_minute)

    # Group by (teacher_id, session_date) and (teacher_id, iso_week)
    teacher_day: Dict[Tuple[UUID, date], List[SessionAssignment]] = defaultdict(list)
    teacher_week_days: Dict[Tuple[UUID, Tuple[int, int]], Set[int]] = defaultdict(set)
    teacher_week_mins: Dict[Tuple[UUID, Tuple[int, int]], int] = defaultdict(int)

    for a in assignments:
        teacher_day[(a.teacher_id, a.session_date)].append(a)
        iso = a.session_date.isocalendar()
        teacher_week_days[(a.teacher_id, (iso[0], iso[1]))].add(a.session_date.weekday())
        teacher_week_mins[(a.teacher_id, (iso[0], iso[1]))] += (a.end_minute - a.start_minute)

    # ── P_consec: excess consecutive sessions per teacher-day ────────────────
    consec_excess = 0
    for td_assigns in teacher_day.values():
        if len(td_assigns) <= config.max_consecutive_sessions:
            continue
        sorted_a = sorted(td_assigns, key=lambda x: x.start_minute)
        streak = 1
        for i in range(1, len(sorted_a)):
            gap = sorted_a[i].start_minute - sorted_a[i - 1].end_minute
            if 0 <= gap <= config.max_consecutive_gap_minutes:
                streak += 1
            else:
                if streak > config.max_consecutive_sessions:
                    consec_excess += streak - config.max_consecutive_sessions
                streak = 1
        if streak > config.max_consecutive_sessions:
            consec_excess += streak - config.max_consecutive_sessions

    p_consec = consec_excess / max(1, n_sessions)

    # ── P_gap & P_spread -> P_compact ────────────────────────────────────────
    total_gap_norm = 0.0
    multi_session_days = 0
    for td_assigns in teacher_day.values():
        if len(td_assigns) < 2:
            continue
        multi_session_days += 1
        sorted_a = sorted(td_assigns, key=lambda x: x.start_minute)
        day_gap = 0
        for i in range(1, len(sorted_a)):
            raw_gap = max(0, sorted_a[i].start_minute - sorted_a[i - 1].end_minute)
            # Subtract break windows that fall inside the gap
            for b_start, b_end in op_hours.break_windows:
                overlap_start = max(sorted_a[i - 1].end_minute, b_start)
                overlap_end = min(sorted_a[i].start_minute, b_end)
                if overlap_end > overlap_start:
                    raw_gap -= (overlap_end - overlap_start)
            day_gap += max(0, raw_gap)
        total_gap_norm += day_gap / op_span

    p_gap = total_gap_norm / max(1, multi_session_days) if multi_session_days > 0 else 0.0

    # P_spread: average fraction of week days used per teacher-week
    if teacher_week_days:
        p_spread = sum(len(days) / 7.0 for days in teacher_week_days.values()) / len(teacher_week_days)
    else:
        p_spread = 0.0

    p_compact = 0.5 * p_gap + 0.5 * p_spread

    # ── P_pref: preference mismatch ──────────────────────────────────────────
    period_ranges = op_hours.period_ranges or PERIOD_MINUTE_RANGES
    pref_mismatches = 0.0
    for a in assignments:
        cls = classes.get(a.class_id)
        teacher = teachers.get(a.teacher_id)
        session_mid = (a.start_minute + a.end_minute) / 2.0
        mismatch = 0.0

        # Class preferred_time_period
        if cls and cls.preferred_time_period and cls.preferred_time_period in period_ranges:
            lo, hi = period_ranges[cls.preferred_time_period]
            if not (lo <= session_mid <= hi):
                mismatch += 0.5

        # Class preferred_slots
        if cls and cls.preferred_slots:
            matched_slot = False
            for ps in cls.preferred_slots:
                if str(ps.get("day", "")).lower() == a.day_name:
                    ps_slots = ps.get("slots", [])
                    if not ps_slots or any(s in ps_slots for s in a.time_slots):
                        matched_slot = True
                        break
            if not matched_slot:
                mismatch += 0.5

        # Teacher preferred_time_period
        if teacher and teacher.preferred_time_period and teacher.preferred_time_period in period_ranges:
            lo, hi = period_ranges[teacher.preferred_time_period]
            if not (lo <= session_mid <= hi):
                mismatch += 0.5

        pref_mismatches += min(1.0, mismatch)

    p_pref = pref_mismatches / max(1, n_sessions)

    # ── P_cap: wasted room capacity ratio ────────────────────────────────────
    cap_waste_sum = 0.0
    for a in assignments:
        cls = classes.get(a.class_id)
        room = rooms.get(a.room_id)
        if cls and room and room.capacity > 0:
            waste = max(0, room.capacity - cls.current_students) / room.capacity
            cap_waste_sum += waste
    p_cap = cap_waste_sum / max(1, n_sessions)

    # ── P_stab: deviation from baseline_assignments ──────────────────────────
    p_stab = 0.0
    if config.baseline_assignments:
        baseline_map: Dict[Tuple[str, str], Tuple[int, str]] = {}
        for b in config.baseline_assignments:
            b_cid = str(b.get("class_id"))
            b_date = str(b.get("session_date"))
            b_start = int(b.get("start_minute", 0))
            b_room = str(b.get("room_id", ""))
            baseline_map[(b_cid, b_date)] = (b_start, b_room)

        diffs = 0
        for a in assignments:
            key = (str(a.class_id), str(a.session_date))
            if key not in baseline_map or baseline_map[key] != (a.start_minute, str(a.room_id)):
                diffs += 1
        p_stab = diffs / max(1, n_sessions)

    # ── P_load: teacher weekly load imbalance ────────────────────────────────
    p_load = 0.0
    if len(teacher_week_mins) > 1:
        loads = list(teacher_week_mins.values())
        mean_load = sum(loads) / len(loads)
        if mean_load > 0:
            variance = sum((x - mean_load) ** 2 for x in loads) / len(loads)
            std_dev = variance ** 0.5
            p_load = min(1.0, std_dev / mean_load)

    z_core = (
        config.w_consec * p_consec
        + config.w_compact * p_compact
        + config.w_pref * p_pref
        + config.w_cap * p_cap
    )
    z_total = z_core + config.w_stab * p_stab + config.w_load * p_load

    return PenaltyBreakdown(
        p_consec=p_consec,
        p_gap=p_gap,
        p_spread=p_spread,
        p_compact=p_compact,
        p_pref=p_pref,
        p_cap=p_cap,
        p_stab=p_stab,
        p_load=p_load,
        z_core=z_core,
        z_total=z_total,
    )


def _subtract_interval(
    segments: List[Tuple[int, int]],
    cut_s: int,
    cut_e: int,
) -> List[Tuple[int, int]]:
    out: List[Tuple[int, int]] = []
    for s, e in segments:
        if cut_e <= s or cut_s >= e:
            out.append((s, e))
        else:
            if s < cut_s:
                out.append((s, cut_s))
            if cut_e < e:
                out.append((cut_e, e))
    return out


def _room_available_segments_for_day(
    room: RoomInput,
    d: date,
    op_hours: OperatingHoursConfig,
) -> List[Tuple[int, int]]:
    if room.status != "available":
        return []
    segs: List[Tuple[int, int]] = [(op_hours.open_minute, op_hours.close_minute)]
    for bs, be in op_hours.break_windows:
        segs = _subtract_interval(segs, bs, be)
    for win in room.unavailability_windows:
        matched = False
        if win.specific_date is not None:
            matched = win.specific_date == d
        elif win.day_of_week is not None:
            matched = d.weekday() == win.day_of_week
        if not matched:
            continue
        if win.start_minute is None and win.end_minute is None and not win.blocked_slots:
            return []
        if win.start_minute is not None and win.end_minute is not None:
            segs = _subtract_interval(segs, win.start_minute, win.end_minute)
        if win.blocked_slots:
            for sl in win.blocked_slots:
                if sl in op_hours.fixed_slots:
                    s_m, e_m = op_hours.fixed_slots[sl]
                    segs = _subtract_interval(segs, s_m, e_m)
    return [(s, e) for s, e in segs if e > s]


def evaluate_room_metrics(
    assignments: List[SessionAssignment],
    rooms: Dict[UUID, RoomInput],
    classes: Dict[UUID, ClassInput],
    op_hours: OperatingHoursConfig,
    date_range: Tuple[date, date],
) -> Dict[str, float]:
    """
    Compute non-objective room utilization tracking metrics (Section 3.4, K-A18):
    - A_room: total available room-minutes in date_range
    - U_room: sum(L_s) / A_room
    - F_room: total dead gap minutes (0 < g < L_min) / A_room
    """
    from datetime import timedelta

    if not rooms or date_range[1] < date_range[0]:
        return {"A_room": 0.0, "U_room": 0.0, "F_room": 0.0}

    l_min = min((c.session_duration_minutes for c in classes.values()), default=0)
    by_room_day: Dict[Tuple[UUID, date], List[SessionAssignment]] = defaultdict(list)
    for a in assignments:
        by_room_day[(a.room_id, a.session_date)].append(a)

    a_room = 0.0
    dead_gap = 0.0
    d = date_range[0]
    while d <= date_range[1]:
        for rid, room in rooms.items():
            segs = _room_available_segments_for_day(room, d, op_hours)
            if not segs:
                continue
            a_room += sum(e - s for s, e in segs)
            day_assigns = by_room_day.get((rid, d), [])
            if not day_assigns or l_min <= 0:
                continue
            theta = max(0, room.changeover_buffer_minutes)
            day_assigns_sorted = sorted(day_assigns, key=lambda x: x.start_minute)
            for seg_s, seg_e in segs:
                in_seg = [a for a in day_assigns_sorted if a.start_minute >= seg_s and a.end_minute <= seg_e]
                if not in_seg:
                    continue
                g_head = in_seg[0].start_minute - seg_s
                if 0 < g_head < l_min:
                    dead_gap += g_head
                for idx in range(len(in_seg) - 1):
                    g_mid = in_seg[idx + 1].start_minute - (in_seg[idx].end_minute + theta)
                    if 0 < g_mid < l_min:
                        dead_gap += g_mid
                g_tail = seg_e - (in_seg[-1].end_minute + theta)
                if 0 < g_tail < l_min:
                    dead_gap += g_tail
        d += timedelta(days=1)

    if a_room <= 0:
        return {"A_room": 0.0, "U_room": 0.0, "F_room": 0.0}

    used_minutes = float(sum(max(0, a.end_minute - a.start_minute) for a in assignments))
    return {
        "A_room": float(a_room),
        "U_room": used_minutes / a_room,
        "F_room": float(dead_gap) / a_room,
    }
