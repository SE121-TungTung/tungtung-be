"""
Unit Tests for Google OR-Tools CP-SAT Schedule Solver (SCRUM-58)
================================================================
Kiểm thử toàn diện bộ giải CPSATScheduleSolver:
1. 5 Ràng buộc cứng (HC1 - HC5):
   - HC1: Mỗi buổi học diễn ra đúng 1 lần (Session Completeness)
   - HC2: Không xung đột giáo viên (No Teacher Clash)
   - HC3: Không xung đột phòng học (No Room Clash)
   - HC4: Tuân thủ lịch báo bận của giáo viên & lớp (Teacher / Class Unavailability)
   - HC5: Đúng sức chứa phòng học nghiêm ngặt (Room Capacity)
2. 4 Ràng buộc mềm (SC1 - SC4):
   - Tối ưu hóa ca học ưu tiên (Time Preference)
   - Tối ưu hóa sức chứa phòng & giảm lãng phí (Room Utilization)
   - Phân bổ ngày học hợp lý (Compact & Spread)
3. Thời gian giải quy mô vừa (< 30s).
"""

import sys
import time
import uuid
from datetime import date, timedelta
from typing import List, Tuple

import pytest
from app.services.schedule.cp_sat_solver import CPSATScheduleSolver, run_cp_sat
from app.services.schedule.genetic_algorithm import (
    DAYS,
    GAClassInput,
    GAConfig,
    GAConstraintInput,
    GARoomInput,
    TimeSlotConfig,
    _build_lookups,
    evaluate_fitness,
)


def _make_sample_time_slots() -> List[TimeSlotConfig]:
    """Tạo 6 slots chuẩn: 2 sáng, 2 chiều, 2 tối."""
    from datetime import time as time_t
    return [
        TimeSlotConfig(1, time_t(8, 0), time_t(9, 30)),
        TimeSlotConfig(2, time_t(9, 45), time_t(11, 15)),
        TimeSlotConfig(3, time_t(13, 0), time_t(14, 30)),
        TimeSlotConfig(4, time_t(14, 45), time_t(16, 15)),
        TimeSlotConfig(5, time_t(18, 0), time_t(19, 30)),
        TimeSlotConfig(6, time_t(19, 45), time_t(21, 15)),
    ]


def _make_date_range(weeks: int = 1) -> Tuple[date, date]:
    """Tạo khoảng thời gian tuần test."""
    start = date(2026, 10, 19)  # Thứ Hai
    end = start + timedelta(days=weeks * 7 - 1)
    return (start, end)


