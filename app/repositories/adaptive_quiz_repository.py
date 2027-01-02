"""Repository layer for Adaptive Quiz (CAT & IRT).

Provides database query interfaces for:
- AdaptiveQuizSession
- AdaptiveQuizResponse
- AdaptiveAssessmentAssignment
- QuestionBank (IRT parameters, CAT pool, CRUD, search/filter/sort/pagination)
"""

from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple
from uuid import UUID

from sqlalchemy import func, or_
from sqlalchemy.orm import Session, joinedload

from app.models.adaptive_quiz import (
    AdaptiveAssessmentAssignment,
    AdaptiveQuizResponse,
    AdaptiveQuizSession,
    AdaptiveSessionPurpose,
    AdaptiveSessionStatus,
)
from app.models.test import (
    ContentStatus,
    QuestionBank,
    QuestionType,
    SkillArea,
)
from app.repositories.base import BaseRepository


DIFFICULTY_BINS_SPEC: List[Tuple[str, float, float]] = [
    ("[-2.5, -1.5)", -2.5, -1.5),
    ("[-1.5, -0.5)", -1.5, -0.5),
    ("[-0.5, 0.5)", -0.5, 0.5),
    ("[0.5, 1.5)", 0.5, 1.5),
    ("[1.5, 2.5]", 1.5, 2.5),
]

CAT_SKILL_AREAS: List[Tuple[str, SkillArea]] = [
    ("reading", SkillArea.READING),
    ("listening", SkillArea.LISTENING),
    ("grammar", SkillArea.GRAMMAR),
    ("vocabulary", SkillArea.VOCABULARY),
]

CAT_SKILL_ENUMS: List[SkillArea] = [skill_enum for _, skill_enum in CAT_SKILL_AREAS]

CAT_QUESTION_TYPE_ENUMS: List[QuestionType] = [
    QuestionType.MULTIPLE_CHOICE,
    QuestionType.TRUE_FALSE_NOT_GIVEN,
    QuestionType.YES_NO_NOT_GIVEN,
    QuestionType.MATCHING_HEADINGS,
    QuestionType.MATCHING_INFORMATION,
    QuestionType.MATCHING_FEATURES,
    QuestionType.SENTENCE_COMPLETION,
    QuestionType.SUMMARY_COMPLETION,
    QuestionType.NOTE_COMPLETION,
    QuestionType.SHORT_ANSWER,
]

SORT_COLUMN_MAP = {
    "created_at": QuestionBank.created_at,
    "irt_difficulty": QuestionBank.irt_difficulty,
    "irt_discrimination": QuestionBank.irt_discrimination,
    "usage_count": QuestionBank.usage_count,
    "title": QuestionBank.title,
}


def _to_skill_enum(skill_area: str) -> Optional[SkillArea]:
    if isinstance(skill_area, SkillArea):
        return skill_area
    try:
        return SkillArea(str(skill_area).strip().lower())
    except ValueError:
        return None


def _to_qtype_enum(qtype: str) -> Optional[QuestionType]:
    if isinstance(qtype, QuestionType):
        return qtype
    try:
        return QuestionType(str(qtype).strip().lower())
    except ValueError:
        return None


