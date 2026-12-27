"""
Shared CSOP Scheduling Data Models
==================================
Pure Python dataclasses for the revised CSOP scheduling model:
- 5D decision space (s, q, d, h, r) on a 15-minute discrete grid
- Absolute minute mapping τ(d, h) = d * 1440 + h for HC1-HC9 interval overlap checks
- Normalized unified objective Z_core + optional Z_stab / Z_load
- Supports both `fixed_slot` (backward-compat) and `flexible` (15-min grid) modes.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, time, timedelta
from typing import Any, Dict, List, Optional, Set, Tuple
from uuid import UUID

# Weekly pattern presets (day_of_week: 0=Monday .. 6=Sunday)
WEEKLY_PATTERN_DAYS: Dict[str, List[int]] = {
    "mon_wed_fri": [0, 2, 4],
    "tue_thu_sat": [1, 3, 5],
    "sat_sun": [5, 6],
    "mon_thu": [0, 3],
    "tue_fri": [1, 4],
    "wed_sat": [2, 5],
}

DAY_NAMES = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
DAY_NAME_TO_INDEX: Dict[str, int] = {d: i for i, d in enumerate(DAY_NAMES)}

# Default fixed-slot minute windows (mirrors SYSTEM_TIME_SLOTS)
DEFAULT_FIXED_SLOTS: Dict[int, Tuple[int, int]] = {
    1: (8 * 60, 9 * 60 + 30),        # 08:00 - 09:30 (90 min)
    2: (9 * 60 + 45, 11 * 60 + 15),  # 09:45 - 11:15 (90 min)
    3: (13 * 60, 14 * 60 + 30),      # 13:00 - 14:30 (90 min)
    4: (14 * 60 + 45, 16 * 60 + 15), # 14:45 - 16:15 (90 min)
    5: (18 * 60, 19 * 60 + 30),      # 18:00 - 19:30 (90 min)
    6: (19 * 60 + 45, 21 * 60 + 15), # 19:45 - 21:15 (90 min)
}

# Default period minute ranges (mirrors schedule_config_service defaults)
DEFAULT_PERIOD_RANGES: Dict[str, Tuple[int, int]] = {
    "morning": (8 * 60, 12 * 60),
    "afternoon": (13 * 60, 17 * 60 + 30),
    "evening": (17 * 60 + 30, 21 * 60 + 30),
}

# Canonical class statuses eligible for automated scheduling & snapshots
SCHEDULABLE_CLASS_STATUSES: Tuple[str, ...] = ("active", "scheduled", "open", "ongoing")


def time_to_minutes(t: time) -> int:
    """Convert datetime.time to minutes since midnight."""
    return t.hour * 60 + t.minute


def minutes_to_time(m: int) -> time:
    """Convert minutes since midnight to datetime.time."""
    m = max(0, min(24 * 60 - 1, int(m)))
    return time(hour=m // 60, minute=m % 60)


def tau(session_date: date, minute_of_day: int, ref_date: Optional[date] = None) -> int:
    """
    Absolute minute coordinate τ(d, h) = (d - ref_date).days * 1440 + h.
    If ref_date is None, uses session_date.toordinal() * 1440 + minute_of_day.
    """
    if ref_date is None:
        return session_date.toordinal() * 1440 + minute_of_day
    return (session_date - ref_date).days * 1440 + minute_of_day


def intervals_overlap(a_start: int, a_end: int, b_start: int, b_end: int, buffer: int = 0) -> bool:
    """
    True iff [a_start, a_end) and [b_start, b_end) overlap or are closer than `buffer` minutes.
    Specifically: a_start < b_end + buffer and b_start < a_end + buffer.
    """
    return a_start < (b_end + buffer) and b_start < (a_end + buffer)


def times_overlap(
    a_start: Optional[time],
    a_end: Optional[time],
    b_start: Optional[time],
    b_end: Optional[time],
    buffer_minutes: int = 0,
) -> bool:
    """True iff [a_start, a_end) and [b_start, b_end) overlap (or within buffer_minutes)."""
    if (
        not isinstance(a_start, time)
        or not isinstance(a_end, time)
        or not isinstance(b_start, time)
        or not isinstance(b_end, time)
    ):
        return False
    return intervals_overlap(
        time_to_minutes(a_start),
        time_to_minutes(a_end),
        time_to_minutes(b_start),
        time_to_minutes(b_end),
        buffer=max(0, int(buffer_minutes or 0)),
    )


def parse_hhmm_to_minutes(val: Any) -> Optional[int]:
    """Parse int minutes, datetime.time, or 'HH:MM' / 'HH:MM:SS' string to minutes since midnight."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val if 0 <= val <= 1440 else None
    if isinstance(val, time):
        return val.hour * 60 + val.minute
    if isinstance(val, str):
        parts = val.strip().split(":")
        if len(parts) not in (2, 3):
            return None
        try:
            hh = int(parts[0])
            mm = int(parts[1])
            if 0 <= hh <= 23 and 0 <= mm <= 59:
                return hh * 60 + mm
            if hh == 24 and mm == 0:
                return 1440
        except ValueError:
            return None
    return None


