import json
import logging
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import exists, func, or_
from sqlalchemy.orm import Session, joinedload

from app.core.redis import redis_manager
from app.models.academic import Class, ClassStatus, Course, CourseStatus
from app.models.finance import Invoice, InvoiceStatus
from app.models.flashcard import FlashcardDeck, FlashcardReview
from app.models.lead import Lead, LeadStatus
from app.models.recommendation import RecommendationLog
from app.models.session_attendance import ClassSession
from app.models.test import AttemptStatus, Test, TestAttempt, TestResponse
from app.models.user import User, UserRole, UserStatus
from app.services.system.quota_service import get_all_user_quotas

logger = logging.getLogger(__name__)

ACTIVE_COURSES_CACHE_KEY = "catalog:agent:active_courses:v1"
OPEN_CLASSES_CACHE_KEY = "catalog:agent:open_classes:v1"
PUBLIC_CATALOG_CACHE_KEY = "cache:public_catalog_snapshot:v1"
PUBLIC_CATALOG_CACHE_TTL_SECONDS = 60
CATALOG_CACHE_TTL_SECONDS = 60


def _enum_val(value: Any) -> Optional[str]:
    if value is None:
        return None
    return value.value if hasattr(value, "value") else str(value)


def _parse_iso_date(raw: Optional[str], fallback: date) -> date:
    """Parse YYYY-MM-DD date string safely, returning fallback on invalid input."""
    if not raw or not isinstance(raw, str):
        return fallback
    try:
        return datetime.strptime(raw.strip(), "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return fallback


async def _read_redis_json(key: str) -> Optional[dict]:
    """Read and parse JSON dict from Redis cache; return None when unavailable."""
    client = redis_manager.redis_client
    if client is None:
        return None
    try:
        raw = await client.get(key)
        if not raw:
            return None
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else None
    except Exception as exc:
        logger.warning(f"Failed reading Redis cache '{key}': {exc}")
        return None


async def _write_redis_json(key: str, payload: dict, ttl: int = CATALOG_CACHE_TTL_SECONDS) -> None:
    """Write JSON dict payload to Redis cache with TTL; no-op when unavailable."""
    client = redis_manager.redis_client
    if client is None:
        return
    try:
        await client.set(key, json.dumps(payload, ensure_ascii=False), ex=ttl)
    except Exception as exc:
        logger.warning(f"Failed writing Redis cache '{key}': {exc}")


class AgentToolsService:
    """Service providing cached public catalog data for AI Agent tools."""

    async def get_active_courses_catalog(
        self,
        db: Session,
        level: Optional[str] = None,
        course_type: Optional[str] = None,
        keyword: Optional[str] = None,
    ) -> dict:
        """Return active non-deleted courses with open class counts and optional filters."""
        cached = await _read_redis_json(ACTIVE_COURSES_CACHE_KEY)
        if cached and isinstance(cached.get("items"), list):
            all_courses: list[dict] = cached["items"]
        else:
            courses = (
                db.query(Course)
                .filter(
                    Course.status == CourseStatus.ACTIVE,
                    Course.deleted_at.is_(None),
                )
                .order_by(Course.created_at.desc())
                .all()
            )
            count_rows = (
                db.query(Class.course_id, func.count(Class.id))
                .filter(
                    Class.status == ClassStatus.OPEN,
                    Class.deleted_at.is_(None),
                )
                .group_by(Class.course_id)
                .all()
            )
            open_counts = {row[0]: int(row[1]) for row in count_rows}

            all_courses = [
                {
                    "id": str(c.id),
                    "name": c.name,
                    "description": (c.description or "")[:300],
                    "level": _enum_val(c.level),
                    "course_type": _enum_val(c.course_type),
                    "duration_hours": c.duration_hours,
                    "fee_amount": float(c.fee_amount),
                    "currency": c.currency or "VND",
                    "open_class_count": int(open_counts.get(c.id, 0)),
                }
                for c in courses
            ]
            await _write_redis_json(
                ACTIVE_COURSES_CACHE_KEY,
                {"items": all_courses},
                ttl=CATALOG_CACHE_TTL_SECONDS,
            )

        filtered = list(all_courses)
        if level:
            norm_level = level.strip().lower()
            filtered = [c for c in filtered if (c.get("level") or "").lower() == norm_level]
        if course_type:
            norm_type = course_type.strip().lower()
            filtered = [c for c in filtered if (c.get("course_type") or "").lower() == norm_type]
        if keyword:
            kw = keyword.strip().lower()
            if kw:
                filtered = [
                    c
                    for c in filtered
                    if kw in (c.get("name") or "").lower()
                    or kw in (c.get("description") or "").lower()
                ]

        return {
            "total_active_courses": len(all_courses),
            "matched_count": len(filtered),
            "courses": filtered,
        }

    async def get_open_classes_catalog(
        self,
        db: Session,
        course_id: Optional[str] = None,
        level: Optional[str] = None,
        is_online: Optional[bool] = None,
        keyword: Optional[str] = None,
    ) -> dict:
        """Return open non-deleted classes for active non-deleted courses with optional filters."""
        cached = await _read_redis_json(OPEN_CLASSES_CACHE_KEY)
        if cached and isinstance(cached.get("items"), list):
            all_classes: list[dict] = cached["items"]
        else:
            classes = (
                db.query(Class)
                .options(joinedload(Class.course))
                .join(Course, Class.course_id == Course.id)
                .filter(
                    Class.status == ClassStatus.OPEN,
                    Class.deleted_at.is_(None),
                    Course.status == CourseStatus.ACTIVE,
                    Course.deleted_at.is_(None),
                )
                .order_by(Class.start_date.asc())
                .all()
            )
            all_classes = [
                {
                    "id": str(cls.id),
                    "name": cls.name,
                    "course_id": str(cls.course_id),
                    "course_name": cls.course.name,
                    "course_level": _enum_val(cls.course.level),
                    "start_date": cls.start_date.isoformat() if cls.start_date else None,
                    "end_date": cls.end_date.isoformat() if cls.end_date else None,
                    "sessions_per_week": cls.sessions_per_week,
                    "is_online": bool(cls.is_online),
                    "fee_amount": float(cls.fee_amount),
                    "max_students": cls.max_students,
                    "current_students": cls.current_students,
                    "available_spots": max(0, cls.max_students - cls.current_students),
                }
                for cls in classes
                if cls.course is not None
            ]
            await _write_redis_json(
                OPEN_CLASSES_CACHE_KEY,
                {"items": all_classes},
                ttl=CATALOG_CACHE_TTL_SECONDS,
            )

        filtered = list(all_classes)
        if course_id:
            target_cid = str(course_id).strip()
            filtered = [cls for cls in filtered if str(cls.get("course_id") or "") == target_cid]
        if level:
            norm_level = level.strip().lower()
            filtered = [cls for cls in filtered if (cls.get("course_level") or "").lower() == norm_level]
        if is_online is not None:
            filtered = [cls for cls in filtered if bool(cls.get("is_online")) is bool(is_online)]
        if keyword:
            kw = keyword.strip().lower()
            if kw:
                filtered = [
                    cls
                    for cls in filtered
                    if kw in (cls.get("name") or "").lower()
                    or kw in (cls.get("course_name") or "").lower()
                ]

        return {
            "total_open_classes": len(all_classes),
            "matched_count": len(filtered),
            "classes": filtered,
        }

    async def invalidate_public_catalog_snapshot_cache(self) -> None:
        """Delete cached combined public catalog snapshot in Redis."""
        client = redis_manager.redis_client
        if client is None:
            return
        try:
            await client.delete(PUBLIC_CATALOG_CACHE_KEY)
        except Exception as exc:
            logger.warning(f"Failed invalidating public catalog snapshot cache: {exc}")

    async def build_public_catalog_snapshot(self, db: Session, use_cache: bool = True) -> dict:
        """Build combined snapshot of active courses and open classes for agent requests (Redis-cached 60s)."""
        if use_cache:
            client = redis_manager.redis_client
            if client is not None:
                try:
                    raw = await client.get(PUBLIC_CATALOG_CACHE_KEY)
                    if raw:
                        parsed = json.loads(raw)
                        if isinstance(parsed, dict) and "courses" in parsed and "open_classes" in parsed:
                            return parsed
                except Exception as exc:
                    logger.warning(f"Failed reading public catalog snapshot cache: {exc}")

        courses_res = await self.get_active_courses_catalog(db)
        classes_res = await self.get_open_classes_catalog(db)
        snapshot = {
            "courses": courses_res["courses"],
            "open_classes": classes_res["classes"],
            "total_active_courses": courses_res["total_active_courses"],
            "total_open_classes": classes_res["total_open_classes"],
        }

        if use_cache:
            client = redis_manager.redis_client
            if client is not None:
                try:
                    await client.set(
                        PUBLIC_CATALOG_CACHE_KEY,
                        json.dumps(snapshot, ensure_ascii=False, default=str),
                        ex=PUBLIC_CATALOG_CACHE_TTL_SECONDS,
                    )
                except Exception as exc:
                    logger.warning(f"Failed writing public catalog snapshot cache: {exc}")

        return snapshot

    async def get_user_quota_status(self, db: Session, user: User) -> dict:
        """Return current daily & resource quotas for the authenticated user without consuming quota."""
        return await get_all_user_quotas(db=db, current_user=user)

    def get_user_test_attempts_summary(self, db: Session, user: User, limit: int = 5) -> dict:
        """Return recent non-deleted test attempts summary for the authenticated user."""
        clamped_limit = min(max(int(limit or 5), 1), 10)
        query = (
            db.query(TestAttempt)
            .options(joinedload(TestAttempt.test))
            .join(Test, TestAttempt.test_id == Test.id)
            .filter(
                TestAttempt.student_id == user.id,
                TestAttempt.deleted_at.is_(None),
                Test.deleted_at.is_(None),
            )
            .order_by(TestAttempt.started_at.desc())
        )
        total_attempts = int(query.count() or 0)
        attempts = query.limit(clamped_limit).all()

        return {
            "total_attempts": total_attempts,
            "attempts": [
                {
                    "attempt_id": str(a.id),
                    "test_title": a.test.title if a.test else None,
                    "status": _enum_val(a.status),
                    "band_score": float(a.band_score) if a.band_score is not None else None,
                    "total_score": float(a.total_score) if a.total_score is not None else None,
                    "percentage_score": float(a.percentage_score) if a.percentage_score is not None else None,
                    "started_at": a.started_at.isoformat() if a.started_at else None,
                    "submitted_at": a.submitted_at.isoformat() if a.submitted_at else None,
                }
                for a in attempts
            ],
        }

    def get_user_flashcard_progress(self, db: Session, user: User) -> dict:
        """Return flashcard deck and FSRS review progress for the authenticated user."""
        decks = (
            db.query(FlashcardDeck)
            .filter(
                FlashcardDeck.created_by == user.id,
                FlashcardDeck.deleted_at.is_(None),
            )
            .all()
        )
        deck_count = len(decks)
        total_cards_in_my_decks = sum(int(getattr(d, "card_count", 0) or 0) for d in decks)

        reviews = (
            db.query(FlashcardReview)
            .filter(
                FlashcardReview.user_id == user.id,
                FlashcardReview.deleted_at.is_(None),
            )
            .all()
        )
        now_utc = datetime.now(timezone.utc)
        reviewed_cards = 0
        due_cards = 0
        starred_cards = 0
        for r in reviews:
            if (getattr(r, "repetition_count", 0) or 0) > 0:
                reviewed_cards += 1
            due_dt = getattr(r, "due_date", None)
            if due_dt is not None:
                if due_dt.tzinfo is None:
                    due_dt = due_dt.replace(tzinfo=timezone.utc)
                if due_dt <= now_utc:
                    due_cards += 1
            if bool(getattr(r, "is_starred", False)):
                starred_cards += 1

        return {
            "deck_count": deck_count,
            "total_cards_in_my_decks": total_cards_in_my_decks,
            "reviewed_cards": reviewed_cards,
            "due_cards": due_cards,
            "starred_cards": starred_cards,
        }

    def get_student_invoices_summary(self, db: Session, student: User, limit: int = 10) -> dict:
        """Return tuition invoices summary and recent invoice items for an official student."""
        clamped_limit = min(max(int(limit or 10), 1), 10)
        all_invoices = (
            db.query(Invoice)
            .filter(
                Invoice.student_id == student.id,
                Invoice.deleted_at.is_(None),
            )
            .order_by(Invoice.created_at.desc())
            .all()
        )
        pending_invoices = [
            inv for inv in all_invoices if _enum_val(inv.status) == InvoiceStatus.PENDING.value
        ]
        pending_count = len(pending_invoices)
        pending_total_vnd = float(sum(float(inv.final_amount or 0) for inv in pending_invoices))
        paid_count = sum(
            1 for inv in all_invoices if _enum_val(inv.status) == InvoiceStatus.PAID.value
        )

        return {
            "pending_count": pending_count,
            "pending_total_vnd": pending_total_vnd,
            "paid_count": paid_count,
            "total_invoices": len(all_invoices),
            "invoices": [
                {
                    "invoice_id": str(inv.id),
                    "original_amount": float(inv.original_amount),
                    "discount_amount": float(inv.discount_amount),
                    "final_amount": float(inv.final_amount),
                    "status": _enum_val(inv.status),
                    "due_date": inv.due_date.isoformat() if inv.due_date else None,
                    "created_at": inv.created_at.isoformat() if inv.created_at else None,
                }
                for inv in all_invoices[:clamped_limit]
            ],
        }

    def get_student_roadmap_today(self, db: Session, student: User) -> dict:
        """Return latest personalized AI learning roadmap recommendation for an official student."""
        latest = (
            db.query(RecommendationLog)
            .filter(
                RecommendationLog.student_id == student.id,
                RecommendationLog.deleted_at.is_(None),
            )
            .order_by(RecommendationLog.generated_at.desc())
            .first()
        )
        if not latest:
            return {
                "has_roadmap": False,
                "predicted_band": None,
                "target_band": None,
                "weakest_skill": None,
                "estimated_weeks": None,
                "recommendation_type": None,
                "recommendation_data": None,
                "learning_path": None,
                "generated_at": None,
            }

        return {
            "has_roadmap": True,
            "predicted_band": float(latest.predicted_band) if latest.predicted_band is not None else None,
            "target_band": float(latest.target_band) if latest.target_band is not None else None,
            "weakest_skill": latest.weakest_skill,
            "estimated_weeks": int(latest.estimated_weeks) if latest.estimated_weeks is not None else None,
            "recommendation_type": latest.recommendation_type,
            "recommendation_data": latest.recommendation_data,
            "learning_path": latest.learning_path,
            "generated_at": latest.generated_at.isoformat() if latest.generated_at else None,
        }

    def get_teacher_schedule(
        self,
        db: Session,
        staff: User,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
    ) -> dict:
        """Return scoped teaching sessions for a teacher or TA within a date range."""
        start_d = _parse_iso_date(date_from, date.today())
        end_d = _parse_iso_date(date_to, start_d + timedelta(days=7))

        sessions = (
            db.query(ClassSession)
            .options(joinedload(ClassSession.session_class), joinedload(ClassSession.room))
            .join(Class, ClassSession.class_id == Class.id)
            .filter(
                ClassSession.deleted_at.is_(None),
                Class.deleted_at.is_(None),
                ClassSession.session_date >= start_d,
                ClassSession.session_date <= end_d,
                or_(
                    ClassSession.teacher_id == staff.id,
                    ClassSession.substitute_teacher_id == staff.id,
                    Class.ta_id == staff.id,
                ),
            )
            .order_by(ClassSession.session_date.asc(), ClassSession.start_time.asc())
            .limit(30)
            .all()
        )

        items = [
            {
                "session_id": str(s.id),
                "class_id": str(s.class_id),
                "class_name": s.session_class.name if s.session_class else "",
                "date": s.session_date.isoformat() if s.session_date else None,
                "start_time": s.start_time.strftime("%H:%M") if s.start_time else None,
                "end_time": s.end_time.strftime("%H:%M") if s.end_time else None,
                "room_name": s.room.name if s.room else None,
                "topic": s.topic,
                "status": _enum_val(s.status),
            }
            for s in sessions
        ]

        return {
            "date_from": start_d.isoformat(),
            "date_to": end_d.isoformat(),
            "total_sessions": len(items),
            "sessions": items,
        }

    def get_teacher_pending_grading(self, db: Session, staff: User) -> dict:
        """Return aggregate pending manual-grading count and top 10 attempts without student PII."""
        class_rows = (
            db.query(Class.id)
            .filter(
                Class.deleted_at.is_(None),
                or_(
                    Class.teacher_id == staff.id,
                    Class.substitute_teacher_id == staff.id,
                    Class.ta_id == staff.id,
                ),
            )
            .all()
        )
        staff_class_ids = [
            r[0] if isinstance(r, tuple) else getattr(r, "id", r)
            for r in class_rows
        ]
        if not staff_class_ids:
            return {"pending_count": 0, "pending_attempts": []}

        has_ungraded_manual = exists().where(
            TestResponse.attempt_id == TestAttempt.id,
            TestResponse.deleted_at.is_(None),
            TestResponse.auto_graded.is_(False),
            TestResponse.teacher_band_score.is_(None),
        )
        query = (
            db.query(TestAttempt)
            .options(joinedload(TestAttempt.test))
            .join(Test, TestAttempt.test_id == Test.id)
            .filter(
                Test.class_id.in_(staff_class_ids),
                Test.deleted_at.is_(None),
                TestAttempt.deleted_at.is_(None),
                TestAttempt.status == AttemptStatus.SUBMITTED,
                has_ungraded_manual,
            )
            .order_by(TestAttempt.submitted_at.asc().nullslast())
        )
        total_pending = int(query.count() or 0)
        attempts = query.limit(10).all()

        return {
            "pending_count": total_pending,
            "pending_attempts": [
                {
                    "attempt_id": str(a.id),
                    "test_id": str(a.test_id),
                    "test_title": a.test.title if a.test else None,
                    "class_id": str(a.test.class_id) if a.test and a.test.class_id else None,
                    "submitted_at": a.submitted_at.isoformat() if a.submitted_at else None,
                }
                for a in attempts
            ],
        }

    def get_admin_operations_summary(self, db: Session, admin: User) -> dict:
        """Return strictly aggregate-only center operations metrics (zero PII, zero salary data)."""
        active_courses_count = (
            db.query(func.count(Course.id))
            .filter(
                Course.status == CourseStatus.ACTIVE,
                Course.deleted_at.is_(None),
            )
            .scalar()
        )
        open_classes_count = (
            db.query(func.count(Class.id))
            .filter(
                Class.status == ClassStatus.OPEN,
                Class.deleted_at.is_(None),
            )
            .scalar()
        )
        ongoing_classes_count = (
            db.query(func.count(Class.id))
            .filter(
                Class.status.in_([ClassStatus.ONGOING, ClassStatus.ACTIVE]),
                Class.deleted_at.is_(None),
            )
            .scalar()
        )

        fill_rows = (
            db.query(Class.current_students, Class.max_students)
            .filter(
                Class.status.in_([ClassStatus.OPEN, ClassStatus.ONGOING, ClassStatus.ACTIVE]),
                Class.deleted_at.is_(None),
                Class.max_students > 0,
            )
            .all()
        )
        fill_rates: list[float] = []
        for row in fill_rows:
            if hasattr(row, "current_students") and hasattr(row, "max_students"):
                cur, mx = row.current_students, row.max_students
            else:
                cur, mx = row[0], row[1]
            if mx and mx > 0:
                fill_rates.append((float(cur or 0) / float(mx)) * 100.0)
        average_class_fill_rate_percent = (
            round(sum(fill_rates) / len(fill_rates), 1) if fill_rates else 0.0
        )

        new_leads_count = (
            db.query(func.count(Lead.id))
            .filter(
                Lead.status == LeadStatus.NEW,
                Lead.deleted_at.is_(None),
            )
            .scalar()
        )
        active_students_count = (
            db.query(func.count(User.id))
            .filter(
                User.role == UserRole.STUDENT,
                User.status == UserStatus.ACTIVE,
                User.deleted_at.is_(None),
            )
            .scalar()
        )
        guest_students_count = (
            db.query(func.count(User.id))
            .filter(
                User.role == UserRole.GUEST_STUDENT,
                User.status == UserStatus.ACTIVE,
                User.deleted_at.is_(None),
            )
            .scalar()
        )

        return {
            "active_courses_count": int(active_courses_count or 0),
            "open_classes_count": int(open_classes_count or 0),
            "ongoing_classes_count": int(ongoing_classes_count or 0),
            "average_class_fill_rate_percent": average_class_fill_rate_percent,
            "new_leads_count": int(new_leads_count or 0),
            "active_students_count": int(active_students_count or 0),
            "guest_students_count": int(guest_students_count or 0),
        }


agent_tools_service = AgentToolsService()
