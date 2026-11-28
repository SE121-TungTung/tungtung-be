"""
Google OR-Tools CP-SAT Timetable Solver (CSOP Modeling)
======================================================
Mô hình hóa bài toán Xếp lịch Giảng dạy & Thời khóa biểu thành bài toán 
Tối ưu hóa Thỏa mãn Ràng buộc (Constraint Satisfaction & Optimization Problem - CSOP).

I. BIẾN QUYẾT ĐỊNH (Decision Variables)
----------------------------------------
Gọi:
    - S: Tập tất cả các buổi học cần xếp lịch (mỗi buổi s = (c, s_idx) thuộc lớp c, buổi thứ s_idx).
    - D: Tập các ngày khả dụng trong khoảng thời gian xếp lịch.
    - T: Tập các ca học / nhóm slot trong ngày (Slot groups g_idx ∈ CONSECUTIVE_SLOT_GROUPS).
    - R: Tập các phòng học sẵn có r ∈ R.

Biến quyết định nhị phân:
    X[s, d, t, r] ∈ {0, 1}
    X[s, d, t, r] = 1  <=>  Buổi học s được xếp vào ngày d, ca học t, tại phòng r.

II. 5 RÀNG BUỘC CỨNG (Hard Constraints - 100% Khả thi, Vi phạm = 0)
-------------------------------------------------------------------
1. HC1 (Session Completeness): Mỗi buổi học s ∈ S được xếp chính xác 1 lần.
       ∀ s ∈ S:  ∑_{d ∈ D} ∑_{t ∈ T} ∑_{r ∈ R} X[s, d, t, r] = 1

2. HC2 (Teacher Clash Avoidance): Không xung đột Giáo viên.
       Một giáo viên không thể dạy 2 lớp khác nhau tại cùng 1 ngày và cùng 1 ca học (hoặc trùng slot con):
       ∀ g ∈ G, ∀ d ∈ D, ∀ slot:  ∑_{s ∈ S | Teacher(s)=g} ∑_{t | slot ∈ t} ∑_{r ∈ R} X[s, d, t, r] ≤ 1

3. HC3 (Room Clash Avoidance): Không xung đột Phòng học.
       Một phòng học không thể chứa 2 lớp khác nhau tại cùng 1 ngày và cùng 1 ca học:
       ∀ r ∈ R, ∀ d ∈ D, ∀ slot:  ∑_{s ∈ S} ∑_{t | slot ∈ t} X[s, d, t, r] ≤ 1

4. HC4 (Teacher & Class Unavailability): Tuân thủ lịch báo bận.
       Nếu giáo viên g báo bận vào (d, slot) hoặc lớp c có slot không khả dụng:
       ∀ s ∈ S | Teacher(s)=g bận tại (d, t)  ==>  ∑_{r ∈ R} X[s, d, t, r] = 0

5. HC5 (Room Capacity Strict Enforcement): Đúng sức chứa phòng học.
       Phòng học r bắt buộc phải có sức chứa Capacity(r) ≥ ClassSize(c(s)):
       ∀ s ∈ S, ∀ r ∈ R | Capacity(r) < ClassSize(c(s))  ==>  ∑_{d ∈ D} ∑_{t ∈ T} X[s, d, t, r] = 0

III. 4 RÀNG BUỘC MỀM & HÀM MỤC TIÊU (Soft Constraints & Objective Function)
---------------------------------------------------------------------------
Hàm mục tiêu tối thiểu hóa tổng điểm phạt:
    min Z = w1 * Pen_Consecutive + w2 * Pen_CompactSpread + w3 * Pen_Preference + w4 * Pen_RoomWaste

1. SC1 (Compact & Daily Spread):
       - Tối đa 1 buổi/ngày cho mỗi lớp: Phạt nếu 1 lớp bị xếp ≥ 2 buổi trong cùng 1 ngày.
       - Phân bổ đều các ngày trong tuần (tránh dồn lịch cuối tuần / Chủ Nhật nếu không yêu cầu).
2. SC2 (Teacher Consecutive Limit):
       - Phạt nếu giáo viên phải dạy liên tiếp quá nhiều ca trong ngày (> max_consecutive_slots).
3. SC3 (Time Preference):
       - Phạt nếu buổi học xếp lệch khỏi khung giờ ưu tiên của lớp/giáo viên (preferred_time_period / preferred_slots).
4. SC4 (Room Capacity Utilization & Waste):
       - Phạt lãng phí sức chứa (xếp lớp ít học viên vào phòng quá lớn, tỷ lệ lấp đầy < 60%).
       - Cảnh báo phòng có Capacity < max_students (ảnh hưởng tuyển sinh bổ sung).
"""