def parse_unavailability_entry(entry: Dict[str, Any]) -> Optional["UnavailabilityWindow"]:
    """Parse a single JSONB unavailability rule into an UnavailabilityWindow."""
    if not isinstance(entry, dict):
        return None

    specific_dt: Optional[date] = None
    day_idx: Optional[int] = None

    raw_date = entry.get("date") or entry.get("unavailable_date")
    if raw_date:
        try:
            specific_dt = (
                raw_date
                if isinstance(raw_date, date)
                else date.fromisoformat(str(raw_date))
            )
        except ValueError:
            return None
    elif entry.get("day"):
        day_idx = DAY_NAME_TO_INDEX.get(str(entry["day"]).strip().lower())
        if day_idx is None:
            return None
    elif entry.get("day_of_week") is not None:
        try:
            candidate = int(entry["day_of_week"])
            if 0 <= candidate <= 6:
                day_idx = candidate
        except (TypeError, ValueError):
            return None

    if specific_dt is None and day_idx is None:
        return None

    raw_blocked = entry.get("slots")
    blocked_slots = (
        [int(s) for s in raw_blocked]
        if isinstance(raw_blocked, list) and raw_blocked
        else None
    )

    start_min = parse_hhmm_to_minutes(
        entry.get("start_minute") if entry.get("start_minute") is not None else entry.get("start_time")
    )
    end_min = parse_hhmm_to_minutes(
        entry.get("end_minute") if entry.get("end_minute") is not None else entry.get("end_time")
    )

    if (start_min is None) != (end_min is None):
        start_min = None
        end_min = None
    elif start_min is not None and end_min is not None and start_min >= end_min:
        start_min = None
        end_min = None
        if not blocked_slots:
            return None

    return UnavailabilityWindow(
        specific_date=specific_dt,
        day_of_week=day_idx,
        start_minute=start_min,
        end_minute=end_min,
        blocked_slots=blocked_slots,
        reason=entry.get("reason"),
    )


def parse_unavailability_windows(raw: Any) -> List["UnavailabilityWindow"]:
    """Convert JSONB unavailability list (or JSON string) into UnavailabilityWindow objects."""
    if not raw:
        return []
    if isinstance(raw, str):
        import json as _json
        try:
            raw = _json.loads(raw)
        except Exception:
            return []
    if not isinstance(raw, list):
        return []
    windows: List[UnavailabilityWindow] = []
    for entry in raw:
        win = parse_unavailability_entry(entry)
        if win is not None:
            windows.append(win)
    return windows


# ============================================================================
# INPUT DATACLASSES
# ============================================================================

@dataclass
class UnavailabilityWindow:
    """
    Represents a blocked time window (HC5) for a teacher, room, or class.
    Supports either a specific date or a recurring day_of_week (0=Mon..6=Sun).
    If start_minute/end_minute are None, the entire day is blocked.
    """
    specific_date: Optional[date] = None
    day_of_week: Optional[int] = None
    start_minute: Optional[int] = None
    end_minute: Optional[int] = None
    blocked_slots: Optional[List[int]] = None
    reason: Optional[str] = None


@dataclass
class TeacherInput:
    """Teacher entity with CSOP attributes (HC4, HC5, HC9, P_pref, P_load)."""
    teacher_id: UUID
    name: str = ""
    teacher_type: str = "local"           # 'native' | 'local'
    contract_type: str = "full_time"      # 'full_time' | 'part_time'
    max_daily_minutes: int = 240          # W_q^day (HC4), e.g. 4h = 240 min
    max_weekly_minutes: int = 1200        # W_q^week (HC4), e.g. 20h = 1200 min
    min_weekly_minutes: int = 0           # Optional lower bound for P_load
    qualified_course_types: List[str] = field(default_factory=list)
    qualified_levels: List[str] = field(default_factory=list)
    preferred_time_period: Optional[str] = None  # 'morning' | 'afternoon' | 'evening'
    unavailability_windows: List[UnavailabilityWindow] = field(default_factory=list)


