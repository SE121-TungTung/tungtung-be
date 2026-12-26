"""
Idempotent, strictly additive seed script for CSOP schedule optimization dataset.

Guarantees:
- NEVER deletes, truncates, or overwrites any existing rows in the database.
- Looks up existing courses, rooms, and existing teachers read-only.
- Uses deterministic unique lookups (email, class name, unavailability tuple,
  enrollment (class_id, student_id)) so running multiple times creates 0 duplicates.
- Keeps classes.current_students strictly synced with actual active ClassEnrollment
  rows for the 12 newly seeded classes only (pre-existing classes are never touched).

Usage:
    python scripts/seeds/seed_csop_schedule_dataset.py
"""
from __future__ import annotations

import sys
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from sqlalchemy import func

BE_ROOT = Path(__file__).resolve().parents[2]
if str(BE_ROOT) not in sys.path:
    sys.path.insert(0, str(BE_ROOT))

from app.core.database import SessionLocal
from app.core.security import get_password_hash
from app.models.academic import (
    Class,
    ClassEnrollment,
    ClassStatus,
    Course,
    EnrollmentStatus,
    PaymentStatus,
    Room,
)
from app.models.ga_schedule import TeacherUnavailability
from app.models.user import User, UserRole, UserStatus

DEFAULT_PASSWORD = "Password@123"

REQUIRED_COURSES = [
    "IELTS Foundation",
    "IELTS Intensive",
    "General English A2",
    "Business Communication",
]

REQUIRED_ROOMS = [
    "Room 101",
    "Room 102",
    "Room 103",
    "Lab 201",
]

EXISTING_TEACHER_EMAILS = {
    "teacher.an": "teacher.an@tungtung.edu.vn",
    "teacher.binh": "teacher.binh@tungtung.edu.vn",
    "teacher.chi": "teacher.chi@tungtung.edu.vn",
    "teacher.dung": "teacher.dung@tungtung.edu.vn",
}

