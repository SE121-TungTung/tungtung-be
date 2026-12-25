"""
T2: Kiem thu chi so phong A_room, U_room, F_room (khong thuoc Z).
"""
from __future__ import annotations

import uuid
from datetime import date

import pytest

from app.services.schedule.evaluator import evaluate_room_metrics
from app.services.schedule.models import (
    ClassInput,
    OperatingHoursConfig,
    RoomInput,
    SessionAssignment,
)


def test_t2_room_metrics_hand_example():
    """
    T2: Vi du tay:
    L_min = 60.
    Mo cua 08:00 (480) - 11:30 (690) => 210 phut/ngay/phong.
    2 phong x 1 ngay => A_room = 420.
    Phong R1 co 2 buoi:
      - fixed_slot: 08:00-09:00 (60m trong ca 90m den 09:30) va 09:45-10:45 (60m)
        Khoang trong: [540, 585) = 45m (< 60 -> chet!), [645, 690) = 45m (< 60 -> chet!) => dead = 90m.
      - flexible: 08:00-09:00 (60m) va 09:00-10:00 (60m) xep sat nhau => khoang trong [600, 690) = 90m (>= 60, khong chet) => dead = 0m.
    Phong R2 khong co buoi nao trong ngay => khong tinh khoang trong chet.
    """
    d = date(2026, 5, 4)
    r1 = RoomInput(room_id=uuid.UUID(int=1), name="R1", capacity=20)
    r2 = RoomInput(room_id=uuid.UUID(int=2), name="R2", capacity=20)
    rooms = {r1.room_id: r1, r2.room_id: r2}
    c1 = ClassInput(
        class_id=uuid.UUID(int=10),
        class_name="Kids-1",
        eligible_teacher_ids=[uuid.UUID(int=99)],
        session_duration_minutes=60,
    )
    classes = {c1.class_id: c1}
    op_hours = OperatingHoursConfig(open_minute=480, close_minute=690, break_windows=[])

    # Truong hop 1: co khoang trong chet (30m-45m < L_min=60)
    assigns_gap = [
        SessionAssignment(c1.class_id, 0, uuid.UUID(int=99), d, 480, 540, r1.room_id),
        SessionAssignment(c1.class_id, 1, uuid.UUID(int=99), d, 585, 645, r1.room_id),
    ]
    m_gap = evaluate_room_metrics(assigns_gap, rooms, classes, op_hours, (d, d))
    assert m_gap["A_room"] == pytest.approx(420.0)
    assert m_gap["U_room"] == pytest.approx(120.0 / 420.0)
    assert m_gap["F_room"] == pytest.approx(90.0 / 420.0)

    # Truong hop 2: xep sat luoi 15 phut -> F_room = 0
    assigns_packed = [
        SessionAssignment(c1.class_id, 0, uuid.UUID(int=99), d, 480, 540, r1.room_id),
        SessionAssignment(c1.class_id, 1, uuid.UUID(int=99), d, 540, 600, r1.room_id),
    ]
    m_packed = evaluate_room_metrics(assigns_packed, rooms, classes, op_hours, (d, d))
    assert m_packed["A_room"] == pytest.approx(420.0)
    assert m_packed["U_room"] == pytest.approx(120.0 / 420.0)
    assert m_packed["F_room"] == pytest.approx(0.0)