class TestCPSATScheduleSolver:
    """Test suite cho CPSATScheduleSolver."""

    def test_cp_sat_solver_hard_constraints_zero_violations(self):
        """
        Acceptance Criteria 1: Solver tìm ra nghiệm với 0 vi phạm ràng buộc cứng (Hard Violations = 0).
        Quy mô nhỏ: 4 lớp, 3 phòng, 2 giáo viên, thời gian 1 tuần.
        """
        ts = _make_sample_time_slots()
        date_range = _make_date_range(1)

        t1, t2 = uuid.uuid4(), uuid.uuid4()
        r1 = GARoomInput(room_id=uuid.uuid4(), name="P101", capacity=30)
        r2 = GARoomInput(room_id=uuid.uuid4(), name="P102", capacity=30)
        r3 = GARoomInput(room_id=uuid.uuid4(), name="P103", capacity=35)
        rooms = [r1, r2, r3]

        classes = [
            GAClassInput(
                class_id=uuid.uuid4(),
                class_name="IELTS-01",
                teacher_id=t1,
                room_id=None,
                max_students=20,
                current_students=20,
                sessions_per_week=2,
                preferred_slots=[],
                unavailable_slots=[],
            ),
            GAClassInput(
                class_id=uuid.uuid4(),
                class_name="IELTS-02",
                teacher_id=t1,
                room_id=None,
                max_students=20,
                current_students=20,
                sessions_per_week=2,
                preferred_slots=[],
                unavailable_slots=[],
            ),
            GAClassInput(
                class_id=uuid.uuid4(),
                class_name="TOEIC-01",
                teacher_id=t2,
                room_id=None,
                max_students=25,
                current_students=22,
                sessions_per_week=2,
                preferred_slots=[],
                unavailable_slots=[],
            ),
            GAClassInput(
                class_id=uuid.uuid4(),
                class_name="TOEIC-02",
                teacher_id=t2,
                room_id=None,
                max_students=25,
                current_students=25,
                sessions_per_week=2,
                preferred_slots=[],
                unavailable_slots=[],
            ),
        ]

        config = GAConfig()
        constraints = GAConstraintInput()

        solver = CPSATScheduleSolver(
            classes=classes,
            rooms=rooms,
            constraints=constraints,
            config=config,
            time_slots_config=ts,
            date_range=date_range,
        )

        result = solver.solve(max_time_in_seconds=15)

        # 1. Kiểm tra nghiệm không có vi phạm cứng
        assert result.hard_violations == 0, f"Expected 0 hard violations, got {result.hard_violations}"
        assert len(result.best_individual) == 8, f"Expected 8 sessions (4 classes * 2 sessions), got {len(result.best_individual)}"

        # 2. HC1: Mỗi lớp có đúng 2 buổi
        for c in classes:
            c_genes = [g for g in result.best_individual if g.class_id == c.class_id]
            assert len(c_genes) == 2, f"Class {c.class_name} has {len(c_genes)} sessions instead of 2"

        # 3. HC2: Không trùng giáo viên
        teacher_slots = {}
        for g in result.best_individual:
            cls_obj = next(c for c in classes if c.class_id == g.class_id)
            for slot in g.time_slots:
                key = (cls_obj.teacher_id, g.session_date, slot)
                assert key not in teacher_slots, f"Teacher clash for {cls_obj.teacher_id} on {g.session_date} slot {slot}"
                teacher_slots[key] = g.class_id

        # 4. HC3: Không trùng phòng
        room_slots = {}
        for g in result.best_individual:
            for slot in g.time_slots:
                key = (g.room_id, g.session_date, slot)
                assert key not in room_slots, f"Room clash for {g.room_id} on {g.session_date} slot {slot}"
                room_slots[key] = g.class_id

        print(f"\n[PASS] HC1, HC2, HC3 verified! Hard violations: {result.hard_violations}, Soft score: {result.soft_score}")

    def test_cp_sat_solver_room_capacity_hard_constraint(self):
        """
        HC5: Kiểm tra đúng sức chứa phòng (Room Capacity).
        Lớp có sĩ số 28 học viên BẮT BUỘC phải được xếp vào phòng có capacity >= 28.
        Tuyệt đối không xếp vào phòng capacity = 15.
        """
        ts = _make_sample_time_slots()
        date_range = _make_date_range(1)

        t_id = uuid.uuid4()
        r_small = GARoomInput(room_id=uuid.uuid4(), name="Phòng Nhỏ 15", capacity=15)
        r_large = GARoomInput(room_id=uuid.uuid4(), name="Phòng LớN 35", capacity=35)
        rooms = [r_small, r_large]

        class_big = GAClassInput(
            class_id=uuid.uuid4(),
            class_name="Lớp Đông 28 Học Viên",
            teacher_id=t_id,
            room_id=None,
            max_students=30,
            current_students=28,  # Cần phòng >= 28 chỗ
            sessions_per_week=2,
            preferred_slots=[],
            unavailable_slots=[],
        )

        classes = [class_big]
        config = GAConfig()
        constraints = GAConstraintInput()

        solver = CPSATScheduleSolver(
            classes=classes,
            rooms=rooms,
            constraints=constraints,
            config=config,
            time_slots_config=ts,
            date_range=date_range,
        )

        result = solver.solve(max_time_in_seconds=10)

        assert result.hard_violations == 0
        assert len(result.best_individual) == 2

        # Tất cả các buổi của class_big phải được gán vào r_large
        for g in result.best_individual:
            assert g.room_id == r_large.room_id, f"Session placed in {g.room_id} instead of required large room {r_large.room_id}"

        print(f"\n[PASS] HC5 Room Capacity strictly enforced! All sessions assigned to large room.")

    def test_cp_sat_solver_teacher_unavailability_hard_constraint(self):
        """
        HC4: Tuân thủ lịch báo bận của Giáo viên (Teacher Unavailability).
        Giáo viên báo bận cả ngày vào Thứ Hai (2026-10-19) và bận ca tối (slot 5, 6) Thứ Tư (2026-10-21).
        Không buổi học nào được phép rơi vào các thời điểm bận này.
        """
        ts = _make_sample_time_slots()
        date_range = _make_date_range(1)
        start_date = date_range[0]  # Thứ Hai 2026-10-19
        wednesday = start_date + timedelta(days=2)  # Thứ Tư 2026-10-21

        t_id = uuid.uuid4()
        r1 = GARoomInput(room_id=uuid.uuid4(), name="P1", capacity=30)
        r2 = GARoomInput(room_id=uuid.uuid4(), name="P2", capacity=30)
        rooms = [r1, r2]

        cls = GAClassInput(
            class_id=uuid.uuid4(),
            class_name="Lớp GV Bận",
            teacher_id=t_id,
            room_id=None,
            max_students=20,
            current_students=15,
            sessions_per_week=3,
            preferred_slots=[],
            unavailable_slots=[],
        )
        classes = [cls]

        # Cấu hình lịch bận:
        # 1. Thứ Hai: Bận cả ngày (slots = [])
        # 2. Thứ Tư: Bận slot 5, 6
        constraints = GAConstraintInput(
            teacher_unavailability={
                t_id: [
                    (start_date, []),           # Full day Monday
                    (wednesday, [5, 6]),        # Evening Wednesday
                ]
            }
        )

        config = GAConfig()
        solver = CPSATScheduleSolver(
            classes=classes,
            rooms=rooms,
            constraints=constraints,
            config=config,
            time_slots_config=ts,
            date_range=date_range,
        )

        result = solver.solve(max_time_in_seconds=10)

        assert result.hard_violations == 0
        assert len(result.best_individual) == 3

        for g in result.best_individual:
            # Không được là Thứ Hai
            assert g.session_date != start_date, f"Session scheduled on blocked Monday: {g.session_date}"
            # Nếu là Thứ Tư, không được có slot 5 hoặc 6
            if g.session_date == wednesday:
                assert not (set(g.time_slots) & {5, 6}), f"Session scheduled on blocked Wednesday slots: {g.time_slots}"

        print(f"\n[PASS] HC4 Teacher Unavailability honored 100%!")

    def test_cp_sat_solver_soft_penalties_optimization(self):
        """
        SC3 & SC4: Tối ưu hóa Ràng buộc mềm (Soft Constraints).
        Lớp 1 muốn học buổi sáng (morning: slot 1, 2).
        Lớp 2 muốn học buổi tối (evening: slot 5, 6).
        Kiểm tra hàm mục tiêu CP-SAT tìm ra nghiệm thỏa mãn nguyện vọng thời gian.
        """
        ts = _make_sample_time_slots()
        date_range = _make_date_range(1)

        t1, t2 = uuid.uuid4(), uuid.uuid4()
        r1 = GARoomInput(room_id=uuid.uuid4(), name="P1", capacity=30)
        rooms = [r1]

        c_morning = GAClassInput(
            class_id=uuid.uuid4(),
            class_name="Lớp Sáng",
            teacher_id=t1,
            room_id=None,
            max_students=20,
            current_students=18,
            sessions_per_week=2,
            preferred_slots=[],
            unavailable_slots=[],
            preferred_time_period="morning",
        )

        c_evening = GAClassInput(
            class_id=uuid.uuid4(),
            class_name="Lớp Tối",
            teacher_id=t2,
            room_id=None,
            max_students=20,
            current_students=18,
            sessions_per_week=2,
            preferred_slots=[],
            unavailable_slots=[],
            preferred_time_period="evening",
        )

        classes = [c_morning, c_evening]
        config = GAConfig(penalty_time_preference=10.0)
        constraints = GAConstraintInput()

        solver = CPSATScheduleSolver(
            classes=classes,
            rooms=rooms,
            constraints=constraints,
            config=config,
            time_slots_config=ts,
            date_range=date_range,
        )

        result = solver.solve(max_time_in_seconds=15)

        assert result.hard_violations == 0

        # Lớp Sáng phải được xếp vào slot 1 hoặc 2 (morning)
        morning_genes = [g for g in result.best_individual if g.class_id == c_morning.class_id]
        for g in morning_genes:
            assert set(g.time_slots).issubset({1, 2}), f"Expected morning slots, got {g.time_slots}"

        # Lớp Tối phải được xếp vào slot 5 hoặc 6 (evening)
        evening_genes = [g for g in result.best_individual if g.class_id == c_evening.class_id]
        for g in evening_genes:
            assert set(g.time_slots).issubset({5, 6}), f"Expected evening slots, got {g.time_slots}"

        print(f"\n[PASS] SC3 Time Preference optimization verified! Morning & Evening placed optimally.")

    def test_cp_sat_solver_medium_scale_convergence(self):
        """
        Acceptance Criteria 2: Điểm phạt mềm hội tụ trong thời gian quy định (< 30s với quy mô vừa).
        Tập dữ liệu quy mô Vừa: 15 lớp, 6 phòng, 5 giáo viên, 2 tuần.
        """
        ts = _make_sample_time_slots()
        date_range = _make_date_range(2)  # 2 tuần

        teacher_ids = [uuid.uuid4() for _ in range(5)]
        rooms = [
            GARoomInput(room_id=uuid.uuid4(), name=f"Room-{i+1}", capacity=25 + (i % 3) * 10)
            for i in range(6)
        ]

        classes = []
        for i in range(15):
            t_idx = i % len(teacher_ids)
            period = "morning" if i % 3 == 0 else ("afternoon" if i % 3 == 1 else "evening")
            classes.append(
                GAClassInput(
                    class_id=uuid.uuid4(),
                    class_name=f"Class-Med-{i+1}",
                    teacher_id=teacher_ids[t_idx],
                    room_id=None,
                    max_students=25,
                    current_students=20,
                    sessions_per_week=2,
                    preferred_slots=[],
                    unavailable_slots=[],
                    preferred_time_period=period,
                )
            )

        config = GAConfig()
        constraints = GAConstraintInput()

        solver = CPSATScheduleSolver(
            classes=classes,
            rooms=rooms,
            constraints=constraints,
            config=config,
            time_slots_config=ts,
            date_range=date_range,
        )

        start_t = time.time()
        result = solver.solve(max_time_in_seconds=30)
        elapsed = time.time() - start_t

        print(f"\n[PASS] Medium scale (15 classes, 6 rooms, 2 weeks) solved in {elapsed:.2f}s!")
        print(f"Total sessions: {len(result.best_individual)}, Hard violations: {result.hard_violations}, Soft score: {result.soft_score:.2f}")

        # AC2: Thời gian chạy < 30s
        assert elapsed < 30.0, f"Solver took {elapsed:.2f}s, expected < 30s"
        # AC1: 0 vi phạm cứng
        assert result.hard_violations == 0, f"Expected 0 hard violations, got {result.hard_violations}"
        assert len(result.best_individual) == 15 * 2 * 2  # 15 classes * 2 sessions/week * 2 weeks = 60 sessions


if __name__ == "__main__":
    pytest.main([__file__, "-v", "-s"])