NEW_TEACHERS = [
    {
        "key": "david.thompson",
        "email": "david.thompson@tungtung.edu.vn",
        "first_name": "David",
        "last_name": "Thompson",
        "phone": "0909100001",
        "teacher_type": "native",
        "contract_type": "full_time",
        "scheduling_profile": {
            "max_daily_minutes": 360,
            "max_weekly_minutes": 1440,
            "min_weekly_minutes": 360,
            "qualified_course_types": ["ielts", "business"],
            "qualified_levels": ["intermediate", "upper_intermediate", "advanced"],
            "preferred_time_period": "morning",
        },
    },
    {
        "key": "sarah.jenkins",
        "email": "sarah.jenkins@tungtung.edu.vn",
        "first_name": "Sarah",
        "last_name": "Jenkins",
        "phone": "0909100002",
        "teacher_type": "native",
        "contract_type": "full_time",
        "scheduling_profile": {
            "max_daily_minutes": 360,
            "max_weekly_minutes": 1440,
            "min_weekly_minutes": 360,
            "qualified_course_types": ["ielts", "general_english"],
            "qualified_levels": ["elementary", "intermediate", "upper_intermediate"],
            "preferred_time_period": "evening",
        },
    },
    {
        "key": "michael.brooks",
        "email": "michael.brooks@tungtung.edu.vn",
        "first_name": "Michael",
        "last_name": "Brooks",
        "phone": "0909100003",
        "teacher_type": "native",
        "contract_type": "part_time",
        "scheduling_profile": {
            "max_daily_minutes": 270,
            "max_weekly_minutes": 720,
            "min_weekly_minutes": 180,
            "qualified_course_types": ["business", "general_english"],
            "qualified_levels": ["elementary", "intermediate"],
            "preferred_time_period": "afternoon",
        },
    },
    {
        "key": "emma.carter",
        "email": "emma.carter@tungtung.edu.vn",
        "first_name": "Emma",
        "last_name": "Carter",
        "phone": "0909100004",
        "teacher_type": "native",
        "contract_type": "part_time",
        "scheduling_profile": {
            "max_daily_minutes": 270,
            "max_weekly_minutes": 720,
            "min_weekly_minutes": 180,
            "qualified_course_types": ["ielts", "business"],
            "qualified_levels": ["intermediate", "upper_intermediate"],
            "preferred_time_period": "evening",
        },
    },
    {
        "key": "nguyen.minhanh",
        "email": "nguyen.minhanh@tungtung.edu.vn",
        "first_name": "Minh Anh",
        "last_name": "Nguyễn",
        "phone": "0909100005",
        "teacher_type": "local",
        "contract_type": "full_time",
        "scheduling_profile": {
            "max_daily_minutes": 360,
            "max_weekly_minutes": 1440,
            "min_weekly_minutes": 360,
            "qualified_course_types": ["ielts", "general_english"],
            "qualified_levels": ["elementary", "intermediate", "upper_intermediate"],
            "preferred_time_period": "evening",
        },
    },
    {
        "key": "tran.thuha",
        "email": "tran.thuha@tungtung.edu.vn",
        "first_name": "Thu Hà",
        "last_name": "Trần",
        "phone": "0909100006",
        "teacher_type": "local",
        "contract_type": "full_time",
        "scheduling_profile": {
            "max_daily_minutes": 360,
            "max_weekly_minutes": 1440,
            "min_weekly_minutes": 360,
            "qualified_course_types": ["ielts", "business"],
            "qualified_levels": ["elementary", "intermediate", "upper_intermediate"],
            "preferred_time_period": "morning",
        },
    },
    {
        "key": "pham.hoangnam",
        "email": "pham.hoangnam@tungtung.edu.vn",
        "first_name": "Hoàng Nam",
        "last_name": "Phạm",
        "phone": "0909100007",
        "teacher_type": "local",
        "contract_type": "full_time",
        "scheduling_profile": {
            "max_daily_minutes": 360,
            "max_weekly_minutes": 1260,
            "min_weekly_minutes": 360,
            "qualified_course_types": ["general_english", "business"],
            "qualified_levels": ["elementary", "intermediate"],
            "preferred_time_period": "afternoon",
        },
    },
    {
        "key": "le.thaovy",
        "email": "le.thaovy@tungtung.edu.vn",
        "first_name": "Thảo Vy",
        "last_name": "Lê",
        "phone": "0909100008",
        "teacher_type": "local",
        "contract_type": "part_time",
        "scheduling_profile": {
            "max_daily_minutes": 270,
            "max_weekly_minutes": 720,
            "min_weekly_minutes": 180,
            "qualified_course_types": ["general_english", "ielts"],
            "qualified_levels": ["elementary", "intermediate"],
            "preferred_time_period": "evening",
        },
    },
]

# day_of_week: 0=Monday .. 6=Sunday
NEW_TEACHER_UNAVAILABILITY = [
    ("david.thompson", 2, [5, 6], "Họp chuyên môn học thuật"),
    ("david.thompson", 6, None, "Nghỉ cuối tuần"),
    ("sarah.jenkins", 0, [1, 2], "Lịch giảng dạy đối tác"),
    ("sarah.jenkins", 3, [1, 2], "Soạn giáo trình IELTS"),
    ("michael.brooks", 1, [5, 6], "Bận cá nhân buổi tối"),
    ("michael.brooks", 4, [1, 2], "Công việc ngoài giờ"),
    ("emma.carter", 0, [1, 2, 3], "Học cao học"),
    ("emma.carter", 2, [1, 2], "Nghiên cứu chuyên môn"),
    ("nguyen.minhanh", 3, [1, 2], "Họp tổ IELTS"),
    ("tran.thuha", 5, [5, 6], "Lịch gia đình cuối tuần"),
    ("pham.hoangnam", 2, [5, 6], "Học chứng chỉ TESOL"),
    ("le.thaovy", 1, [1, 2, 3], "Giảng dạy đại học"),
]

