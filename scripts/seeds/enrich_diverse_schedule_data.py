"""Idempotent enrichment script for diverse CSOP scheduling test data.

Does NOT delete any existing records. Adds/updates:
- Syncs expired seed classes (end_date < today) to COMPLETED via sync_class_statuses
- Diversifies Course session durations & enables native/local teacher_quota (HC9)
- Creates Kids (45m / 60m) and High School (120m / 135m) courses & classes
- Sets per-class duration overrides (+15m / 75m) on selected active classes
- Balances Teacher scheduling_profile & adds free-form / specific-date unavailabilities
- Adds Room changeover_buffer_minutes, equipment, and room unavailability windows

Run:
    .\\venv\\Scripts\\python.exe scripts\\enrich_diverse_schedule_data.py
"""
from __future__ import annotations

import os
import sys
from datetime import date, time
from decimal import Decimal

from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.core.database import SessionLocal
from app.models.academic import (
    Class,
    ClassEnrollment,
    ClassStatus,
    Course,
    CourseLevel,
    CourseStatus,
    CourseType,
    EnrollmentStatus,
    PaymentStatus,
    Room,
)
from app.models.ga_schedule import TeacherUnavailability
from app.models.user import User, UserRole
from app.services.academic.class_status import sync_class_statuses


def _full_name(user: User) -> str:
    return f"{user.first_name or ''} {user.last_name or ''}".strip() or user.email


def _find_teacher(teachers: list[User], name_substr: str) -> User:
    needle = name_substr.lower()
    for t in teachers:
        if needle in _full_name(t).lower():
            return t
    raise RuntimeError(f"Teacher not found matching: {name_substr}")


def _ensure_enrollments(db, cls_obj: Class, student_ids: list, target_count: int) -> None:
    existing = {
        r[0]
        for r in db.query(ClassEnrollment.student_id)
        .filter(
            ClassEnrollment.class_id == cls_obj.id,
            ClassEnrollment.deleted_at.is_(None),
        )
        .all()
    }
    needed = max(0, target_count - len(existing))
    added = 0
    for sid in student_ids:
        if added >= needed:
            break
        if sid in existing:
            continue
        db.add(
            ClassEnrollment(
                class_id=cls_obj.id,
                student_id=sid,
                fee_paid=cls_obj.fee_amount,
                payment_status=PaymentStatus.PAID,
                status=EnrollmentStatus.ACTIVE,
            )
        )
        added += 1
    db.flush()
    active_cnt = (
        db.query(ClassEnrollment)
        .filter(
            ClassEnrollment.class_id == cls_obj.id,
            ClassEnrollment.status == EnrollmentStatus.ACTIVE,
            ClassEnrollment.deleted_at.is_(None),
        )
        .count()
    )
    cls_obj.current_students = active_cnt