from __future__ import annotations

import logging
import time as time_lib
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Set, Tuple
from uuid import UUID

from ortools.sat.python import cp_model

from app.services.schedule.genetic_algorithm import (
    CONSECUTIVE_SLOT_GROUPS,
    DAYS,
    DAY_TO_INDEX,
    GAClassInput,
    GAConfig,
    GAConstraintInput,
    GAResult,
    GARoomInput,
    Gene,
    Individual,
    TimeSlotConfig,
    _Lookups,
    _build_lookups,
    _get_time_period,
    evaluate_fitness,
)

logger = logging.getLogger(__name__)


class CPSATScheduleSolver:
    """
    Google OR-Tools CP-SAT Timetable Solver.
    Implements exact mathematical constraint programming with complete HC1-HC5 and SC1-SC4.
    """

    def __init__(
        self,
        classes: List[GAClassInput],
        rooms: List[GARoomInput],
        constraints: GAConstraintInput,
        config: GAConfig,
        time_slots_config: List[TimeSlotConfig],
        date_range: Tuple[date, date],
    ):
        self.classes = classes
        self.rooms = rooms
        self.constraints = constraints
        self.config = config
        self.time_slots_config = time_slots_config
        self.date_range = date_range

        self.lookups: _Lookups = _build_lookups(
            classes, rooms, constraints, time_slots_config, date_range
        )
        self.model = cp_model.CpModel()

        # Decision variables: X[(class_id, session_index, date, group_index, room_id)] -> BoolVar
        self.X: Dict[Tuple[UUID, int, date, int, UUID], cp_model.IntVar] = {}
        self.penalty_vars: List[Any] = []

        # Group dates by ISO calendar week for weekly session quotas
        self.weeks: Dict[Tuple[int, int], List[date]] = {}
        for d in self.lookups.schedule_dates:
            wk = (d.isocalendar()[0], d.isocalendar()[1])
            self.weeks.setdefault(wk, []).append(d)
        self.sorted_weeks = sorted(self.weeks.items())

        self._is_built = False

    def build_model(self) -> None:
        """Construct variables, hard constraints (HC1-HC5), and soft objective penalties (SC1-SC4)."""
        if self._is_built:
            return

        # =====================================================================
        # 1. TẠO BIẾN QUYẾT ĐỊNH X[s, d, t, r] VÀ RÀNG BUỘC SỨC CHỨA (HC5)
        # =====================================================================
        for c in self.classes:
            cid = c.class_id
            required_capacity = c.current_students if c.current_students > 0 else c.max_students

            # HC5: Room Capacity Strict Enforcement
            # Chỉ cho phép các phòng có capacity >= required_capacity
            eligible_rooms = [
                r.room_id for r in self.rooms if r.capacity >= required_capacity
            ]
            if not eligible_rooms and self.rooms:
                # Nếu không phòng nào đủ chỗ cho current_students, bài toán vi phạm HC5 ngay từ đầu
                logger.warning(
                    f"Class {c.class_name} requires capacity {required_capacity}, but no eligible room exists!"
                )
                eligible_rooms = []

            s_idx = 0
            for wk_num, week_dates in self.sorted_weeks:
                sessions_needed = c.sessions_per_week
                for _ in range(sessions_needed):
                    for d in week_dates:
                        day_name = DAYS[d.weekday()]

                        # HC4: Teacher full day unavailable check
                        if (c.teacher_id, d) in self.lookups.unavail_full_day:
                            continue

                        for g_idx, g_slots in enumerate(CONSECUTIVE_SLOT_GROUPS):
                            # HC4: Teacher slot unavailability check
                            if any((c.teacher_id, d, s) in self.lookups.unavail_set for s in g_slots):
                                continue

                            # HC4: Class unavailable slots check
                            unavail_day = False
                            for rule in c.unavailable_slots:
                                if isinstance(rule, dict) and rule.get("day") == day_name:
                                    if set(g_slots) & set(rule.get("slots", [])):
                                        unavail_day = True
                                        break
                            if unavail_day:
                                continue

                            # Khởi tạo biến quyết định X[c, s_idx, d, g_idx, rid]
                            for rid in eligible_rooms:
                                var_name = f"X_{cid}_{s_idx}_{d}_{g_idx}_{rid}"
                                var = self.model.NewBoolVar(var_name)
                                self.X[(cid, s_idx, d, g_idx, rid)] = var

                    s_idx += 1

        # =====================================================================
        # 2. HC1: MỖI BUỔI HỌC DIỄN RA ĐÚNG 1 LẦN (Session Completeness)
        # =====================================================================
        for c in self.classes:
            cid = c.class_id
            total_sessions = c.sessions_per_week * len(self.sorted_weeks)
            for s_idx in range(total_sessions):
                vars_for_session = [
                    var for (k_cid, k_sidx, _, _, _), var in self.X.items()
                    if k_cid == cid and k_sidx == s_idx
                ]
                if vars_for_session:
                    self.model.AddExactlyOne(vars_for_session)
                else:
                    # Không thể sinh biến hợp lệ cho buổi này do ràng buộc quá ngặt
                    logger.error(f"No feasible assignment for class {c.class_name} session {s_idx}")
                    # Thêm biến giả để solver báo INFEASIBLE rõ ràng
                    dummy_infeasible = self.model.NewBoolVar(f"infeasible_{cid}_{s_idx}")
                    self.model.Add(dummy_infeasible == 1)
                    self.model.Add(dummy_infeasible == 0)

        # =====================================================================
        # 3. HC2: KHÔNG XUNG ĐỘT GIÁO VIÊN & HC3: KHÔNG XUNG ĐỘT PHÒNG HỌC
        # =====================================================================
        teacher_slot_vars: Dict[Tuple[UUID, date, int], List[cp_model.IntVar]] = {}
        room_slot_vars: Dict[Tuple[UUID, date, int], List[cp_model.IntVar]] = {}

        for (cid, s_idx, d, g_idx, rid), var in self.X.items():
            c = self.lookups.class_map[cid]
            tid = c.teacher_id
            slots = CONSECUTIVE_SLOT_GROUPS[g_idx]

            for slot in slots:
                teacher_slot_vars.setdefault((tid, d, slot), []).append(var)
                if rid:
                    room_slot_vars.setdefault((rid, d, slot), []).append(var)

        # HC2: Mỗi giáo viên dạy tối đa 1 buổi tại mỗi (d, slot)
        for t_key, vars_list in teacher_slot_vars.items():
            if len(vars_list) > 1:
                self.model.AddAtMostOne(vars_list)

        # HC3: Mỗi phòng học chứa tối đa 1 lớp tại mỗi (d, slot)
        for r_key, vars_list in room_slot_vars.items():
            if len(vars_list) > 1:
                self.model.AddAtMostOne(vars_list)

        # =====================================================================
        # 4. RÀNG BUỘC MỀM (Soft Constraints SC1 - SC4)
        # =====================================================================

        # --- SC1: Dồn lịch / Giới hạn số buổi của 1 lớp trong 1 ngày (Compact Schedule) ---
        # Một lớp học KHÔNG nên học >= 2 buổi trong cùng 1 ngày
        compact_weight = 30  # Fixed 3-point penalty per extra same-day session.
        for c in self.classes:
            cid = c.class_id
            for d in self.lookups.schedule_dates:
                class_day_vars = [
                    var for (k_cid, _, k_d, _, _), var in self.X.items()
                    if k_cid == cid and k_d == d
                ]
                if len(class_day_vars) > 1:
                    over_day_var = self.model.NewBoolVar(f"over_day_{cid}_{d}")
                    # Nếu sum(class_day_vars) > 1 thì over_day_var = 1
                    self.model.Add(sum(class_day_vars) <= 1 + len(class_day_vars) * over_day_var)
                    self.penalty_vars.append(over_day_var * compact_weight)

                # Phạt nhẹ nếu xếp vào Chủ Nhật (nếu lớp không yêu cầu học cuối tuần)
                if d.weekday() == 6 and class_day_vars:
                    for var in class_day_vars:
                        self.penalty_vars.append(var * 5)

        # --- SC2: Phạt chuỗi ca liên tiếp dài hơn 3 slot của giáo viên ---
        consecutive_weight = int(self.config.penalty_consecutive_limit * 10)
        if consecutive_weight > 0:
            for tid in set(c.teacher_id for c in self.classes):
                for d in self.lookups.schedule_dates:
                    slot_vars: Dict[int, List[cp_model.IntVar]] = {}
                    for (cid, _, var_date, g_idx, _), var in self.X.items():
                        if var_date != d or self.lookups.class_map[cid].teacher_id != tid:
                            continue
                        for slot in CONSECUTIVE_SLOT_GROUPS[g_idx]:
                            slot_vars.setdefault(slot, []).append(var)

                    # A selected lesson occupies each slot in its group. Add a
                    # penalty when any four-slot window is fully occupied.
                    for window_start in range(1, 4):
                        window = range(window_start, window_start + 4)
                        occupied = [var for slot in window for var in slot_vars.get(slot, [])]
                        if len(occupied) > 3:
                            over_limit = self.model.NewBoolVar(
                                f"consecutive_over_{tid}_{d}_{window_start}"
                            )
                            self.model.Add(
                                sum(occupied) <= 3 + len(occupied) * over_limit
                            )
                            self.penalty_vars.append(over_limit * consecutive_weight)

        # --- SC3: Ưu tiên ca học của Giáo viên & Lớp học (Time Preference) ---
        time_pref_weight = int(self.config.penalty_time_preference * 10)
        if time_pref_weight > 0:
            for (cid, s_idx, d, g_idx, rid), var in self.X.items():
                c = self.lookups.class_map[cid]
                slots = CONSECUTIVE_SLOT_GROUPS[g_idx]

                # Ưu tiên khung thời gian (morning, afternoon, evening)
                if c.preferred_time_period:
                    period = _get_time_period(slots)
                    if period != c.preferred_time_period:
                        self.penalty_vars.append(var * time_pref_weight)

                # Ưu tiên khung slots chi tiết (nếu có trong preferred_slots)
                if c.preferred_slots:
                    day_name = DAYS[d.weekday()]
                    matches_pref = False
                    for rule in c.preferred_slots:
                        if isinstance(rule, dict) and rule.get("day") == day_name:
                            pref_slots = rule.get("slots", [])
                            if set(slots).issubset(set(pref_slots)) or set(slots) == set(pref_slots):
                                matches_pref = True
                                break
                    if not matches_pref:
                        self.penalty_vars.append(var * (time_pref_weight // 2 or 1))

        # --- SC4: Tối ưu hóa Sức chứa Phòng học & Tránh lãng phí (Room Utilization) ---
        room_util_weight = int(self.config.penalty_room_utilization * 10)
        room_cap_warning_weight = int(self.config.penalty_room_capacity_warning * 10)
        for (cid, s_idx, d, g_idx, rid), var in self.X.items():
            c = self.lookups.class_map[cid]
            r = self.lookups.room_map[rid]
            if r.capacity > 0:
                ratio = c.current_students / r.capacity
                # Lãng phí phòng khi sĩ số quá nhỏ so với sức chứa (< 60%)
                if ratio < 0.6 and room_util_weight > 0:
                    self.penalty_vars.append(var * room_util_weight)

            # Cảnh báo phòng nhỏ hơn max_students (ảnh hưởng mở rộng lớp)
            if r.capacity < c.max_students and room_cap_warning_weight > 0:
                self.penalty_vars.append(var * room_cap_warning_weight)

        # Tránh ngày thi (Exam Avoidance)
        exam_penalty_weight = int(self.config.penalty_exam_avoidance * 10)
        if exam_penalty_weight > 0:
            for (cid, s_idx, d, g_idx, rid), var in self.X.items():
                if (cid, d) in self.lookups.exam_set:
                    self.penalty_vars.append(var * exam_penalty_weight)

        # Giữ nguyên lịch hiện có (Preserve Existing)
        preserve_weight = int(self.config.penalty_preserve_existing * 10)
        if preserve_weight > 0:
            for (cid, s_idx, d, g_idx, rid), var in self.X.items():
                existing_slots = self.lookups.existing_map.get((cid, d))
                if existing_slots:
                    slots = CONSECUTIVE_SLOT_GROUPS[g_idx]
                    if sorted(slots) != sorted(existing_slots):
                        self.penalty_vars.append(var * preserve_weight)

        # =====================================================================
        # 5. THIẾT LẬP HÀM MỤC TIÊU TỐI THIỂU HÓA (Objective Minimization)
        # =====================================================================
        if self.penalty_vars:
            self.model.Minimize(sum(self.penalty_vars))

        self._is_built = True

    def add_hint(self, individual: Individual) -> None:
        """
        Inject warm-start hints from a chromosome (e.g., best individual from GA).
        Used by the Hybrid GA-CP-SAT pipeline.
        """
        if not self._is_built:
            self.build_model()

        for (cid, s_idx, d, g_idx, rid), var in self.X.items():
            match = False
            for gene in individual:
                if (
                    gene.class_id == cid
                    and gene.session_index == s_idx
                    and gene.session_date == d
                    and gene.room_id == rid
                    and set(gene.time_slots) == set(CONSECUTIVE_SLOT_GROUPS[g_idx])
                ):
                    match = True
                    break
            self.model.AddHint(var, 1 if match else 0)

    def extract_individual(self, solver: cp_model.CpSolver) -> Individual:
        """Extract optimized timetable solution from solved CP-SAT model into Individual format."""
        genes: List[Gene] = []
        for (cid, s_idx, d, g_idx, rid), var in self.X.items():
            if solver.Value(var) == 1:
                slots = CONSECUTIVE_SLOT_GROUPS[g_idx]
                day_name = DAYS[d.weekday()]
                genes.append(
                    Gene(
                        class_id=cid,
                        session_date=d,
                        day=day_name,
                        time_slots=list(slots),
                        room_id=rid,
                        session_index=s_idx,
                    )
                )
        return genes

    def solve(self, max_time_in_seconds: int = 30) -> GAResult:
        """
        Execute CP-SAT solver to find optimal or feasible schedule.

        Returns:
            GAResult with best_individual, fitness, hard_violations (=0), soft_score.

        Raises:
            RuntimeError if no feasible solution exists.
        """
        self.build_model()

        solver = cp_model.CpSolver()
        solver.parameters.max_time_in_seconds = max_time_in_seconds
        solver.parameters.num_search_workers = 4  # Tận dụng đa nhân CPU

        start_time = time_lib.time()
        status = solver.Solve(self.model)
        elapsed = time_lib.time() - start_time

        logger.info(
            f"CP-SAT solver finished in {elapsed:.3f}s with status: {solver.StatusName(status)}"
        )

        if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            individual = self.extract_individual(solver)
            _, hard_violations, _ = evaluate_fitness(individual, self.lookups, self.config)
            # The CP-SAT model scales all configured point weights by 10 to
            # keep integer coefficients. Return the normalized model objective
            # so the review modal reports the score the solver actually minimized.
            soft_score = solver.ObjectiveValue() / 10.0
            return GAResult(
                best_individual=individual,
                fitness=-soft_score,
                hard_violations=hard_violations,
                soft_score=soft_score,
                generations_run=0,
            )
        elif status == cp_model.INFEASIBLE:
            raise RuntimeError(
                "CP-SAT: Bài toán không có nghiệm khả thi (INFEASIBLE). "
                "Vui lòng kiểm tra xung đột tài nguyên: sức chứa phòng hoặc lịch bận giáo viên."
            )
        else:
            raise RuntimeError(
                f"CP-SAT không tìm thấy nghiệm khả thi trong thời gian giới hạn ({max_time_in_seconds}s). "
                f"Trạng thái: {solver.StatusName(status)}"
            )


def run_cp_sat(
    classes: List[GAClassInput],
    rooms: List[GARoomInput],
    constraints: GAConstraintInput,
    config: GAConfig,
    time_slots_config: List[TimeSlotConfig],
    date_range: Tuple[date, date],
    max_time_in_seconds: int = 30,
) -> GAResult:
    """Convenience function to instantiate and run CPSATScheduleSolver."""
    solver = CPSATScheduleSolver(
        classes=classes,
        rooms=rooms,
        constraints=constraints,
        config=config,
        time_slots_config=time_slots_config,
        date_range=date_range,
    )
    return solver.solve(max_time_in_seconds=max_time_in_seconds)