STUDENT_NAMES: List[Tuple[str, str]] = [
    ("Anh Tuấn", "Nguyễn"),
    ("Bảo Châu", "Trần"),
    ("Cẩm Tú", "Lê"),
    ("Đức Huy", "Phạm"),
    ("Gia Hân", "Hoàng"),
    ("Hải Đăng", "Huỳnh"),
    ("Hoài An", "Phan"),
    ("Hồng Nhung", "Vũ"),
    ("Hữu Phúc", "Võ"),
    ("Khánh Linh", "Đặng"),
    ("Khôi Nguyên", "Bùi"),
    ("Lan Anh", "Đỗ"),
    ("Minh Khang", "Hồ"),
    ("Minh Thư", "Ngô"),
    ("Mỹ Duyên", "Dương"),
    ("Nam Khánh", "Lý"),
    ("Ngọc Ánh", "Nguyễn"),
    ("Ngọc Hân", "Trần"),
    ("Nhật Minh", "Lê"),
    ("Phương Nghi", "Phạm"),
    ("Quang Vinh", "Hoàng"),
    ("Quốc Bảo", "Huỳnh"),
    ("Thanh Hà", "Phan"),
    ("Thanh Tùng", "Vũ"),
    ("Thảo Nguyên", "Võ"),
    ("Thế Anh", "Đặng"),
    ("Thiên Ân", "Bùi"),
    ("Thùy Dương", "Đỗ"),
    ("Tiến Đạt", "Hồ"),
    ("Trâm Anh", "Ngô"),
    ("Trọng Nhân", "Dương"),
    ("Trung Kiên", "Lý"),
    ("Tuấn Kiệt", "Nguyễn"),
    ("Tường Vy", "Trần"),
    ("Uyên Nhi", "Lê"),
    ("Văn Hậu", "Phạm"),
    ("Việt Anh", "Hoàng"),
    ("Xuân Mai", "Huỳnh"),
    ("Yến Nhi", "Phan"),
    ("Bảo Nam", "Vũ"),
    ("Duy Khang", "Võ"),
    ("Hà My", "Đặng"),
    ("Khang Hy", "Bùi"),
    ("Kim Ngân", "Đỗ"),
    ("Linh Đan", "Hồ"),
    ("Mạnh Cường", "Ngô"),
    ("Nhã Uyên", "Dương"),
    ("Phúc Lâm", "Lý"),
    ("Song Thư", "Nguyễn"),
    ("Thái Sơn", "Trần"),
]