class AdaptiveQuizSessionRepository(BaseRepository[AdaptiveQuizSession]):
    def __init__(self):
        super().__init__(AdaptiveQuizSession)

    def get_by_id(self, db: Session, session_id: UUID) -> Optional[AdaptiveQuizSession]:
        return (
            db.query(AdaptiveQuizSession)
            .options(joinedload(AdaptiveQuizSession.responses).joinedload(AdaptiveQuizResponse.question))
            .filter(
                AdaptiveQuizSession.id == session_id,
                AdaptiveQuizSession.deleted_at.is_(None),
            )
            .first()
        )

    def get_active_session(
        self,
        db: Session,
        user_id: UUID,
        skill_area: str,
        purpose: Optional[str] = None,
    ) -> Optional[AdaptiveQuizSession]:
        query = db.query(AdaptiveQuizSession).filter(
            AdaptiveQuizSession.user_id == user_id,
            AdaptiveQuizSession.skill_area == skill_area,
            AdaptiveQuizSession.status == AdaptiveSessionStatus.IN_PROGRESS.value,
            AdaptiveQuizSession.deleted_at.is_(None),
        )
        if purpose is not None:
            query = query.filter(AdaptiveQuizSession.purpose == purpose)
        return query.first()

    def get_active_session_by_assignment(
        self, db: Session, user_id: UUID, assignment_id: UUID
    ) -> Optional[AdaptiveQuizSession]:
        return (
            db.query(AdaptiveQuizSession)
            .filter(
                AdaptiveQuizSession.user_id == user_id,
                AdaptiveQuizSession.assignment_id == assignment_id,
                AdaptiveQuizSession.status == AdaptiveSessionStatus.IN_PROGRESS.value,
                AdaptiveQuizSession.deleted_at.is_(None),
            )
            .first()
        )

    def get_latest_session_by_assignment(
        self, db: Session, user_id: UUID, assignment_id: UUID
    ) -> Optional[AdaptiveQuizSession]:
        return (
            db.query(AdaptiveQuizSession)
            .filter(
                AdaptiveQuizSession.user_id == user_id,
                AdaptiveQuizSession.assignment_id == assignment_id,
                AdaptiveQuizSession.deleted_at.is_(None),
            )
            .order_by(AdaptiveQuizSession.created_at.desc())
            .first()
        )

    def list_sessions_for_assignment(
        self, db: Session, assignment_id: UUID
    ) -> List[AdaptiveQuizSession]:
        return (
            db.query(AdaptiveQuizSession)
            .filter(
                AdaptiveQuizSession.assignment_id == assignment_id,
                AdaptiveQuizSession.deleted_at.is_(None),
            )
            .order_by(AdaptiveQuizSession.created_at.desc())
            .all()
        )

    def get_latest_completed_before(
        self,
        db: Session,
        user_id: UUID,
        skill_area: str,
        before_dt: datetime,
    ) -> Optional[AdaptiveQuizSession]:
        return (
            db.query(AdaptiveQuizSession)
            .filter(
                AdaptiveQuizSession.user_id == user_id,
                AdaptiveQuizSession.skill_area == skill_area,
                AdaptiveQuizSession.status == AdaptiveSessionStatus.COMPLETED.value,
                AdaptiveQuizSession.completed_at.isnot(None),
                AdaptiveQuizSession.completed_at < before_dt,
                AdaptiveQuizSession.deleted_at.is_(None),
            )
            .order_by(AdaptiveQuizSession.completed_at.desc())
            .first()
        )

    def list_by_user(
        self,
        db: Session,
        user_id: UUID,
        skill_area: Optional[str] = None,
        page: int = 1,
        page_size: int = 20,
    ) -> Tuple[List[AdaptiveQuizSession], int]:
        query = db.query(AdaptiveQuizSession).filter(
            AdaptiveQuizSession.user_id == user_id,
            AdaptiveQuizSession.deleted_at.is_(None),
        )

        if skill_area:
            query = query.filter(AdaptiveQuizSession.skill_area == skill_area)

        total = query.count()
        offset = (page - 1) * page_size
        items = (
            query.order_by(AdaptiveQuizSession.created_at.desc())
            .offset(offset)
            .limit(page_size)
            .all()
        )
        return items, total

    def count_today_sessions(self, db: Session, user_id: UUID) -> int:
        now = datetime.now(timezone.utc)
        start_of_day = datetime(now.year, now.month, now.day, tzinfo=timezone.utc)
        return (
            db.query(func.count(AdaptiveQuizSession.id))
            .filter(
                AdaptiveQuizSession.user_id == user_id,
                AdaptiveQuizSession.purpose != AdaptiveSessionPurpose.PROGRESS_CHECK.value,
                AdaptiveQuizSession.created_at >= start_of_day,
                AdaptiveQuizSession.deleted_at.is_(None),
            )
            .scalar()
            or 0
        )

    def count_recent_placement_tests(self, db: Session, user_id: UUID, days: int = 30) -> int:
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        return (
            db.query(func.count(AdaptiveQuizSession.id))
            .filter(
                AdaptiveQuizSession.user_id == user_id,
                AdaptiveQuizSession.purpose == AdaptiveSessionPurpose.PLACEMENT.value,
                AdaptiveQuizSession.status == AdaptiveSessionStatus.COMPLETED.value,
                AdaptiveQuizSession.created_at >= cutoff,
                AdaptiveQuizSession.deleted_at.is_(None),
            )
            .scalar()
            or 0
        )


