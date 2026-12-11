"""Integration tests for System-Wide Learning Streak Service."""
from datetime import date, timedelta
from unittest.mock import patch
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from app.core.database import engine
from app.models.academic import Class, ClassEnrollment, ClassStatus, Course, CourseLevel, EnrollmentStatus
from app.models.streak import StreakActivityType, StreakTier, UserDailyActivity, UserStreak
from app.models.user import User, UserRole, UserStatus
from app.schemas.streak import StreakAdminConfigUpdate, StreakActivityRuleUpdate, StreakTierCreate, StreakTierUpdate
from app.services.streak import get_vn_today, streak_service


@pytest.fixture()
def db_session():
    connection = engine.connect()
    transaction = connection.begin()
    session = Session(bind=connection, join_transaction_mode="create_savepoint")
    try:
        yield session
    finally:
        session.close()
        transaction.rollback()
        connection.close()


def _make_user(db: Session, role: UserRole = UserRole.STUDENT, label: str = "learner") -> User:
    uid = uuid4()
    user = User(
        id=uid,
        email=f"{label}_{uid.hex[:8]}@test.tungtung.vn",
        password_hash="hashed",
        role=role,
        status=UserStatus.ACTIVE,
        first_name="Test",
        last_name=label.capitalize(),
    )
    db.add(user)
    db.flush()
    return user


def test_dynamic_activity_thresholds_and_pronunciation_vs_flashcard(db_session: Session):
    student = _make_user(db_session, UserRole.STUDENT, "thresh")

    # Flashcard default min=5: 1 review should NOT qualify streak yet
    st1 = streak_service.record_activity(
        db_session, student.id, StreakActivityType.FLASHCARD, count=1, notify_milestone=False
    )
    assert st1 is not None
    assert st1.current_streak == 0

    # Add 4 more flashcards -> reaches 5 -> qualifies!
    st2 = streak_service.record_activity(
        db_session, student.id, StreakActivityType.FLASHCARD, count=4, notify_milestone=False
    )
    assert st2 is not None
    assert st2.current_streak == 1

    # Another student completes 1 pronunciation -> qualifies immediately (min=1)
    student2 = _make_user(db_session, UserRole.STUDENT, "pron")
    st3 = streak_service.record_activity(
        db_session, student2.id, StreakActivityType.PRONUNCIATION, ref_id="p_1", notify_milestone=False
    )
    assert st3 is not None
    assert st3.current_streak == 1


def test_ref_id_idempotency_and_retroactive_attendance_and_revoke(db_session: Session):
    student = _make_user(db_session, UserRole.STUDENT, "attend")
    today = get_vn_today()
    yesterday = today - timedelta(days=1)
    day_before = today - timedelta(days=2)

    # Record today's exam
    streak_service.record_activity(
        db_session, student.id, StreakActivityType.EXAM, activity_date=today, ref_id="exam_1", notify_milestone=False
    )
    assert streak_service.get_user_streak(db_session, student.id)["current_streak"] == 1

    # Retroactive attendance for yesterday & day_before
    streak_service.record_activity(
        db_session, student.id, StreakActivityType.CLASS_ATTENDANCE, activity_date=yesterday, ref_id="sess_y", notify_milestone=False
    )
    # Duplicate ref_id for same session should be idempotent
    streak_service.record_activity(
        db_session, student.id, StreakActivityType.CLASS_ATTENDANCE, activity_date=yesterday, ref_id="sess_y", notify_milestone=False
    )
    act_y = (
        db_session.query(UserDailyActivity)
        .filter_by(user_id=student.id, activity_date=yesterday, activity_type="class_attendance")
        .first()
    )
    assert act_y is not None
    assert act_y.activity_count == 1

    streak_service.record_activity(
        db_session, student.id, StreakActivityType.CLASS_ATTENDANCE, activity_date=day_before, ref_id="sess_db", notify_milestone=False
    )
    assert streak_service.get_user_streak(db_session, student.id)["current_streak"] == 3

    # Revoke yesterday's attendance (e.g. teacher changed PRESENT -> ABSENT)
    streak_service.revoke_activity(
        db_session, student.id, StreakActivityType.CLASS_ATTENDANCE, activity_date=yesterday, ref_id="sess_y"
    )
    summary = streak_service.get_user_streak(db_session, student.id)
    assert summary["current_streak"] == 1
    assert summary["longest_streak"] == 1


def test_read_time_expiry_when_last_active_before_yesterday(db_session: Session):
    student = _make_user(db_session, UserRole.STUDENT, "expired")
    three_days_ago = get_vn_today() - timedelta(days=3)

    streak_service.record_activity(
        db_session, student.id, StreakActivityType.PRONUNCIATION, activity_date=three_days_ago, ref_id="old_1", notify_milestone=False
    )
    summary = streak_service.get_user_streak(db_session, student.id)
    assert summary["current_streak"] == 0
    assert summary["longest_streak"] == 1
    assert summary["today_completed"] is False