def main() -> None:
    db = SessionLocal()
    try:
        # 1. Sync expired classes to completed (no deletion)
        synced = sync_class_statuses(db)
        print(f"[1/6] Synced class statuses: {synced}")

        # 2. Diversify existing courses + add Kids & High School courses
        course_updates = {
            "General English A2": {"session_duration_minutes": 90, "teacher_quota": {}},
            "Business Communication": {
                "session_duration_minutes": 90,
                "teacher_quota": {"native": {"min": 1}, "local": {"min": 0}},
            },
            "IELTS Foundation": {"session_duration_minutes": 90, "teacher_quota": {}},
            "IELTS Intensive": {
                "session_duration_minutes": 120,
                "teacher_quota": {"native": {"min": 1}, "local": {"min": 1}},
            },
        }
        courses_by_name: dict[str, Course] = {}
        for c in db.query(Course).filter(Course.deleted_at.is_(None)).all():
            courses_by_name[c.name] = c
            if c.name in course_updates:
                upd = course_updates[c.name]
                c.session_duration_minutes = upd["session_duration_minutes"]
                c.teacher_quota = upd["teacher_quota"]

        new_courses = [
            {
                "name": "Kids English Starters",
                "description": "Tiếng Anh thiếu nhi (tiểu học) — buổi học ngắn 60 phút, sinh động có trợ giảng.",
                "level": CourseLevel.BEGINNER,
                "course_type": CourseType.GENERAL_ENGLISH,
                "duration_hours": 36,
                "session_duration_minutes": 60,
                "max_students": 16,
                "min_students": 6,
                "fee_amount": Decimal("3500000"),
                "teacher_quota": {"native": {"min": 1}, "local": {"min": 1}},
                "status": CourseStatus.ACTIVE,
            },
            {
                "name": "High School IELTS Prep (THPT)",
                "description": "Luyện thi IELTS chuyên sâu cho học sinh cấp 3 — buổi học dài 120–135 phút.",
                "level": CourseLevel.ADVANCED,
                "course_type": CourseType.IELTS,
                "duration_hours": 72,
                "session_duration_minutes": 120,
                "max_students": 20,
                "min_students": 8,
                "fee_amount": Decimal("6800000"),
                "teacher_quota": {"native": {"min": 1}, "local": {"min": 2}},
                "status": CourseStatus.ACTIVE,
            },
        ]
        created_courses = 0
        for spec in new_courses:
            existing = courses_by_name.get(spec["name"])
            if existing:
                for k, v in spec.items():
                    setattr(existing, k, v)
            else:
                obj = Course(**spec)
                db.add(obj)
                db.flush()
                courses_by_name[obj.name] = obj
                created_courses += 1
        print(f"[2/6] Updated 4 existing courses, created {created_courses} new courses")

        # 3. Balance scheduling_profile for the 4 older local teachers
        teachers = (
            db.query(User)
            .filter(User.role == UserRole.TEACHER, User.deleted_at.is_(None))
            .order_by(User.first_name)
            .all()
        )
        t_an = _find_teacher(teachers, "An Trần")
        t_binh = _find_teacher(teachers, "Bình Lê")
        t_chi = _find_teacher(teachers, "Chi Phạm")
        t_dung = _find_teacher(teachers, "Dũng Vũ")
        t_david = _find_teacher(teachers, "David Thompson")
        t_michael = _find_teacher(teachers, "Michael Brooks")
        t_emma = _find_teacher(teachers, "Emma Carter")
        t_sarah = _find_teacher(teachers, "Sarah Jenkins")
        t_minh_anh = _find_teacher(teachers, "Minh Anh")
        t_thu_ha = _find_teacher(teachers, "Thu Hà")
        t_hoang_nam = _find_teacher(teachers, "Hoàng Nam")
        t_thao_vy = _find_teacher(teachers, "Thảo Vy")

        profile_specs = [
            (
                t_an,
                "local",
                "full_time",
                {
                    "max_daily_minutes": 300,
                    "max_weekly_minutes": 1200,
                    "min_weekly_minutes": 240,
                    "qualified_course_types": ["ielts", "general_english"],
                    "preferred_time_period": "morning",
                },
            ),
            (
                t_binh,
                "local",
                "full_time",
                {
                    "max_daily_minutes": 300,
                    "max_weekly_minutes": 1200,
                    "min_weekly_minutes": 240,
                    "qualified_course_types": ["ielts", "general_english"],
                    "preferred_time_period": "afternoon",
                },
            ),
            (
                t_chi,
                "local",
                "part_time",
                {
                    "max_daily_minutes": 270,
                    "max_weekly_minutes": 900,
                    "min_weekly_minutes": 180,
                    "qualified_course_types": ["general_english", "conversation"],
                    "preferred_time_period": "morning",
                },
            ),
            (
                t_dung,
                "local",
                "full_time",
                {
                    "max_daily_minutes": 300,
                    "max_weekly_minutes": 1200,
                    "min_weekly_minutes": 240,
                    "qualified_course_types": ["business", "general_english"],
                    "preferred_time_period": "evening",
                },
            ),
        ]
        for t_obj, t_type, c_type, prof in profile_specs:
            t_obj.teacher_type = t_type
            t_obj.contract_type = c_type
            t_obj.scheduling_profile = prof
        print("[3/6] Balanced scheduling_profile for An, Bình, Chi, Dũng")

        # 4. Update duration overrides & eligible_teacher_ids on existing classes + add 4 new classes
        classes_by_name = {
            c.name: c
            for c in db.query(Class).filter(Class.deleted_at.is_(None)).all()
        }

        overrides = {
            "GE-A2-03": 105,
            "IELTS-FD-03": 105,
            "BIZ-COM-03": 75,
        }
        for cname, dur in overrides.items():
            if cname in classes_by_name:
                classes_by_name[cname].session_duration_minutes = dur

        # Ensure quota-enabled existing classes have at least 2 native + 2 local eligible teachers
        native_pool = [t_david.id, t_michael.id, t_emma.id, t_sarah.id]
        local_pool = [t_an.id, t_binh.id, t_chi.id, t_dung.id, t_minh_anh.id, t_thu_ha.id, t_hoang_nam.id, t_thao_vy.id]
        teacher_type_map = {t.id: (t.teacher_type or "local") for t in teachers}

        quota_class_extras = {
            "BIZ-COM-02": [t_david.id, t_michael.id, t_dung.id, t_hoang_nam.id],
            "BIZ-COM-03": [t_michael.id, t_sarah.id, t_dung.id, t_chi.id],
            "BIZ-COM-04": [t_hoang_nam.id, t_dung.id, t_emma.id, t_david.id],
            "IELTS-IT-02": [t_emma.id, t_sarah.id, t_an.id, t_minh_anh.id],
            "IELTS-IT-03": [t_david.id, t_michael.id, t_binh.id, t_thu_ha.id],
            "IELTS-IT-04": [t_sarah.id, t_emma.id, t_an.id, t_binh.id],
        }
        for cname, extra_ids in quota_class_extras.items():
            c_obj = classes_by_name.get(cname)
            if not c_obj:
                continue
            merged = list(dict.fromkeys(list(c_obj.eligible_teacher_ids or []) + extra_ids))
            if sum(1 for tid in merged if teacher_type_map.get(tid) == "native") < 2:
                for nid in native_pool:
                    if nid not in merged:
                        merged.append(nid)
                    if sum(1 for tid in merged if teacher_type_map.get(tid) == "native") >= 2:
                        break
            if sum(1 for tid in merged if teacher_type_map.get(tid) == "local") < 2:
                for lid in local_pool:
                    if lid not in merged:
                        merged.append(lid)
                    if sum(1 for tid in merged if teacher_type_map.get(tid) == "local") >= 2:
                        break
            c_obj.eligible_teacher_ids = merged

        # Get TAs and Students
        tas = (
            db.query(User)
            .filter(User.role == UserRole.TA, User.deleted_at.is_(None))
            .order_by(User.first_name)
            .all()
        )
        ta1 = tas[0].id if len(tas) > 0 else None
        ta2 = tas[1].id if len(tas) > 1 else ta1

        student_ids = [
            r[0]
            for r in db.query(User.id)
            .filter(User.role == UserRole.STUDENT, User.deleted_at.is_(None))
            .order_by(User.id)
            .all()
        ]

        new_class_specs = [
            {
                "name": "KIDS-ST-01",
                "course": courses_by_name["Kids English Starters"],
                "teacher_id": t_chi.id,
                "ta_id": ta1,
                "start_date": date(2026, 12, 1),
                "end_date": date(2027, 6, 30),
                "sessions_per_week": 2,
                "session_duration_minutes": 45,
                "weekly_pattern": "tue_fri",
                "enforce_same_start_time": True,
                "max_students": 16,
                "target_students": 12,
                "student_offset": 0,
                "fee_amount": Decimal("3500000"),
                "status": ClassStatus.ACTIVE,
                "eligible_teacher_ids": [t_chi.id, t_thao_vy.id, t_sarah.id, t_emma.id],
                "unavailable_slots": [
                    {"day": "tuesday", "start_time": "19:30", "end_time": "21:30", "reason": "Trẻ nhỏ không học tối muộn"},
                    {"day": "friday", "start_time": "19:30", "end_time": "21:30", "reason": "Trẻ nhỏ không học tối muộn"},
                ],
                "notes": "Lớp thiếu nhi tiểu học — ghi đè 45 phút/buổi, có trợ giảng.",
            },
            {
                "name": "KIDS-ST-02",
                "course": courses_by_name["Kids English Starters"],
                "teacher_id": t_an.id,
                "ta_id": ta2,
                "start_date": date(2026, 12, 1),
                "end_date": date(2027, 6, 30),
                "sessions_per_week": 2,
                "session_duration_minutes": None,  # Inherits 60m from course
                "weekly_pattern": "sat_sun",
                "enforce_same_start_time": False,
                "max_students": 16,
                "target_students": 14,
                "student_offset": 12,
                "fee_amount": Decimal("3500000"),
                "status": ClassStatus.ACTIVE,
                "eligible_teacher_ids": [t_an.id, t_chi.id, t_david.id, t_michael.id],
                "unavailable_slots": [
                    {"day": "sunday", "start_time": "18:00", "end_time": "21:30", "reason": "Trẻ nhỏ nghỉ tối Chủ nhật"},
                ],
                "notes": "Lớp thiếu nhi cuối tuần — kế thừa 60 phút từ khóa học, có trợ giảng.",
            },
            {
                "name": "HS-IELTS-01",
                "course": courses_by_name["High School IELTS Prep (THPT)"],
                "teacher_id": t_binh.id,
                "ta_id": None,
                "start_date": date(2026, 12, 1),
                "end_date": date(2027, 6, 30),
                "sessions_per_week": 3,
                "session_duration_minutes": None,  # Inherits 120m from course
                "weekly_pattern": "mon_wed_fri",
                "enforce_same_start_time": True,
                "max_students": 20,
                "target_students": 18,
                "student_offset": 24,
                "fee_amount": Decimal("6800000"),
                "status": ClassStatus.ACTIVE,
                "eligible_teacher_ids": [t_binh.id, t_minh_anh.id, t_an.id, t_david.id, t_sarah.id],
                "unavailable_slots": [
                    {"day": "monday", "start_time": "08:00", "end_time": "11:30", "reason": "Học sinh cấp 3 học chính khóa buổi sáng"},
                    {"day": "wednesday", "start_time": "08:00", "end_time": "11:30", "reason": "Học sinh cấp 3 học chính khóa buổi sáng"},
                    {"day": "friday", "start_time": "08:00", "end_time": "11:30", "reason": "Học sinh cấp 3 học chính khóa buổi sáng"},
                ],
                "notes": "Lớp cấp 3 ôn thi THPT — kế thừa 120 phút/buổi, tránh giờ học chính khóa sáng.",
            },
            {
                "name": "HS-IELTS-02",
                "course": courses_by_name["High School IELTS Prep (THPT)"],
                "teacher_id": t_dung.id,
                "ta_id": None,
                "start_date": date(2026, 12, 1),
                "end_date": date(2027, 6, 30),
                "sessions_per_week": 3,
                "session_duration_minutes": 135,
                "weekly_pattern": "tue_thu_sat",
                "enforce_same_start_time": True,
                "max_students": 20,
                "target_students": 16,
                "student_offset": 38,
                "fee_amount": Decimal("6800000"),
                "status": ClassStatus.SCHEDULED,
                "eligible_teacher_ids": [t_dung.id, t_binh.id, t_thu_ha.id, t_emma.id, t_michael.id],
                "unavailable_slots": [
                    {"day": "tuesday", "start_time": "08:00", "end_time": "11:30", "reason": "Học sinh cấp 3 học chính khóa buổi sáng"},
                    {"day": "thursday", "start_time": "08:00", "end_time": "11:30", "reason": "Học sinh cấp 3 học chính khóa buổi sáng"},
                ],
                "notes": "Lớp luyện đề cấp 3 — ghi đè 135 phút/buổi (+15p chữa bài).",
            },
        ]

        created_classes = 0
        for spec in new_class_specs:
            offset = spec["student_offset"]
            target_stu = spec["target_students"]
            rotated_students = student_ids[offset:] + student_ids[:offset]

            cls_obj = classes_by_name.get(spec["name"])
            if cls_obj:
                cls_obj.course_id = spec["course"].id
                cls_obj.teacher_id = spec["teacher_id"]
                cls_obj.ta_id = spec["ta_id"]
                cls_obj.sessions_per_week = spec["sessions_per_week"]
                cls_obj.session_duration_minutes = spec["session_duration_minutes"]
                cls_obj.weekly_pattern = spec["weekly_pattern"]
                cls_obj.enforce_same_start_time = spec["enforce_same_start_time"]
                cls_obj.max_students = spec["max_students"]
                cls_obj.status = spec["status"]
                cls_obj.eligible_teacher_ids = spec["eligible_teacher_ids"]
                cls_obj.unavailable_slots = spec["unavailable_slots"]
                cls_obj.notes = spec["notes"]
            else:
                cls_obj = Class(
                    name=spec["name"],
                    course_id=spec["course"].id,
                    teacher_id=spec["teacher_id"],
                    ta_id=spec["ta_id"],
                    start_date=spec["start_date"],
                    end_date=spec["end_date"],
                    preferred_slots=[],
                    unavailable_slots=spec["unavailable_slots"],
                    max_students=spec["max_students"],
                    current_students=0,
                    fee_amount=spec["fee_amount"],
                    sessions_per_week=spec["sessions_per_week"],
                    session_duration_minutes=spec["session_duration_minutes"],
                    weekly_pattern=spec["weekly_pattern"],
                    enforce_same_start_time=spec["enforce_same_start_time"],
                    eligible_teacher_ids=spec["eligible_teacher_ids"],
                    is_online=False,
                    status=spec["status"],
                    notes=spec["notes"],
                )
                db.add(cls_obj)
                db.flush()
                classes_by_name[cls_obj.name] = cls_obj
                created_classes += 1
            _ensure_enrollments(db, cls_obj, rotated_students, target_stu)

        print(f"[4/6] Updated overrides & quota pools, created {created_classes} new classes")

        # 5. Balance teacher unavailabilities (free-form time-range + specific-date + full-day)
        unavail_specs = [
            {
                "teacher_id": t_an.id,
                "is_recurring": True,
                "day_of_week": 1,
                "unavailable_date": None,
                "time_slots": None,
                "start_time": time(8, 30),
                "end_time": time(10, 15),
                "reason": "Họp chuyên môn sáng thứ 3",
            },
            {
                "teacher_id": t_an.id,
                "is_recurring": False,
                "day_of_week": None,
                "unavailable_date": date(2027, 1, 4),
                "time_slots": None,
                "start_time": time(13, 30),
                "end_time": time(15, 30),
                "reason": "Khám sức khỏe định kỳ",
            },
            {
                "teacher_id": t_binh.id,
                "is_recurring": True,
                "day_of_week": 3,
                "unavailable_date": None,
                "time_slots": None,
                "start_time": time(14, 0),
                "end_time": time(16, 0),
                "reason": "Chấm bài IELTS định kỳ",
            },
            {
                "teacher_id": t_binh.id,
                "is_recurring": True,
                "day_of_week": 6,
                "unavailable_date": None,
                "time_slots": None,
                "start_time": None,
                "end_time": None,
                "reason": "Nghỉ cuối tuần",
            },
            {
                "teacher_id": t_chi.id,
                "is_recurring": True,
                "day_of_week": 0,
                "unavailable_date": None,
                "time_slots": None,
                "start_time": time(18, 15),
                "end_time": time(20, 0),
                "reason": "Lớp cao học buổi tối",
            },
            {
                "teacher_id": t_dung.id,
                "is_recurring": True,
                "day_of_week": 4,
                "unavailable_date": None,
                "time_slots": None,
                "start_time": time(9, 0),
                "end_time": time(11, 15),
                "reason": "Hội thảo doanh nghiệp",
            },
            {
                "teacher_id": t_dung.id,
                "is_recurring": False,
                "day_of_week": None,
                "unavailable_date": date(2027, 1, 8),
                "time_slots": None,
                "start_time": time(17, 30),
                "end_time": time(20, 30),
                "reason": "Công tác ngoài trung tâm",
            },
            {
                "teacher_id": t_minh_anh.id,
                "is_recurring": True,
                "day_of_week": 2,
                "unavailable_date": None,
                "time_slots": None,
                "start_time": time(14, 0),
                "end_time": time(15, 30),
                "reason": "Họp phụ huynh nhóm IELTS",
            },
        ]
        added_unav = 0
        for spec in unavail_specs:
            exists = (
                db.query(TeacherUnavailability)
                .filter(
                    TeacherUnavailability.teacher_id == spec["teacher_id"],
                    TeacherUnavailability.reason == spec["reason"],
                    TeacherUnavailability.deleted_at.is_(None),
                )
                .first()
            )
            if not exists:
                db.add(TeacherUnavailability(**spec))
                added_unav += 1
        print(f"[5/6] Added {added_unav} balanced teacher unavailability rules")

        # 6. Room buffers, equipment & room blocked windows
        room_specs = {
            "Lab 201": {
                "changeover_buffer_minutes": 15,
                "equipment": ["projector", "computers", "audio_system"],
                "unavailable_slots": [
                    {"day": "wednesday", "start_time": "13:00", "end_time": "14:30", "reason": "Bảo trì máy tính định kỳ"}
                ],
            },
            "Room 101": {
                "changeover_buffer_minutes": 15,
                "equipment": ["projector", "whiteboard"],
                "unavailable_slots": [
                    {"day": "friday", "start_time": "16:30", "end_time": "18:00", "reason": "Vệ sinh & tổng dọn phòng"}
                ],
            },
            "Room 102": {
                "changeover_buffer_minutes": 10,
                "equipment": ["projector", "whiteboard", "audio_system"],
                "unavailable_slots": [
                    {"day": "sunday", "slots": [5, 6], "reason": "Khóa phòng tối Chủ nhật"}
                ],
            },
            "Room 103": {
                "changeover_buffer_minutes": 10,
                "equipment": ["whiteboard", "tv_screen"],
                "unavailable_slots": [],
            },
        }
        rooms = db.query(Room).filter(Room.deleted_at.is_(None)).all()
        for r in rooms:
            if r.name in room_specs:
                spec = room_specs[r.name]
                r.changeover_buffer_minutes = spec["changeover_buffer_minutes"]
                r.equipment = spec["equipment"]
                r.unavailable_slots = spec["unavailable_slots"]
        print("[6/6] Updated changeover buffers, equipment & unavailability for 4 rooms")

        db.commit()
        print("DONE: Enrichment committed successfully.")
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


if __name__ == "__main__":
    main()