class AdaptiveAssessmentAssignmentRepository(BaseRepository[AdaptiveAssessmentAssignment]):
    def __init__(self):
        super().__init__(AdaptiveAssessmentAssignment)

    def get_by_id(self, db: Session, assignment_id: UUID) -> Optional[AdaptiveAssessmentAssignment]:
        return (
            db.query(AdaptiveAssessmentAssignment)
            .filter(
                AdaptiveAssessmentAssignment.id == assignment_id,
                AdaptiveAssessmentAssignment.deleted_at.is_(None),
            )
            .first()
        )

    def list_by_class(self, db: Session, class_id: UUID) -> List[AdaptiveAssessmentAssignment]:
        return (
            db.query(AdaptiveAssessmentAssignment)
            .filter(
                AdaptiveAssessmentAssignment.class_id == class_id,
                AdaptiveAssessmentAssignment.deleted_at.is_(None),
            )
            .order_by(AdaptiveAssessmentAssignment.created_at.desc())
            .all()
        )

    def list_by_class_ids(
        self, db: Session, class_ids: Sequence[UUID]
    ) -> List[AdaptiveAssessmentAssignment]:
        if not class_ids:
            return []
        return (
            db.query(AdaptiveAssessmentAssignment)
            .filter(
                AdaptiveAssessmentAssignment.class_id.in_(list(class_ids)),
                AdaptiveAssessmentAssignment.deleted_at.is_(None),
            )
            .order_by(AdaptiveAssessmentAssignment.created_at.desc())
            .all()
        )


class AdaptiveQuizResponseRepository(BaseRepository[AdaptiveQuizResponse]):
    def __init__(self):
        super().__init__(AdaptiveQuizResponse)

    def list_by_session(
        self, db: Session, session_id: UUID
    ) -> List[AdaptiveQuizResponse]:
        return (
            db.query(AdaptiveQuizResponse)
            .options(joinedload(AdaptiveQuizResponse.question))
            .filter(
                AdaptiveQuizResponse.session_id == session_id,
                AdaptiveQuizResponse.deleted_at.is_(None),
            )
            .order_by(AdaptiveQuizResponse.item_position.asc())
            .all()
        )


