"""Idempotent backfill script to populate user_daily_activities and user_streaks from historical data."""
from datetime import datetime, timezone
import os
import sys
from typing import Dict, Set, Tuple
from uuid import UUID

from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.core.database import SessionLocal
from app.models.academic import ClassEnrollment
from app.models.adaptive_quiz import AdaptiveQuizSession, AdaptiveSessionStatus
from app.models.flashcard import FlashcardReview
from app.models.pronunciation import PronunciationAssessment, PronunciationPractice
from app.models.session_attendance import AttendanceRecord, AttendanceStatus, ClassSession
from app.models.streak import StreakActivityType, UserDailyActivity
from app.models.test import AttemptStatus, TestAttempt
from app.models.user import User, UserRole
from app.repositories.streak import user_daily_activity_repo
from app.services.streak.streak_service import streak_service, to_vn_date


def backfill() -> None:
    db = SessionLocal()
    try:
        learner_rows = (
            db.query(User.id)
            .filter(
                User.deleted_at.is_(None),
                User.role.in_([UserRole.STUDENT, UserRole.GUEST_STUDENT]),
            )
            .all()
        )
        learner_ids = {r.id for r in learner_rows}
        print(f"Found {len(learner_ids)} learner accounts to backfill...")

        # Aggregate (user_id, activity_date, activity_type) -> (count, refs, first_dt, last_dt)
        buckets: Dict[Tuple[UUID, object, str], dict] = {}

        def add_event(uid: UUID, act_date, act_type: str, ref: str, dt: datetime, xp: int):
            if uid not in learner_ids or act_date is None:
                return
            key = (uid, act_date, act_type)
            entry = buckets.get(key)
            if entry is None:
                buckets[key] = {
                    "count": 1,
                    "refs": {ref},
                    "first": dt,
                    "last": dt,
                    "xp": xp,
                }
            else:
                if ref not in entry["refs"]:
                    entry["refs"].add(ref)
                    entry["count"] += 1
                    entry["xp"] += xp
                if dt < entry["first"]:
                    entry["first"] = dt
                if dt > entry["last"]:
                    entry["last"] = dt

        # 1. Pronunciation practices & assessments
        for row in (
            db.query(PronunciationPractice.id, PronunciationPractice.student_id, PronunciationPractice.created_at)
            .filter(PronunciationPractice.deleted_at.is_(None))
            .all()
        ):
            dt = row.created_at or datetime.now(timezone.utc)
            add_event(row.student_id, to_vn_date(dt), StreakActivityType.PRONUNCIATION.value, str(row.id), dt, 10)

        for row in (
            db.query(PronunciationAssessment.id, PronunciationAssessment.student_id, PronunciationAssessment.created_at)
            .filter(PronunciationAssessment.deleted_at.is_(None))
            .all()
        ):
            dt = row.created_at or datetime.now(timezone.utc)
            add_event(row.student_id, to_vn_date(dt), StreakActivityType.PRONUNCIATION.value, f"assess_{row.id}", dt, 15)

        # 2. Flashcard reviews
        for row in (
            db.query(FlashcardReview.id, FlashcardReview.user_id, FlashcardReview.last_review_date, FlashcardReview.updated_at)
            .filter(FlashcardReview.deleted_at.is_(None))
            .all()
        ):
            dt = row.last_review_date or row.updated_at or datetime.now(timezone.utc)
            add_event(row.user_id, to_vn_date(dt), StreakActivityType.FLASHCARD.value, str(row.id), dt, 2)

        # 3. Exam attempts
        for row in (
            db.query(TestAttempt.id, TestAttempt.student_id, TestAttempt.submitted_at, TestAttempt.updated_at)
            .filter(
                TestAttempt.deleted_at.is_(None),
                TestAttempt.student_id.isnot(None),
                TestAttempt.status.in_([AttemptStatus.SUBMITTED, AttemptStatus.GRADED]),
            )
            .all()
        ):
            dt = row.submitted_at or row.updated_at or datetime.now(timezone.utc)
            add_event(row.student_id, to_vn_date(dt), StreakActivityType.EXAM.value, str(row.id), dt, 25)

        # 4. Adaptive quiz sessions
        for row in (
            db.query(AdaptiveQuizSession.id, AdaptiveQuizSession.user_id, AdaptiveQuizSession.completed_at, AdaptiveQuizSession.updated_at)
            .filter(
                AdaptiveQuizSession.deleted_at.is_(None),
                AdaptiveQuizSession.status == AdaptiveSessionStatus.COMPLETED.value,
            )
            .all()
        ):
            dt = row.completed_at or row.updated_at or datetime.now(timezone.utc)
            add_event(row.user_id, to_vn_date(dt), StreakActivityType.ADAPTIVE_QUIZ.value, str(row.id), dt, 20)

        # 5. Class attendance (present / late)
        for rec, sess in (
            db.query(AttendanceRecord, ClassSession)
            .join(ClassSession, ClassSession.id == AttendanceRecord.session_id)
            .filter(
                AttendanceRecord.deleted_at.is_(None),
                ClassSession.deleted_at.is_(None),
                AttendanceRecord.status.in_([AttendanceStatus.PRESENT, AttendanceStatus.LATE]),
            )
            .all()
        ):
            dt = rec.check_in_time or rec.created_at or datetime.now(timezone.utc)
            add_event(
                rec.student_id,
                sess.session_date,
                StreakActivityType.CLASS_ATTENDANCE.value,
                str(sess.id),
                dt,
                30,
            )

        rules_cache = {
            act_type: streak_service._get_activity_rule(db, act_type)
            for act_type in set(k[2] for k in buckets.keys())
        }

        affected_users: Set[UUID] = set()
        inserted_or_updated = 0
        for (uid, act_date, act_type), payload in buckets.items():
            enabled, min_count = rules_cache.get(act_type, (True, 1))
            existing = user_daily_activity_repo.get_activity(db, uid, act_date, act_type)
            if existing:
                existing_refs = set(existing.source_refs or [])
                merged_refs = list(existing_refs | payload["refs"])
                if len(merged_refs) > len(existing_refs):
                    existing.source_refs = merged_refs
                    existing.activity_count = max(existing.activity_count, len(merged_refs))
                    existing.qualifies_streak = bool(enabled and existing.activity_count >= min_count)
                    inserted_or_updated += 1
            else:
                cnt = payload["count"]
                db.add(
                    UserDailyActivity(
                        user_id=uid,
                        activity_date=act_date,
                        activity_type=act_type,
                        activity_count=cnt,
                        qualifies_streak=bool(enabled and cnt >= min_count),
                        xp_earned=payload["xp"],
                        source_refs=sorted(payload["refs"]),
                        first_activity_at=payload["first"],
                        last_activity_at=payload["last"],
                    )
                )
                inserted_or_updated += 1
            affected_users.add(uid)

        db.flush()
        for uid in affected_users:
            streak_service.recalculate_streak(db, uid, commit=False)
        db.commit()
        print(
            f"Backfill completed: {inserted_or_updated} activity buckets processed across {len(affected_users)} users."
        )
    except Exception as exc:
        db.rollback()
        print(f"Backfill failed: {exc}")
        raise
    finally:
        db.close()


if __name__ == "__main__":
    backfill()