# Strictly use ClassStatus.ACTIVE and ClassStatus.SCHEDULED for live Postgres enum compatibility.
NEW_CLASSES = [
    {
        "name": "IELTS-FD-02",
        "course": "IELTS Foundation",
        "status": ClassStatus.ACTIVE,
        "sessions_per_week": 3,
        "weekly_pattern": "mon_wed_fri",
        "enforce_same_start_time": True,
        "target_students": 16,
        "max_students": 20,
        "preferred_slots": [
            {"day": "monday", "slots": [5, 6]},
            {"day": "wednesday", "slots": [5, 6]},
            {"day": "friday", "slots": [5, 6]},
        ],
        "unavailable_slots": [],
        "room": "Room 101",
        "primary_teacher": "nguyen.minhanh",
        "eligible_teachers": ["nguyen.minhanh", "sarah.jenkins", "teacher.an", "le.thaovy"],
        "shared_student_group_id": None,
        "student_indices": list(range(0, 16)),  # 16
        "notes": "Seed CSOP: Lớp IELTS Foundation tối T2-4-6, đồng bộ giờ bắt đầu.",
    },
    {
        "name": "IELTS-FD-03",
        "course": "IELTS Foundation",
        "status": ClassStatus.ACTIVE,
        "sessions_per_week": 3,
        "weekly_pattern": "tue_thu_sat",
        "enforce_same_start_time": True,
        "target_students": 18,
        "max_students": 20,
        "preferred_slots": [
            {"day": "tuesday", "slots": [1, 2]},
            {"day": "thursday", "slots": [1, 2]},
            {"day": "saturday", "slots": [1, 2]},
        ],
        "unavailable_slots": [{"day": "tuesday", "slots": [5, 6]}],
        "room": "Room 103",
        "primary_teacher": "tran.thuha",
        "eligible_teachers": ["tran.thuha", "david.thompson", "teacher.binh"],
        "shared_student_group_id": None,
        "student_indices": list(range(16, 34)),  # 18
        "notes": "Seed CSOP: Lớp IELTS Foundation sáng T3-5-7, tránh tối T3.",
    },
    {
        "name": "IELTS-FD-04",
        "course": "IELTS Foundation",
        "status": ClassStatus.SCHEDULED,
        "sessions_per_week": 2,
        "weekly_pattern": "sat_sun",
        "enforce_same_start_time": False,
        "target_students": 14,
        "max_students": 20,
        "preferred_slots": [
            {"day": "saturday", "slots": [1, 2]},
            {"day": "sunday", "slots": [1, 2]},
        ],
        "unavailable_slots": [],
        "room": "Room 101",
        "primary_teacher": "sarah.jenkins",
        "eligible_teachers": ["sarah.jenkins", "nguyen.minhanh", "le.thaovy"],
        "shared_student_group_id": None,
        "student_indices": list(range(34, 48)),  # 14
        "notes": "Seed CSOP: Lớp IELTS Foundation cuối tuần T7-CN.",
    },
    {
        "name": "IELTS-IT-02",
        "course": "IELTS Intensive",
        "status": ClassStatus.ACTIVE,
        "sessions_per_week": 3,
        "weekly_pattern": "mon_wed_fri",
        "enforce_same_start_time": True,
        "target_students": 22,
        "max_students": 25,
        "preferred_slots": [
            {"day": "monday", "slots": [5, 6]},
            {"day": "wednesday", "slots": [5, 6]},
            {"day": "friday", "slots": [5, 6]},
        ],
        "unavailable_slots": [{"day": "monday", "slots": [1, 2]}],
        "room": "Room 102",
        "primary_teacher": "emma.carter",
        "eligible_teachers": ["emma.carter", "nguyen.minhanh", "david.thompson", "teacher.chi"],
        "shared_student_group_id": "cohort-ielts-k26",
        "student_indices": list(range(0, 22)),  # 22; shares 0..7 (8 students) with BIZ-COM-04
        "notes": "Seed CSOP: Lớp IELTS Intensive thuộc cohort-ielts-k26 (kiểm tra HC3).",
    },
    {
        "name": "IELTS-IT-03",
        "course": "IELTS Intensive",
        "status": ClassStatus.ACTIVE,
        "sessions_per_week": 3,
        "weekly_pattern": "tue_thu_sat",
        "enforce_same_start_time": True,
        "target_students": 15,
        "max_students": 20,
        "preferred_slots": [
            {"day": "tuesday", "slots": [3, 4]},
            {"day": "thursday", "slots": [3, 4]},
            {"day": "saturday", "slots": [3, 4]},
        ],
        "unavailable_slots": [],
        "room": "Room 103",
        "primary_teacher": "david.thompson",
        "eligible_teachers": ["david.thompson", "tran.thuha", "emma.carter"],
        "shared_student_group_id": None,
        "student_indices": list(range(22, 37)),  # 15
        "notes": "Seed CSOP: Lớp IELTS Intensive chiều T3-5-7.",
    },
    {
        "name": "IELTS-IT-04",
        "course": "IELTS Intensive",
        "status": ClassStatus.SCHEDULED,
        "sessions_per_week": 2,
        "weekly_pattern": "mon_thu",
        "enforce_same_start_time": False,
        "target_students": 12,
        "max_students": 20,
        "preferred_slots": [
            {"day": "monday", "slots": [5, 6]},
            {"day": "thursday", "slots": [5, 6]},
        ],
        "unavailable_slots": [],
        "room": "Room 101",
        "primary_teacher": "sarah.jenkins",
        "eligible_teachers": ["sarah.jenkins", "nguyen.minhanh", "emma.carter"],
        "shared_student_group_id": None,
        "student_indices": list(range(37, 49)),  # 12
        "notes": "Seed CSOP: Lớp IELTS Intensive tối T2-T5.",
    },
    {
        "name": "GE-A2-02",
        "course": "General English A2",
        "status": ClassStatus.ACTIVE,
        "sessions_per_week": 3,
        "weekly_pattern": "mon_wed_fri",
        "enforce_same_start_time": False,
        "target_students": 23,
        "max_students": 25,
        "preferred_slots": [
            {"day": "monday", "slots": [1, 2]},
            {"day": "wednesday", "slots": [1, 2]},
            {"day": "friday", "slots": [1, 2]},
        ],
        "unavailable_slots": [],
        "room": "Room 102",
        "primary_teacher": "tran.thuha",
        "eligible_teachers": ["tran.thuha", "pham.hoangnam", "teacher.an"],
        "shared_student_group_id": None,
        "student_indices": list(range(8, 31)),  # 23
        "notes": "Seed CSOP: Lớp GE-A2 sáng T2-4-6, sĩ số cao (kiểm tra P_cap).",
    },
    {
        "name": "GE-A2-03",
        "course": "General English A2",
        "status": ClassStatus.ACTIVE,
        "sessions_per_week": 3,
        "weekly_pattern": "tue_thu_sat",
        "enforce_same_start_time": False,
        "target_students": 17,
        "max_students": 20,
        "preferred_slots": [
            {"day": "tuesday", "slots": [3, 4]},
            {"day": "thursday", "slots": [3, 4]},
            {"day": "saturday", "slots": [3, 4]},
        ],
        "unavailable_slots": [{"day": "saturday", "slots": [5, 6]}],
        "room": "Room 101",
        "primary_teacher": "michael.brooks",
        "eligible_teachers": ["michael.brooks", "pham.hoangnam", "teacher.dung"],
        "shared_student_group_id": None,
        "student_indices": list(range(31, 48)),  # 17
        "notes": "Seed CSOP: Lớp GE-A2 chiều T3-5-7, tránh tối T7.",
    },
    {
        "name": "GE-A2-04",
        "course": "General English A2",
        "status": ClassStatus.SCHEDULED,
        "sessions_per_week": 2,
        "weekly_pattern": "tue_fri",
        "enforce_same_start_time": True,
        "target_students": 15,
        "max_students": 20,
        "preferred_slots": [
            {"day": "tuesday", "slots": [5, 6]},
            {"day": "friday", "slots": [5, 6]},
        ],
        "unavailable_slots": [],
        "room": "Room 103",
        "primary_teacher": "le.thaovy",
        "eligible_teachers": ["le.thaovy", "sarah.jenkins", "pham.hoangnam"],
        "shared_student_group_id": None,
        "student_indices": list(range(10, 25)),  # 15
        "notes": "Seed CSOP: Lớp GE-A2 tối T3-T6.",
    },
    {
        "name": "BIZ-COM-02",
        "course": "Business Communication",
        "status": ClassStatus.ACTIVE,
        "sessions_per_week": 2,
        "weekly_pattern": "mon_thu",
        "enforce_same_start_time": True,
        "target_students": 24,
        "max_students": 25,
        "preferred_slots": [
            {"day": "monday", "slots": [5, 6]},
            {"day": "thursday", "slots": [5, 6]},
        ],
        "unavailable_slots": [],
        "room": "Lab 201",
        "primary_teacher": "david.thompson",
        "eligible_teachers": ["david.thompson", "emma.carter", "tran.thuha", "teacher.binh"],
        "shared_student_group_id": "cohort-biz-k26",
        "student_indices": list(range(26, 50)),  # 24; shares 26..33 (8 students) with BIZ-COM-03
        "notes": "Seed CSOP: Lớp Business Communication thuộc cohort-biz-k26 (kiểm tra HC3).",
    },
    {
        "name": "BIZ-COM-03",
        "course": "Business Communication",
        "status": ClassStatus.ACTIVE,
        "sessions_per_week": 2,
        "weekly_pattern": "wed_sat",
        "enforce_same_start_time": False,
        "target_students": 14,
        "max_students": 20,
        "preferred_slots": [
            {"day": "wednesday", "slots": [3, 4]},
            {"day": "saturday", "slots": [3, 4]},
        ],
        "unavailable_slots": [],
        "room": "Room 103",
        "primary_teacher": "michael.brooks",
        "eligible_teachers": ["michael.brooks", "pham.hoangnam", "tran.thuha"],
        "shared_student_group_id": "cohort-biz-k26",
        "student_indices": list(range(26, 40)),  # 14; shares 26..39 (all 14) with BIZ-COM-02
        "notes": "Seed CSOP: Lớp Business Communication thuộc cohort-biz-k26.",
    },
    {
        "name": "BIZ-COM-04",
        "course": "Business Communication",
        "status": ClassStatus.SCHEDULED,
        "sessions_per_week": 2,
        "weekly_pattern": None,
        "enforce_same_start_time": False,
        "target_students": 13,
        "max_students": 20,
        "preferred_slots": [
            {"day": "tuesday", "slots": [3, 4]},
            {"day": "friday", "slots": [3, 4]},
        ],
        "unavailable_slots": [{"day": "sunday", "slots": [1, 2, 3, 4, 5, 6]}],
        "room": "Lab 201",
        "primary_teacher": "pham.hoangnam",
        "eligible_teachers": ["pham.hoangnam", "david.thompson", "michael.brooks", "teacher.chi"],
        "shared_student_group_id": "cohort-ielts-k26",
        "student_indices": list(range(0, 13)),  # 13; shares 0..12 with IELTS-IT-02
        "notes": "Seed CSOP: Lớp Business Communication lịch linh hoạt, thuộc cohort-ielts-k26.",
    },
]