class AdaptiveQuestionPoolRepository(BaseRepository[QuestionBank]):
    def __init__(self):
        super().__init__(QuestionBank)

    def get_question_by_id(self, db: Session, question_id: UUID) -> Optional[QuestionBank]:
        return (
            db.query(QuestionBank)
            .filter(
                QuestionBank.id == question_id,
                QuestionBank.deleted_at.is_(None),
            )
            .first()
        )

    def create_question(self, db: Session, data: Dict[str, Any]) -> QuestionBank:
        question = QuestionBank(**data)
        db.add(question)
        db.commit()
        db.refresh(question)
        return question

    def update_question(
        self, db: Session, question: QuestionBank, update_data: Dict[str, Any]
    ) -> QuestionBank:
        for key, value in update_data.items():
            setattr(question, key, value)
        db.commit()
        db.refresh(question)
        return question

    def soft_delete_question(
        self, db: Session, question: QuestionBank, user_id: Optional[UUID] = None
    ) -> QuestionBank:
        question.deleted_at = datetime.now(timezone.utc)
        question.is_cat_eligible = False
        if user_id is not None:
            question.updated_by = user_id
        db.commit()
        db.refresh(question)
        return question

    def find_existing_texts(
        self, db: Session, skill_areas: Optional[Sequence[str]] = None
    ) -> Set[Tuple[str, str]]:
        query = db.query(QuestionBank.skill_area, QuestionBank.question_text).filter(
            QuestionBank.deleted_at.is_(None)
        )
        if skill_areas:
            enums = [e for e in (_to_skill_enum(s) for s in skill_areas) if e is not None]
            if enums:
                query = query.filter(QuestionBank.skill_area.in_(enums))
        rows = query.all()
        result: Set[Tuple[str, str]] = set()
        for skill, text_val in rows:
            s_key = (skill.value if hasattr(skill, "value") else str(skill or "")).strip().lower()
            norm_text = " ".join((text_val or "").strip().lower().split())
            if s_key and norm_text:
                result.add((s_key, norm_text))
        return result

    def get_cat_pool(
        self, db: Session, skill_area: str, exclude_ids: Optional[List[UUID]] = None
    ) -> List[QuestionBank]:
        skill_enum = _to_skill_enum(skill_area)
        query = db.query(QuestionBank).filter(
            QuestionBank.deleted_at.is_(None),
            QuestionBank.status == ContentStatus.ACTIVE,
            QuestionBank.skill_area == (skill_enum if skill_enum is not None else skill_area),
            QuestionBank.is_cat_eligible == True,
            QuestionBank.irt_calibrated == True,
        )

        if exclude_ids:
            query = query.filter(QuestionBank.id.notin_(exclude_ids))

        return query.all()

    def get_cat_pool_multi(
        self,
        db: Session,
        skills: Sequence[str],
        exclude_ids: Optional[List[UUID]] = None,
    ) -> Dict[str, List[QuestionBank]]:
        grouped: Dict[str, List[QuestionBank]] = {s: [] for s in skills}
        enums = [e for e in (_to_skill_enum(s) for s in skills) if e is not None]
        if not enums:
            return grouped

        query = db.query(QuestionBank).filter(
            QuestionBank.deleted_at.is_(None),
            QuestionBank.status == ContentStatus.ACTIVE,
            QuestionBank.skill_area.in_(enums),
            QuestionBank.is_cat_eligible == True,
            QuestionBank.irt_calibrated == True,
        )
        if exclude_ids:
            query = query.filter(QuestionBank.id.notin_(exclude_ids))

        for item in query.all():
            skill_key = (
                item.skill_area.value
                if hasattr(item.skill_area, "value")
                else str(item.skill_area)
            ).lower()
            grouped.setdefault(skill_key, []).append(item)
        return grouped

    def list_questions(
        self,
        db: Session,
        skill_area: Optional[str] = None,
        question_type: Optional[str] = None,
        calibrated: Optional[bool] = None,
        is_cat_eligible: Optional[bool] = None,
        has_audio: Optional[bool] = None,
        b_min: Optional[float] = None,
        b_max: Optional[float] = None,
        search: Optional[str] = None,
        sort_by: str = "created_at",
        sort_dir: str = "desc",
        page: int = 1,
        page_size: int = 20,
    ) -> Tuple[List[QuestionBank], int]:
        query = db.query(QuestionBank).filter(
            QuestionBank.deleted_at.is_(None),
            QuestionBank.status == ContentStatus.ACTIVE,
            QuestionBank.skill_area.in_(CAT_SKILL_ENUMS),
            QuestionBank.question_type.in_(CAT_QUESTION_TYPE_ENUMS),
        )

        if skill_area:
            skill_enum = _to_skill_enum(skill_area)
            query = query.filter(
                QuestionBank.skill_area == (skill_enum if skill_enum is not None else skill_area)
            )

        if question_type:
            qtype_enum = _to_qtype_enum(question_type)
            query = query.filter(
                QuestionBank.question_type == (qtype_enum if qtype_enum is not None else question_type)
            )

        if calibrated is not None:
            query = query.filter(QuestionBank.irt_calibrated == calibrated)

        if is_cat_eligible is not None:
            query = query.filter(QuestionBank.is_cat_eligible == is_cat_eligible)

        if has_audio is True:
            query = query.filter(
                QuestionBank.audio_url.isnot(None),
                QuestionBank.audio_url != "",
            )
        elif has_audio is False:
            query = query.filter(
                or_(
                    QuestionBank.audio_url.is_(None),
                    QuestionBank.audio_url == "",
                )
            )

        if b_min is not None:
            query = query.filter(QuestionBank.irt_difficulty >= b_min)

        if b_max is not None:
            query = query.filter(QuestionBank.irt_difficulty <= b_max)

        if search and search.strip():
            term = f"%{search.strip()}%"
            query = query.filter(
                or_(
                    QuestionBank.title.ilike(term),
                    QuestionBank.question_text.ilike(term),
                )
            )

        sort_col = SORT_COLUMN_MAP.get(sort_by, QuestionBank.created_at)
        order_expr = sort_col.asc() if str(sort_dir).lower() == "asc" else sort_col.desc()

        total = query.count()
        offset = (page - 1) * page_size
        items = (
            query.order_by(order_expr, QuestionBank.id.asc())
            .offset(offset)
            .limit(page_size)
            .all()
        )
        return items, total

    def update_irt(
        self,
        db: Session,
        question_id: UUID,
        a: float,
        b: float,
        c: float,
        calibrated: bool = True,
        is_cat_eligible: bool = True,
    ) -> Optional[QuestionBank]:
        question = (
            db.query(QuestionBank)
            .filter(QuestionBank.id == question_id, QuestionBank.deleted_at.is_(None))
            .first()
        )
        if not question:
            return None

        question.irt_discrimination = a
        question.irt_difficulty = b
        question.irt_guessing = c
        question.irt_calibrated = calibrated
        question.irt_calibrated_at = datetime.now(timezone.utc)
        question.is_cat_eligible = is_cat_eligible

        db.commit()
        db.refresh(question)
        return question

    def get_stats(self, db: Session) -> Dict[str, Any]:
        base_query = db.query(QuestionBank).filter(
            QuestionBank.deleted_at.is_(None),
            QuestionBank.status == ContentStatus.ACTIVE,
            QuestionBank.skill_area.in_(CAT_SKILL_ENUMS),
            QuestionBank.question_type.in_(CAT_QUESTION_TYPE_ENUMS),
        )

        total_questions = base_query.count()
        calibrated_count = base_query.filter(QuestionBank.irt_calibrated == True).count()
        cat_eligible_count = base_query.filter(QuestionBank.is_cat_eligible == True).count()

        by_skill: Dict[str, Dict[str, int]] = {}
        for skill_key, skill_enum in CAT_SKILL_AREAS:
            s_total = base_query.filter(QuestionBank.skill_area == skill_enum).count()
            s_cal = base_query.filter(
                QuestionBank.skill_area == skill_enum, QuestionBank.irt_calibrated == True
            ).count()
            by_skill[skill_key] = {"total": s_total, "calibrated": s_cal}

        avg_diff = (
            db.query(func.avg(QuestionBank.irt_difficulty))
            .filter(
                QuestionBank.deleted_at.is_(None),
                QuestionBank.status == ContentStatus.ACTIVE,
                QuestionBank.skill_area.in_(CAT_SKILL_ENUMS),
                QuestionBank.question_type.in_(CAT_QUESTION_TYPE_ENUMS),
                QuestionBank.irt_calibrated == True,
            )
            .scalar()
            or 0.0
        )

        avg_disc = (
            db.query(func.avg(QuestionBank.irt_discrimination))
            .filter(
                QuestionBank.deleted_at.is_(None),
                QuestionBank.status == ContentStatus.ACTIVE,
                QuestionBank.skill_area.in_(CAT_SKILL_ENUMS),
                QuestionBank.question_type.in_(CAT_QUESTION_TYPE_ENUMS),
                QuestionBank.irt_calibrated == True,
            )
            .scalar()
            or 1.0
        )

        # Compute 5 difficulty bins across active CAT-eligible items
        bin_counts = [0] * len(DIFFICULTY_BINS_SPEC)
        eligible_bs = (
            db.query(QuestionBank.irt_difficulty)
            .filter(
                QuestionBank.deleted_at.is_(None),
                QuestionBank.status == ContentStatus.ACTIVE,
                QuestionBank.skill_area.in_(CAT_SKILL_ENUMS),
                QuestionBank.question_type.in_(CAT_QUESTION_TYPE_ENUMS),
                QuestionBank.is_cat_eligible == True,
                QuestionBank.irt_calibrated == True,
            )
            .all()
        )
        for row in eligible_bs:
            val = row[0] if isinstance(row, (tuple, list)) else getattr(row, "irt_difficulty", row)
            if val is None:
                continue
            b = float(val)
            placed = False
            for idx, (_, lower, upper) in enumerate(DIFFICULTY_BINS_SPEC):
                is_last = idx == len(DIFFICULTY_BINS_SPEC) - 1
                if (lower <= b < upper) or (is_last and b >= lower):
                    bin_counts[idx] += 1
                    placed = True
                    break
            if not placed and b < DIFFICULTY_BINS_SPEC[0][1]:
                bin_counts[0] += 1

        difficulty_bins = [
            {
                "range_label": label,
                "lower": lower,
                "upper": upper,
                "count": bin_counts[idx],
            }
            for idx, (label, lower, upper) in enumerate(DIFFICULTY_BINS_SPEC)
        ]

        calibration_rate = (
            round(calibrated_count / total_questions, 4) if total_questions > 0 else 0.0
        )

        return {
            "total_questions": total_questions,
            "calibrated_count": calibrated_count,
            "cat_eligible_count": cat_eligible_count,
            "calibration_rate": calibration_rate,
            "reading": by_skill["reading"],
            "listening": by_skill["listening"],
            "grammar": by_skill["grammar"],
            "vocabulary": by_skill["vocabulary"],
            "by_skill": by_skill,
            "difficulty_bins": difficulty_bins,
            "avg_difficulty": round(float(avg_diff), 4),
            "avg_discrimination": round(float(avg_disc), 4),
        }