def test_tier_crud_and_auto_upgrade(db_session: Session):
    admin = _make_user(db_session, UserRole.CENTER_ADMIN, "admin")
    student = _make_user(db_session, UserRole.STUDENT, "tierstudent")

    # Create a custom 2-day tier
    tier = streak_service.create_tier(
        db_session,
        StreakTierCreate(
            name="Hai Ngày Khởi Động",
            min_days=2,
            badge_label="Mầm Xanh",
            badge_icon_key="star",
            badge_color="#4ba3c3",
            avatar_frame_style="cyan_ring",
            avatar_frame_color="#4ba3c3",
            display_order=1,
            is_active=True,
        ),
        admin_id=admin.id,
    )
    assert tier.min_days == 2

    today = get_vn_today()
    yesterday = today - timedelta(days=1)
    streak_service.record_activity(
        db_session, student.id, StreakActivityType.PRONUNCIATION, activity_date=yesterday, ref_id="t_1", notify_milestone=False
    )
    streak_service.record_activity(
        db_session, student.id, StreakActivityType.PRONUNCIATION, activity_date=today, ref_id="t_2", notify_milestone=False
    )

    summary = streak_service.get_user_streak(db_session, student.id)
    assert summary["current_streak"] == 2
    assert summary["current_tier"] is not None
    assert summary["current_tier"].id == tier.id

    # Update tier name
    updated = streak_service.update_tier(
        db_session, tier.id, StreakTierUpdate(name="Hai Ngày Đột Phá"), admin_id=admin.id
    )
    assert updated.name == "Hai Ngày Đột Phá"

    # Delete custom tier safely
    streak_service.delete_tier(db_session, tier.id, admin_id=admin.id)
    summary_after = streak_service.get_user_streak(db_session, student.id)
    assert summary_after["current_tier"] is None


def test_admin_config_update_and_reminder_deduplication(db_session: Session):
    admin = _make_user(db_session, UserRole.CENTER_ADMIN, "cfgadmin")
    s_warn = _make_user(db_session, UserRole.STUDENT, "warnuser")
    s_done = _make_user(db_session, UserRole.STUDENT, "doneuser")

    today = get_vn_today()
    yesterday = today - timedelta(days=1)

    # s_warn studied yesterday only -> at risk today
    streak_service.record_activity(
        db_session, s_warn.id, StreakActivityType.PRONUNCIATION, activity_date=yesterday, ref_id="w_1", notify_milestone=False
    )
    # s_done studied today -> safe
    streak_service.record_activity(
        db_session, s_done.id, StreakActivityType.PRONUNCIATION, activity_date=today, ref_id="d_1", notify_milestone=False
    )

    # Update config via admin API service
    new_cfg = streak_service.update_config(
        db_session,
        StreakAdminConfigUpdate(
            activities=[
                StreakActivityRuleUpdate(activity_type="flashcard", enabled=True, min_count=3),
                StreakActivityRuleUpdate(activity_type="pronunciation", enabled=True, min_count=1),
            ],
            reminder_enabled=True,
            reminder_hour_vn=20,
        ),
        admin_id=admin.id,
    )
    fc_rule = next(a for a in new_cfg["activities"] if a["activity_type"] == "flashcard")
    assert fc_rule["min_count"] == 3

    with patch.object(streak_service, "_dispatch_notification") as mock_send:
        res1 = streak_service.send_daily_streak_reminders(db_session, force=True)
        # s_warn must be reminded (and maybe existing backfilled users if any had yesterday), s_done must NOT
        reminded_ids = {call.args[1].user_id for call in mock_send.call_args_list}
        assert s_warn.id in reminded_ids
        assert s_done.id not in reminded_ids
        assert res1["notified_count"] >= 1

        # Second run same day must not duplicate reminder for s_warn
        mock_send.reset_mock()
        streak_service.send_daily_streak_reminders(db_session, force=True)
        reminded_ids_2 = {call.args[1].user_id for call in mock_send.call_args_list}
        assert s_warn.id not in reminded_ids_2


def test_class_streak_analytics(db_session: Session):
    teacher = _make_user(db_session, UserRole.TEACHER, "teacher")
    s1 = _make_user(db_session, UserRole.STUDENT, "cls_s1")
    s2 = _make_user(db_session, UserRole.STUDENT, "cls_s2")

    course = Course(
        name=f"IELTS Streak Test {uuid4().hex[:6]}",
        level=CourseLevel.INTERMEDIATE,
        duration_hours=40,
        fee_amount=1000000,
    )
    db_session.add(course)
    db_session.flush()

    today = get_vn_today()
    cls = Class(
        name=f"Class Streak {uuid4().hex[:6]}",
        course_id=course.id,
        teacher_id=teacher.id,
        start_date=today - timedelta(days=10),
        end_date=today + timedelta(days=30),
        max_students=20,
        current_students=2,
        fee_amount=1000000,
        sessions_per_week=3,
        status=ClassStatus.ONGOING,
    )
    db_session.add(cls)
    db_session.flush()

    db_session.add_all(
        [
            ClassEnrollment(class_id=cls.id, student_id=s1.id, status=EnrollmentStatus.ACTIVE),
            ClassEnrollment(class_id=cls.id, student_id=s2.id, status=EnrollmentStatus.ACTIVE),
        ]
    )
    db_session.flush()

    streak_service.record_activity(
        db_session, s1.id, StreakActivityType.PRONUNCIATION, activity_date=today, ref_id="c1", notify_milestone=False
    )
    streak_service.record_activity(
        db_session, s2.id, StreakActivityType.EXAM, activity_date=today - timedelta(days=1), ref_id="c2", notify_milestone=False
    )

    analytics = streak_service.get_class_streak_analytics(
        db_session, cls.id, days=14, current_user=teacher
    )
    assert analytics["summary"]["total_students"] == 2
    assert analytics["summary"]["active_today_count"] == 1
    assert analytics["summary"]["at_risk_count"] == 1
    assert len(analytics["daily_trend"]) == 14
    statuses = {st["student_id"]: st["risk_status"] for st in analytics["students"]}
    assert statuses[s1.id] == "safe"
    assert statuses[s2.id] == "warning"
