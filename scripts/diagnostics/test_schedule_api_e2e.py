"""
End-to-End Verification Script for Schedule Runs & Calendar APIs (SCRUM-61)
"""
import os
import sys
import uuid
from datetime import date, timedelta

from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.stdout.reconfigure(encoding='utf-8')

from app.core.database import SessionLocal
from app.models.academic import Class, Room, Course
from app.models.user import User, UserRole
from app.models.session_attendance import ClassSession
from app.models.ga_schedule import GARun, GAScheduleProposal
from app.schemas.schedule.ga_schedule import GAScheduleRequest
from app.services.schedule.ga_service import ga_schedule_service
from app.services.schedule.schedule_service import schedule_service

def test_e2e_schedule_run_and_apply():
    db = SessionLocal()
    try:
        print("=== 1. PREPARING TEST DATA IN DATABASE ===")
        # Ensure at least 1 room exists
        room = db.query(Room).filter(Room.deleted_at.is_(None)).first()
        if not room:
            room = Room(name="Phòng Test 101", capacity=30, status="available")
            db.add(room)
            db.commit()
            db.refresh(room)
        print(f"Room: {room.name} ({room.id})")

        # Ensure teacher exists
        teacher = db.query(User).filter(User.role == UserRole.TEACHER, User.deleted_at.is_(None)).first()
        if not teacher:
            teacher = User(
                email=f"teacher_test_{uuid.uuid4().hex[:6]}@example.com",
                password_hash="test",
                first_name="Giáo Viên",
                last_name="Thử Nghiệm",
                role=UserRole.TEACHER,
                status="active"
            )
            db.add(teacher)
            db.commit()
            db.refresh(teacher)
        print(f"Teacher: {teacher.first_name} {teacher.last_name} ({teacher.id})")

        # Ensure course exists
        course = db.query(Course).filter(Course.deleted_at.is_(None)).first()
        if not course:
            course = Course(title="Khóa Test IELTS", code="IELTS-TEST", price=1000000)
            db.add(course)
            db.commit()
            db.refresh(course)

        # Ensure active class exists
        class_obj = db.query(Class).filter(Class.status == "active", Class.deleted_at.is_(None)).first()
        if not class_obj:
            class_obj = Class(
                name="Lớp Test A1",
                course_id=course.id,
                teacher_id=teacher.id,
                room_id=room.id,
                max_students=20,
                status="active",
                total_sessions=10,
                sessions_per_week=2
            )
            db.add(class_obj)
            db.commit()
            db.refresh(class_obj)
        print(f"Class: {class_obj.name} ({class_obj.id})")

        print("\n=== 2. TEST POST /api/v1/schedule/runs (algorithm_type='CP_SAT') ===")
        start_date = date.today() + timedelta(days=1)
        end_date = start_date + timedelta(days=13) # 2 weeks

        request = GAScheduleRequest(
            start_date=start_date.isoformat(),
            end_date=end_date.isoformat(),
            class_ids=[str(class_obj.id)],
            algorithm_type="CP_SAT",
            population_size=50,
            generations=50
        )

        init_res = ga_schedule_service.run_ga_schedule(db, request)
        run_id = init_res.run_id
        print(f"Schedule Run created: run_id={run_id}, status={init_res.status}")
        assert run_id is not None, "run_id must not be None"

        print("\n=== 3. EXECUTING RUN VIA CP-SAT SOLVER ===")
        ga_schedule_service.execute_ga_background(run_id, request)

        # Query detail
        detail = ga_schedule_service.get_run_result(db, run_id)
        print(f"Run completed!")
        print(f"- Status: {detail.status}")
        print(f"- Hard violations: {detail.hard_violations}")
        print(f"- Soft score: {detail.soft_score}")
        print(f"- Proposed sessions count: {len(detail.sessions)}")
        status_str = detail.status.value if hasattr(detail.status, "value") else str(detail.status)
        assert status_str in ["completed", "running"], f"Status was {status_str}"
        assert detail.hard_violations == 0, f"Expected 0 hard violations, got {detail.hard_violations}"
        assert len(detail.sessions) > 0, "Expected at least 1 proposed session"

        print("\n=== 4. TEST POST /api/v1/schedule/runs/{run_id}/apply ===")
        apply_res = ga_schedule_service.apply_ga_proposal(db, run_id)
        print(f"Applied successfully: created_count={apply_res.created_count}, message='{apply_res.message}'")
        assert apply_res.success is True, "apply must return success=True"
        assert apply_res.created_count == len(detail.sessions), "created_count must match proposed sessions"

        # Verify class_sessions in DB
        db_sessions = db.query(ClassSession).filter(
            ClassSession.class_id == class_obj.id,
            ClassSession.session_date >= start_date,
            ClassSession.session_date <= end_date,
            ClassSession.status == "scheduled"
        ).all()
        print(f"Verified {len(db_sessions)} ClassSession records in database with status='scheduled'!")
        assert len(db_sessions) >= apply_res.created_count, "Database must contain the applied class_sessions"

        print("\n=== 5. TEST GET /api/v1/schedule/calendar ===")
        # Test query by date range and class_id
        calendar_res = schedule_service.get_calendar_schedule(
            db,
            start_date=start_date,
            end_date=end_date,
            class_id=class_obj.id,
        )
        print(f"Calendar response (filtered by class_id): {calendar_res.total} sessions retrieved")
        assert calendar_res.total >= apply_res.created_count, "Calendar must return the created sessions"
        for s in calendar_res.sessions[:3]:
            print(f"  * {s.session_date} {s.start_time}-{s.end_time}: {s.class_name} | GV: {s.teacher_name} | Phòng: {s.room_name} | Trạng thái: {s.status}")

        # Test filter by assigned teacher
        assigned_teacher_id = db_sessions[0].teacher_id
        if assigned_teacher_id:
            cal_teacher = schedule_service.get_calendar_schedule(
                db,
                start_date=start_date,
                end_date=end_date,
                teacher_id=assigned_teacher_id,
            )
            print(f"Calendar response (filtered by teacher_id={assigned_teacher_id}): {cal_teacher.total} sessions retrieved")
            assert cal_teacher.total > 0, "Filter by teacher must return sessions"

        # Test filter by assigned room
        assigned_room_id = db_sessions[0].room_id
        if assigned_room_id:
            cal_room = schedule_service.get_calendar_schedule(
                db,
                start_date=start_date,
                end_date=end_date,
                room_id=assigned_room_id,
            )
            print(f"Calendar response (filtered by room_id={assigned_room_id}): {cal_room.total} sessions retrieved")
            assert cal_room.total > 0, "Filter by room must return sessions"

        print("\n>>> ALL ACCEPTANCE CRITERIA VERIFIED SUCCESSFULLY! <<<")

    finally:
        db.close()

if __name__ == "__main__":
    test_e2e_schedule_run_and_apply()