@dataclass
class RoomInput:
    """Room entity with CSOP attributes (HC6, HC7, P_cap)."""
    room_id: UUID
    name: str
    capacity: int
    room_type: str = "classroom"
    equipment: List[str] = field(default_factory=list)
    changeover_buffer_minutes: int = 0    # θ_room (HC6)
    status: str = "available"
    unavailability_windows: List[UnavailabilityWindow] = field(default_factory=list)


@dataclass
class ClassInput:
    """Class entity with CSOP attributes (HC1-HC9)."""
    class_id: UUID
    class_name: str
    eligible_teacher_ids: List[UUID]      # Q_s (HC4); if empty, falls back to [default_teacher_id]
    default_teacher_id: Optional[UUID] = None
    preferred_room_id: Optional[UUID] = None
    current_students: int = 0
    max_students: int = 25
    sessions_per_week: int = 2
    session_duration_minutes: int = 90    # L_s (HC2)
    weekly_pattern: Optional[str] = None  # 'mon_wed_fri'|'tue_thu_sat'|'sat_sun'|'custom'|None
    enforce_same_start_time: bool = False # HC2: uniform start time across sessions
    required_room_type: Optional[str] = None  # HC7
    required_equipment: List[str] = field(default_factory=list)  # HC7
    teacher_quota: Dict[str, Dict[str, int]] = field(default_factory=dict)  # HC9: {"native": {"min":0,"max":99}}
    shared_student_group_ids: List[str] = field(default_factory=list)  # HC3
    preferred_time_period: Optional[str] = None  # 'morning'|'afternoon'|'evening'
    preferred_slots: List[Dict[str, Any]] = field(default_factory=list)
    unavailable_slots: List[Dict[str, Any]] = field(default_factory=list)
    course_type: Optional[str] = None
    course_level: Optional[str] = None
    start_date: Optional[date] = None
    end_date: Optional[date] = None

    def __post_init__(self):
        if self.current_students <= 0:
            self.current_students = self.max_students
        if not self.eligible_teacher_ids and self.default_teacher_id is not None:
            self.eligible_teacher_ids = [self.default_teacher_id]


@dataclass
class OperatingHoursConfig:
    """Center operating hours and break windows (HC8)."""
    open_minute: int = 8 * 60             # 08:00
    close_minute: int = 21 * 60 + 30      # 21:30
    break_windows: List[Tuple[int, int]] = field(
        default_factory=lambda: [(11 * 60 + 30, 13 * 60)]  # Lunch break 11:30-13:00
    )
    grid_step_minutes: int = 15           # 15-min discrete grid
    scheduling_mode: str = "fixed_slot"   # 'fixed_slot' | 'flexible'
    fixed_slots: Dict[int, Tuple[int, int]] = field(
        default_factory=lambda: dict(DEFAULT_FIXED_SLOTS)
    )
    period_ranges: Dict[str, Tuple[int, int]] = field(
        default_factory=lambda: dict(DEFAULT_PERIOD_RANGES)
    )


@dataclass
class ScheduleConfig:
    """Unified solver hyperparameters and normalized weights (Section III-V)."""
    # GA parameters
    population_size: int = 100
    generations: int = 500
    crossover_rate: float = 0.70
    mutation_rate: float = 0.15
    elitism_count: int = 5
    tournament_size: int = 5
    convergence_window: int = 50

    # Adaptive mutation parameters
    beta1: float = 0.15                   # Stagnation boost coefficient
    beta2: float = 0.10                   # Diversity deficit boost coefficient
    p_min: float = 0.05
    p_max: float = 0.50

    # Unified normalized objective weights (Z_core)
    w_consec: float = 10.0                # P_consec
    w_compact: float = 8.0                # P_compact (gap + spread)
    w_pref: float = 5.0                   # P_pref
    w_cap: float = 3.0                    # P_cap

    # Extended objective weights (default 0.0 -> Z == Z_core)
    w_stab: float = 0.0                   # P_stab (preserve existing)
    w_load: float = 0.0                   # P_load (teacher workload balance)

    # Soft constraint parameters
    max_consecutive_sessions: int = 2     # Max consecutive sessions before P_consec penalty
    max_consecutive_gap_minutes: int = 30 # Max gap between two sessions to count as consecutive

    # Time & Hybrid parameters
    time_limit_seconds: float = 30.0
    elite_k: int = 5                      # HYBRID_SEL: number of elite individuals to refine
    elite_repair_period: int = 20         # HYBRID_SEL: run LNS every N generations
    lns_time_limit_seconds: float = 3.0   # HYBRID_SEL: time limit per CP-SAT subproblem
    lns_window_days: int = 2              # HYBRID_SEL: neighborhood window size

    # Reproducibility & solver threading (K-A7, K-A8)
    solver_seed: Optional[int] = None
    num_search_workers: int = 4
    stop_on_first_feasible: bool = False

    # Ablation & Hybrid direction flags (K-A15, K-A16)
    enable_repair: bool = True
    enable_adaptive_mutation: bool = True
    hint_direction: str = "cpsat_to_population"  # 'cpsat_to_population' | 'record_only'

    # Reference baseline assignments for P_stab
    baseline_assignments: List[Dict[str, Any]] = field(default_factory=list)