def _snapshot_counts(db) -> Dict[str, int]:
    return {
        "teachers": db.query(func.count(User.id))
        .filter(User.role == UserRole.TEACHER, User.deleted_at.is_(None))
        .scalar()
        or 0,
        "teacher_unavailability": db.query(func.count(TeacherUnavailability.id))
        .filter(TeacherUnavailability.deleted_at.is_(None))
        .scalar()
        or 0,
        "students": db.query(func.count(User.id))
        .filter(User.role == UserRole.STUDENT, User.deleted_at.is_(None))
        .scalar()
        or 0,
        "classes": db.query(func.count(Class.id))
        .filter(Class.deleted_at.is_(None))
        .scalar()
        or 0,
        "enrollments": db.query(func.count(ClassEnrollment.id))
        .filter(ClassEnrollment.deleted_at.is_(None))
        .scalar()
        or 0,
    }


def seed() -> None:
    db = SessionLocal()
    try:
        before = _snapshot_counts(db)
        hashed_password = get_password_hash(DEFAULT_PASSWORD)
        stats = {
            "teachers_added": 0,
            "teachers_skipped": 0,
            "unavail_added": 0,
            "unavail_skipped": 0,
            "students_added": 0,
            "students_skipped": 0,
            "classes_added": 0,
            "classes_skipped": 0,
            "enrollments_added": 0,
            "enrollments_skipped": 0,
        }

        # 1. Resolve existing courses & rooms (read-only, fail-fast if missing)
        courses: Dict[str, Course] = {}
        for name in REQUIRED_COURSES:
            course = (
                db.query(Course)
                .filter(Course.name == name, Course.deleted_at.is_(None))
                .first()
            )
            if not course:
                raise RuntimeError(f"Required existing course not found: {name}")
            courses[name] = course

        rooms: Dict[str, Room] = {}
        for name in REQUIRED_ROOMS:
            room = (
                db.query(Room)
                .filter(Room.name == name, Room.deleted_at.is_(None))
                .first()
            )
            if not room:
                raise RuntimeError(f"Required existing room not found: {name}")
            rooms[name] = room

        # Resolve existing teachers (read-only optional lookup)
        teachers_by_key: Dict[str, User] = {}
        for key, email in EXISTING_TEACHER_EMAILS.items():
            existing = (
                db.query(User)
                .filter(User.email == email, User.deleted_at.is_(None))
                .first()
            )
            if existing:
                teachers_by_key[key] = existing

        # 2. Seed +8 new teachers (strictly additive)
        for spec in NEW_TEACHERS:
            existing = (
                db.query(User)
                .filter(User.email == spec["email"], User.deleted_at.is_(None))
                .first()
            )
            if existing:
                teachers_by_key[spec["key"]] = existing
                stats["teachers_skipped"] += 1
                continue

            teacher = User(
                id=uuid.uuid4(),
                email=spec["email"],
                password_hash=hashed_password,
                auth_provider="local",
                role=UserRole.TEACHER,
                status=UserStatus.ACTIVE,
                first_name=spec["first_name"],
                last_name=spec["last_name"],
                phone=spec["phone"],
                teacher_type=spec["teacher_type"],
                contract_type=spec["contract_type"],
                scheduling_profile=spec["scheduling_profile"],
                is_first_login=False,
                must_change_password=False,
            )
            db.add(teacher)
            db.flush()
            teachers_by_key[spec["key"]] = teacher
            stats["teachers_added"] += 1

        # 3. Seed +12 recurring teacher_unavailability rules
        for t_key, day_of_week, slots, reason in NEW_TEACHER_UNAVAILABILITY:
            teacher = teachers_by_key[t_key]
            existing = (
                db.query(TeacherUnavailability)
                .filter(
                    TeacherUnavailability.teacher_id == teacher.id,
                    TeacherUnavailability.is_recurring.is_(True),
                    TeacherUnavailability.day_of_week == day_of_week,
                    TeacherUnavailability.reason == reason,
                    TeacherUnavailability.deleted_at.is_(None),
                )
                .first()
            )
            if existing:
                stats["unavail_skipped"] += 1
                continue

            unavail = TeacherUnavailability(
                id=uuid.uuid4(),
                teacher_id=teacher.id,
                unavailable_date=None,
                time_slots=slots,
                reason=reason,
                is_recurring=True,
                day_of_week=day_of_week,
            )
            db.add(unavail)
            stats["unavail_added"] += 1

        # 4. Seed +50 new students
        students: List[User] = []
        for idx, (first_name, last_name) in enumerate(STUDENT_NAMES, start=1):
            email = f"seed.student{idx:02d}@tungtung.edu.vn"
            phone = f"0981{idx:06d}"
            existing = (
                db.query(User)
                .filter(User.email == email, User.deleted_at.is_(None))
                .first()
            )
            if existing:
                students.append(existing)
                stats["students_skipped"] += 1
                continue

            student = User(
                id=uuid.uuid4(),
                email=email,
                password_hash=hashed_password,
                auth_provider="local",
                role=UserRole.STUDENT,
                status=UserStatus.ACTIVE,
                first_name=first_name,
                last_name=last_name,
                phone=phone,
                is_first_login=False,
                must_change_password=False,
            )
            db.add(student)
            db.flush()
            students.append(student)
            stats["students_added"] += 1

        # 5. Seed +12 new classes & consistent enrollments
        now_utc = datetime.now(timezone.utc)
        for spec in NEW_CLASSES:
            course = courses[spec["course"]]
            room = rooms[spec["room"]]
            primary_teacher = teachers_by_key[spec["primary_teacher"]]
            eligible_ids: List[uuid.UUID] = []
            for key in spec["eligible_teachers"]:
                if key in teachers_by_key:
                    tid = teachers_by_key[key].id
                    if tid not in eligible_ids:
                        eligible_ids.append(tid)
            if primary_teacher.id not in eligible_ids:
                eligible_ids.insert(0, primary_teacher.id)

            fee_amount = Decimal(str(course.fee_amount))
            if spec["target_students"] > spec["max_students"]:
                raise ValueError(f"{spec['name']}: target_students > max_students")
            if spec["target_students"] > room.capacity:
                raise ValueError(
                    f"{spec['name']}: target_students ({spec['target_students']}) > room capacity ({room.capacity})"
                )
            if len(spec["student_indices"]) != spec["target_students"]:
                raise ValueError(f"{spec['name']}: student_indices length mismatch")

            cls = (
                db.query(Class)
                .filter(Class.name == spec["name"], Class.deleted_at.is_(None))
                .first()
            )
            if cls:
                stats["classes_skipped"] += 1
            else:
                cls = Class(
                    id=uuid.uuid4(),
                    name=spec["name"],
                    course_id=course.id,
                    teacher_id=primary_teacher.id,
                    room_id=room.id,
                    start_date=date(2026, 12, 1),
                    end_date=date(2027, 6, 30),
                    preferred_slots=spec["preferred_slots"],
                    unavailable_slots=spec["unavailable_slots"],
                    max_students=spec["max_students"],
                    current_students=0,
                    fee_amount=fee_amount,
                    sessions_per_week=spec["sessions_per_week"],
                    weekly_pattern=spec["weekly_pattern"],
                    enforce_same_start_time=spec["enforce_same_start_time"],
                    eligible_teacher_ids=eligible_ids,
                    shared_student_group_id=spec["shared_student_group_id"],
                    is_online=False,
                    status=spec["status"],
                    notes=spec["notes"],
                )
                db.add(cls)
                db.flush()
                stats["classes_added"] += 1

            # Enroll exact deterministic students (idempotent on (class_id, student_id))
            for s_idx in spec["student_indices"]:
                student = students[s_idx]
                existing_enroll = (
                    db.query(ClassEnrollment)
                    .filter(
                        ClassEnrollment.class_id == cls.id,
                        ClassEnrollment.student_id == student.id,
                    )
                    .first()
                )
                if existing_enroll:
                    stats["enrollments_skipped"] += 1
                    continue

                enrollment = ClassEnrollment(
                    id=uuid.uuid4(),
                    class_id=cls.id,
                    student_id=student.id,
                    enrollment_date=now_utc,
                    fee_paid=fee_amount,
                    payment_status=PaymentStatus.PAID,
                    status=EnrollmentStatus.ACTIVE,
                    attendance_rate=Decimal("0"),
                    notes=f"Seed CSOP enrollment for {spec['name']}",
                )
                db.add(enrollment)
                stats["enrollments_added"] += 1

            db.flush()
            active_count = (
                db.query(func.count(ClassEnrollment.id))
                .filter(
                    ClassEnrollment.class_id == cls.id,
                    ClassEnrollment.status == EnrollmentStatus.ACTIVE,
                    ClassEnrollment.deleted_at.is_(None),
                )
                .scalar()
                or 0
            )
            if cls.current_students != active_count:
                cls.current_students = active_count

        db.commit()
        after = _snapshot_counts(db)

        print("=== CSOP SEED SUMMARY ===")
        print(f"{'Entity':<25} {'Before':>8} {'Added':>8} {'Skipped':>8} {'After':>8}")
        print("-" * 61)
        print(f"{'teachers':<25} {before['teachers']:>8} {stats['teachers_added']:>8} {stats['teachers_skipped']:>8} {after['teachers']:>8}")
        print(f"{'teacher_unavailability':<25} {before['teacher_unavailability']:>8} {stats['unavail_added']:>8} {stats['unavail_skipped']:>8} {after['teacher_unavailability']:>8}")
        print(f"{'students':<25} {before['students']:>8} {stats['students_added']:>8} {stats['students_skipped']:>8} {after['students']:>8}")
        print(f"{'classes':<25} {before['classes']:>8} {stats['classes_added']:>8} {stats['classes_skipped']:>8} {after['classes']:>8}")
        print(f"{'class_enrollments':<25} {before['enrollments']:>8} {stats['enrollments_added']:>8} {stats['enrollments_skipped']:>8} {after['enrollments']:>8}")
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


if __name__ == "__main__":
    seed()