# ============================================================================
# OUTPUT DATACLASSES
# ============================================================================

@dataclass
class SessionAssignment:
    """A single scheduled session (5D decision tuple: s, q, d, h, r)."""
    class_id: UUID
    session_index: int
    teacher_id: UUID
    session_date: date
    start_minute: int
    end_minute: int
    room_id: UUID
    time_slots: List[int] = field(default_factory=list)
    lesson_topic: Optional[str] = None

    @property
    def abs_start(self) -> int:
        return tau(self.session_date, self.start_minute)

    @property
    def abs_end(self) -> int:
        return tau(self.session_date, self.end_minute)

    @property
    def start_time(self) -> time:
        return minutes_to_time(self.start_minute)

    @property
    def end_time(self) -> time:
        return minutes_to_time(self.end_minute)

    @property
    def day_name(self) -> str:
        return DAY_NAMES[self.session_date.weekday()]


@dataclass
class PenaltyBreakdown:
    """Normalized penalty components matching Z_core and Z (Section III)."""
    p_consec: float = 0.0
    p_gap: float = 0.0
    p_spread: float = 0.0
    p_compact: float = 0.0
    p_pref: float = 0.0
    p_cap: float = 0.0
    p_stab: float = 0.0
    p_load: float = 0.0
    z_core: float = 0.0
    z_total: float = 0.0

    def to_dict(self) -> Dict[str, float]:
        return {
            "p_consec": round(self.p_consec, 6),
            "p_gap": round(self.p_gap, 6),
            "p_spread": round(self.p_spread, 6),
            "p_compact": round(self.p_compact, 6),
            "p_pref": round(self.p_pref, 6),
            "p_cap": round(self.p_cap, 6),
            "p_stab": round(self.p_stab, 6),
            "p_load": round(self.p_load, 6),
            "z_core": round(self.z_core, 6),
            "z_total": round(self.z_total, 6),
        }


@dataclass
class SolverResult:
    """Unified output returned by GA, CP-SAT, HYBRID_SEQ, and HYBRID_SEL."""
    assignments: List[SessionAssignment] = field(default_factory=list)
    solver_status: str = "UNKNOWN"        # OPTIMAL | FEASIBLE | INFEASIBLE | UNKNOWN | NO_FEASIBLE
    hard_violations: int = 0
    hard_violation_details: List[Dict[str, Any]] = field(default_factory=list)
    objective_z: float = 0.0
    objective_z_core: float = 0.0
    penalty_breakdown: PenaltyBreakdown = field(default_factory=PenaltyBreakdown)
    runtime_total: float = 0.0
    runtime_ga: float = 0.0
    runtime_cpsat: float = 0.0
    time_to_first_feasible: Optional[float] = None
    optimality_gap: Optional[float] = None
    cpsat_call_count: int = 0
    generations_run: int = 0
    num_search_workers: Optional[int] = None
    ortools_version: Optional[str] = None
    ga_stop_reason: Optional[str] = None
    hint_used: Optional[bool] = None
    unused_time_s: float = 0.0
    rho_free_mean: Optional[float] = None
    rho_free_min: Optional[float] = None
    rho_free_max: Optional[float] = None
    model_build_s: Optional[float] = None
    n_bool_vars: Optional[int] = None
    n_intervals: Optional[int] = None
    a_room: float = 0.0
    u_room: float = 0.0
    f_room: float = 0.0
    population_updated_by_cpsat: bool = False
    callback_eval_s: Optional[float] = None
    z_ga_init: Optional[float] = None
    z_cpsat: Optional[float] = None
    sel_calls: List[Dict[str, Any]] = field(default_factory=list)
    trace: List[Dict[str, Any]] = field(default_factory=list)
