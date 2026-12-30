"""
Dynamic Practice Generator Service.

Generates personal_practice Test + TestAttempt records that reuse 100% of the
canonical QuestionBank / ContentPassage rows and run inside the existing
TestTakerWrapper, SpeakingService, AI Grader, and TestResultPage pipeline.
"""
from __future__ import annotations

import random
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional, Set, Tuple
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session, selectinload

from app.core.exceptions import APIException
from app.models.pronunciation import PronunciationPhonemeMastery
from app.models.test import (
    AttemptStatus,
    ContentPassage,
    ContentScope,
    ContentStatus,
    DifficultyLevel,
    QuestionBank,
    QuestionGroup,
    QuestionType,
    SkillArea,
    Test,
    TestAttempt,
    TestQuestion,
    TestResponse,
    TestSection,
    TestSectionPart,
    TestStatus,
    TestType,
    TestVisibility,
)
from app.models.user import UserRole
from app.repositories.test_repository import STAFF_ROLES, test_repository
from app.schemas.test.content_bank import (
    PracticeGenerateRequest,
    PracticeGenerateResponse,
)
from app.services.test.content_bank_service import IELTS_ALLOWED_SCOPES
from app.services.test.difficulty_calibrator import calibrate_test

# Lightweight spelling heuristic to rank Speaking prompts containing a student's weak IPA phonemes
_PHONEME_PATTERNS: Dict[str, str] = {
    "θ": r"th",
    "ð": r"th",
    "ʃ": r"sh|tion|cial",
    "ʒ": r"sion|sure",
    "tʃ": r"ch|tch|ture",
    "dʒ": r"j|ge|gi|gy",
    "ŋ": r"ng|nk",
    "r": r"r",
    "l": r"l",
    "v": r"v",
    "w": r"w|wh",
    "z": r"z|ise|ize|se\b",
    "s": r"s|ce|ci",
    "p": r"p",
    "f": r"f|ph",
    "æ": r"[bcdfghjklmnpqrstvwxyz]a[bcdfghjklmnpqrstvwxyz]",
    "iː": r"ee|ea",
    "uː": r"oo|ue",
    "ɪ": r"\bi[bcdfghjklmnpqrstvwxyz]\b",
}


def _get_student_seen_question_ids(db: Session, student_id: UUID) -> Set[UUID]:
    rows = (
        db.query(TestResponse.question_id)
        .join(TestAttempt, TestAttempt.id == TestResponse.attempt_id)
        .filter(
            TestAttempt.student_id == student_id,
            TestAttempt.deleted_at.is_(None),
            TestAttempt.status != AttemptStatus.CANCELLED,
            TestResponse.deleted_at.is_(None),
        )
        .distinct()
        .all()
    )
    return {r[0] for r in rows}


def _get_student_weak_phonemes(db: Session, student_id: UUID, limit: int = 5) -> List[str]:
    rows = (
        db.query(PronunciationPhonemeMastery.phoneme)
        .filter(
            PronunciationPhonemeMastery.student_id == student_id,
            PronunciationPhonemeMastery.deleted_at.is_(None),
            PronunciationPhonemeMastery.total_attempts > 0,
            PronunciationPhonemeMastery.avg_score_7d < 75.0,
        )
        .order_by(
            PronunciationPhonemeMastery.avg_score_7d.asc().nullslast(),
            PronunciationPhonemeMastery.last_score.asc().nullslast(),
        )
        .limit(limit)
        .all()
    )
    return [r[0].strip("/[] ") for r in rows if r[0]]


def _score_text_for_phonemes(text: str, phonemes: List[str]) -> int:
    if not phonemes or not text:
        return 0
    low = text.lower()
    score = 0
    for ph in phonemes:
        pat = _PHONEME_PATTERNS.get(ph)
        if pat:
            score += len(re.findall(pat, low))
    return score


def _prioritize_pool(
    pool: List[QuestionBank],
    seen_ids: Set[UUID],
    unseen_only: bool,
    weak_phonemes: List[str],
) -> List[QuestionBank]:
    items = list(pool)
    random.shuffle(items)
    if weak_phonemes:
        items.sort(
            key=lambda q: (
                (1 if (unseen_only and q.id in seen_ids) else 0),
                -_score_text_for_phonemes(q.question_text, weak_phonemes),
            )
        )
    elif unseen_only:
        unseen = [q for q in items if q.id not in seen_ids]
        seen = [q for q in items if q.id in seen_ids]
        items = unseen + seen
    return items


def _tag_value(tags: object, key: str) -> Optional[str]:
    if isinstance(tags, dict):
        v = tags.get(key)
        return str(v).strip() if v is not None and str(v).strip() else None
    return None


def _increment_usage_counts(
    db: Session,
    question_ids: Set[UUID],
    passage_ids: Set[UUID],
) -> None:
    if question_ids:
        db.query(QuestionBank).filter(QuestionBank.id.in_(list(question_ids))).update(
            {QuestionBank.usage_count: func.coalesce(QuestionBank.usage_count, 0) + 1},
            synchronize_session=False,
        )
    if passage_ids:
        db.query(ContentPassage).filter(ContentPassage.id.in_(list(passage_ids))).update(
            {ContentPassage.usage_count: func.coalesce(ContentPassage.usage_count, 0) + 1},
            synchronize_session=False,
        )


def _attach_passage_groups_to_part(
    db: Session,
    test: Test,
    part: TestSectionPart,
    passage_id: UUID,
    global_order_start: int,
    user_id: UUID,
) -> Tuple[int, Set[UUID], Decimal]:
    """Reconstruct QuestionGroups + TestQuestion links for a bank ContentPassage."""
    qbs = (
        db.query(QuestionBank)
        .filter(
            QuestionBank.passage_id == passage_id,
            QuestionBank.deleted_at.is_(None),
            QuestionBank.status == ContentStatus.ACTIVE,
            QuestionBank.content_scope.in_(IELTS_ALLOWED_SCOPES),
        )
        .all()
    )
    if not qbs:
        raise APIException(
            status_code=400,
            code="EMPTY_SECTION_BUNDLE",
            message="Phần thi này chưa có câu hỏi hợp lệ trong kho.",
        )

    groups_map: Dict[int, dict] = {}
    for qb in qbs:
        meta = qb.extra_metadata if isinstance(qb.extra_metadata, dict) else {}
        g_order = int(meta.get("section_group_order") or 1)
        q_order = int(meta.get("section_question_order") or 1)
        if g_order not in groups_map:
            groups_map[g_order] = {
                "order_number": g_order,
                "name": str(meta.get("section_group_name") or f"Questions Group {g_order}"),
                "question_type": qb.question_type,
                "instructions": meta.get("section_group_instructions"),
                "image_url": meta.get("section_group_image_url"),
                "items": [],
            }
        groups_map[g_order]["items"].append((q_order, qb))

    global_order = global_order_start
    total_pts = Decimal("0.00")
    used_q_ids: Set[UUID] = set()

    for new_g_order, orig_g_order in enumerate(sorted(groups_map.keys()), start=1):
        gdata = groups_map[orig_g_order]
        grp = QuestionGroup(
            id=uuid4(),
            part_id=part.id,
            name=gdata["name"][:255],
            order_number=new_g_order,
            question_type=gdata["question_type"],
            instructions=gdata["instructions"],
            image_url=gdata["image_url"],
            created_by=user_id,
        )
        db.add(grp)
        db.flush()

        for local_idx, (_, qb) in enumerate(sorted(gdata["items"], key=lambda x: x[0]), start=1):
            pts = Decimal(str(qb.points or 1))
            db.add(
                TestQuestion(
                    id=uuid4(),
                    test_id=test.id,
                    group_id=grp.id,
                    question_id=qb.id,
                    order_number=global_order,
                    group_order_number=local_idx,
                    points=pts,
                    required=True,
                    created_by=user_id,
                )
            )
            global_order += 1
            total_pts += pts
            used_q_ids.add(qb.id)

    part.min_questions = len(used_q_ids)
    part.max_questions = len(used_q_ids)
    return global_order, used_q_ids, total_pts


class DynamicPracticeService:
    """Assembles personal_practice Tests reusing canonical bank items."""

    def generate_practice(
        self,
        db: Session,
        current_user: Any,
        req: PracticeGenerateRequest,
    ) -> PracticeGenerateResponse:
        user_id: UUID = current_user.id
        user_role: Optional[UserRole] = getattr(current_user, "role", None)

        if req.source_test_id is not None:
            return self._generate_from_source_test(db, current_user, req)

        if req.skill is None:
            raise APIException(
                status_code=400,
                code="MISSING_SKILL",
                message="Vui lòng chọn kỹ năng (skill) hoặc đề gốc (source_test_id).",
            )

        if req.skill == SkillArea.SPEAKING:
            return self._generate_speaking(db, user_id, req)
        if req.skill == SkillArea.WRITING:
            return self._generate_writing(db, user_id, req)
        if req.skill in (SkillArea.READING, SkillArea.LISTENING):
            return self._generate_objective_sections(db, user_id, req)

        raise APIException(
            status_code=400,
            code="UNSUPPORTED_SKILL",
            message=f"Chưa hỗ trợ tạo đề tự động cho kỹ năng {req.skill.value}.",
        )

    # ------------------------------------------------------------------
    # Path A: Subset extraction from an existing full test (TestDetailPage)
    # ------------------------------------------------------------------
    def _generate_from_source_test(
        self,
        db: Session,
        current_user: Any,
        req: PracticeGenerateRequest,
    ) -> PracticeGenerateResponse:
        if not req.selected_part_ids:
            raise APIException(
                status_code=400,
                code="NO_PARTS_SELECTED",
                message="Vui lòng chọn ít nhất 1 phần thi để luyện tập.",
            )

        source_test = (
            db.query(Test)
            .options(
                selectinload(Test.sections)
                .selectinload(TestSection.parts)
                .selectinload(TestSectionPart.question_groups)
                .selectinload(QuestionGroup.test_questions)
                .selectinload(TestQuestion.question),
            )
            .filter(Test.id == req.source_test_id, Test.deleted_at.is_(None))
            .first()
        )
        if not source_test:
            raise HTTPException(status_code=404, detail="Source test not found")

        test_repository.assert_student_can_access_test(db, source_test, current_user, for_start=False)

        selected_set = set(req.selected_part_ids)
        matched_sections: List[Tuple[TestSection, List[TestSectionPart]]] = []
        for sec in sorted(source_test.sections, key=lambda s: s.order_number):
            parts = [
                p
                for p in sorted(sec.parts, key=lambda x: x.order_number)
                if p.id in selected_set and p.deleted_at is None
            ]
            if parts:
                matched_sections.append((sec, parts))

        if not matched_sections:
            raise APIException(
                status_code=400,
                code="INVALID_SELECTED_PARTS",
                message="Không tìm thấy phần thi hợp lệ trong đề gốc.",
            )

        found_ids = {p.id for _, plist in matched_sections for p in plist}
        if found_ids != selected_set:
            raise APIException(
                status_code=400,
                code="INVALID_SELECTED_PARTS",
                message="Một số phần thi đã chọn không thuộc về đề gốc này.",
            )

        user_id: UUID = current_user.id
        primary_skill = matched_sections[0][0].skill_area
        part_names = ", ".join(p.name for _, plist in matched_sections for p in plist)
        if len(part_names) > 90:
            part_names = f"{len(found_ids)} phần thi"

        test = Test(
            id=uuid4(),
            title=f"{source_test.title} — Luyện tập ({part_names})"[:255],
            description=f"Bài luyện tập cá nhân trích xuất từ đề {source_test.title}.",
            instructions=source_test.instructions,
            total_points=Decimal("0.00"),
            time_limit_minutes=req.custom_time_limit_minutes,
            passing_score=Decimal("60.00"),
            max_attempts=1,
            show_results_immediately=True,
            ai_grading_enabled=bool(
                source_test.ai_grading_enabled
                or primary_skill in (SkillArea.SPEAKING, SkillArea.WRITING)
            ),
            status=TestStatus.PUBLISHED,
            visibility=TestVisibility.PERSONAL_PRACTICE,
            owner_student_id=user_id,
            test_type=TestType.PRACTICE,
            created_by=user_id,
        )
        db.add(test)
        db.flush()

        global_order = 1
        total_pts = Decimal("0.00")
        used_q_ids: Set[UUID] = set()
        used_p_ids: Set[UUID] = set()

        for new_s_order, (src_sec, parts) in enumerate(matched_sections, start=1):
            new_sec = TestSection(
                id=uuid4(),
                test_id=test.id,
                name=src_sec.name,
                skill_area=src_sec.skill_area,
                order_number=new_s_order,
                time_limit_minutes=req.custom_time_limit_minutes,
                instructions=src_sec.instructions,
                created_by=user_id,
            )
            db.add(new_sec)
            db.flush()

            for new_p_order, src_part in enumerate(parts, start=1):
                if src_part.passage_id:
                    used_p_ids.add(src_part.passage_id)
                new_part = TestSectionPart(
                    id=uuid4(),
                    test_section_id=new_sec.id,
                    name=src_part.name,
                    order_number=new_p_order,
                    passage_id=src_part.passage_id,
                    instructions=src_part.instructions,
                    audio_url=src_part.audio_url,
                    image_url=src_part.image_url,
                    min_questions=src_part.min_questions,
                    max_questions=src_part.max_questions,
                    created_by=user_id,
                )
                db.add(new_part)
                db.flush()

                for new_g_order, src_grp in enumerate(
                    [g for g in sorted(src_part.question_groups, key=lambda g: g.order_number) if g.deleted_at is None],
                    start=1,
                ):
                    new_grp = QuestionGroup(
                        id=uuid4(),
                        part_id=new_part.id,
                        name=src_grp.name,
                        order_number=new_g_order,
                        question_type=src_grp.question_type,
                        instructions=src_grp.instructions,
                        image_url=src_grp.image_url,
                        created_by=user_id,
                    )
                    db.add(new_grp)
                    db.flush()

                    for local_order, src_tq in enumerate(
                        [
                            tq for tq in sorted(src_grp.test_questions, key=lambda tq: tq.group_order_number)
                            if tq.deleted_at is None and tq.question is not None and tq.question.deleted_at is None
                        ],
                        start=1,
                    ):
                        if src_tq.question_id in used_q_ids:
                            continue
                        pts = Decimal(str(src_tq.points or 1))
                        db.add(
                            TestQuestion(
                                id=uuid4(),
                                test_id=test.id,
                                group_id=new_grp.id,
                                question_id=src_tq.question_id,
                                order_number=global_order,
                                group_order_number=local_order,
                                points=pts,
                                required=src_tq.required,
                                created_by=user_id,
                            )
                        )
                        global_order += 1
                        total_pts += pts
                        used_q_ids.add(src_tq.question_id)

        if not used_q_ids:
            db.rollback()
            raise APIException(
                status_code=400,
                code="NO_QUESTIONS_IN_PARTS",
                message="Các phần thi đã chọn không có câu hỏi nào.",
            )

        test.total_points = total_pts
        return self._finalize_and_start(
            db=db,
            test=test,
            user_id=user_id,
            skill=primary_skill.value,
            mode="section_subset",
            total_questions=len(used_q_ids),
            used_q_ids=used_q_ids,
            used_p_ids=used_p_ids,
            ignore_title_series_hint=True,
        )

    # ------------------------------------------------------------------
    # Path B1: Speaking Dynamic Practice
    # ------------------------------------------------------------------
    def _generate_speaking(
        self,
        db: Session,
        user_id: UUID,
        req: PracticeGenerateRequest,
    ) -> PracticeGenerateResponse:
        mode = (req.mode or "full_1_2_3").strip().lower()
        valid_modes = {
            "only_part_1",
            "only_part_2",
            "only_part_3",
            "part_1_2",
            "part_2_3",
            "full_1_2_3",
        }
        if mode not in valid_modes:
            raise APIException(
                status_code=400,
                code="INVALID_SPEAKING_MODE",
                message=f"Chế độ Speaking không hợp lệ: {mode}.",
            )

        seen_ids = _get_student_seen_question_ids(db, user_id) if req.unseen_only else set()
        weak_phonemes = _get_student_weak_phonemes(db, user_id) if req.focus_weak_phonemes else []

        base_q = db.query(QuestionBank).filter(
            QuestionBank.deleted_at.is_(None),
            QuestionBank.status == ContentStatus.ACTIVE,
            QuestionBank.skill_area == SkillArea.SPEAKING,
            QuestionBank.content_scope.in_(IELTS_ALLOWED_SCOPES),
        )
        all_speaking = base_q.all()
        p1_pool = [q for q in all_speaking if q.question_type == QuestionType.SPEAKING_PART_1]
        p2_pool = [q for q in all_speaking if q.question_type == QuestionType.SPEAKING_PART_2]
        p3_pool = [q for q in all_speaking if q.question_type == QuestionType.SPEAKING_PART_3]

        if req.source:
            src_low = req.source.strip().lower()
            p1_pool = [q for q in p1_pool if src_low in (_tag_value(q.tags, "source") or "").lower()] or p1_pool
            p2_pool = [q for q in p2_pool if src_low in (_tag_value(q.tags, "source") or "").lower()] or p2_pool
            p3_pool = [q for q in p3_pool if src_low in (_tag_value(q.tags, "source") or "").lower()] or p3_pool

        selected_p1_groups: List[Tuple[str, List[QuestionBank]]] = []
        selected_p2: Optional[QuestionBank] = None
        selected_p3: List[QuestionBank] = []

        # Pick Part 1 topics
        if mode in ("only_part_1", "part_1_2", "full_1_2_3"):
            topic_map: Dict[str, List[QuestionBank]] = defaultdict(list)
            for q in p1_pool:
                topic_map[_tag_value(q.tags, "topic") or "general"].append(q)

            if req.topics:
                wanted_low = {t.strip().lower() for t in req.topics if t.strip()}
                chosen_topics = [t for t in topic_map.keys() if t.lower() in wanted_low]
                if not chosen_topics:
                    raise APIException(
                        status_code=404,
                        code="TOPICS_NOT_FOUND",
                        message="Không tìm thấy chủ đề Part 1 phù hợp trong kho.",
                    )
            else:
                all_topics = list(topic_map.keys())
                random.shuffle(all_topics)
                if weak_phonemes:
                    all_topics.sort(
                        key=lambda t: -max(
                            _score_text_for_phonemes(q.question_text, weak_phonemes)
                            for q in topic_map[t]
                        )
                    )
                chosen_topics = all_topics[: req.part1_topic_count]

            for tname in chosen_topics:
                ordered_qs = _prioritize_pool(topic_map[tname], seen_ids, req.unseen_only, weak_phonemes)
                selected_p1_groups.append((tname, ordered_qs[: req.questions_per_p1_topic]))

        # Pick Part 2 cue card
        if mode in ("only_part_2", "part_1_2", "part_2_3", "full_1_2_3"):
            if req.cue_card_ids:
                candidate_p2 = [q for q in p2_pool if q.id in set(req.cue_card_ids)]
            else:
                candidate_p2 = list(p2_pool)
                if req.part2_category:
                    cat_low = req.part2_category.strip().lower()
                    cat_filtered = [
                        q for q in candidate_p2 if (_tag_value(q.tags, "topic") or "").lower() == cat_low
                    ]
                    if cat_filtered:
                        candidate_p2 = cat_filtered
                if req.topics and not req.part2_category:
                    t_low = {t.strip().lower() for t in req.topics if t.strip()}
                    t_filtered = [
                        q for q in candidate_p2 if (_tag_value(q.tags, "topic") or "").lower() in t_low
                    ]
                    if t_filtered:
                        candidate_p2 = t_filtered

            if not candidate_p2:
                raise APIException(
                    status_code=404,
                    code="NO_CUE_CARD_FOUND",
                    message="Không tìm thấy Cue Card Part 2 phù hợp trong kho.",
                )

            # For modes needing Part 3, prefer Part 2 cards that have linked Part 3 questions
            if mode in ("part_2_3", "full_1_2_3"):
                p2_with_p3_ids = {q.parent_question_id for q in p3_pool if q.parent_question_id is not None}
                linked_p2 = [q for q in candidate_p2 if q.id in p2_with_p3_ids]
                if linked_p2:
                    candidate_p2 = linked_p2

            selected_p2 = _prioritize_pool(candidate_p2, seen_ids, req.unseen_only, weak_phonemes)[0]

        # Pick Part 3 (strictly linked to selected_p2 via parent_question_id when present)
        if mode in ("part_2_3", "full_1_2_3") and selected_p2 is not None:
            linked_p3 = [q for q in p3_pool if q.parent_question_id == selected_p2.id]
            ordered_p3 = _prioritize_pool(linked_p3, seen_ids, req.unseen_only, weak_phonemes)
            selected_p3 = ordered_p3[: req.part3_count]
            if not selected_p3:
                raise APIException(
                    status_code=404,
                    code="NO_LINKED_PART3",
                    message="Cue Card này chưa có câu hỏi Part 3 liên kết.",
                )
        elif mode == "only_part_3":
            candidate_p3 = list(p3_pool)
            if req.part2_category:
                cat_low = req.part2_category.strip().lower()
                filtered = [q for q in candidate_p3 if (_tag_value(q.tags, "topic") or "").lower() == cat_low]
                if filtered:
                    candidate_p3 = filtered
            if not candidate_p3:
                raise APIException(
                    status_code=404,
                    code="NO_PART3_QUESTIONS",
                    message="Không tìm thấy câu hỏi Speaking Part 3 phù hợp.",
                )
            selected_p3 = _prioritize_pool(candidate_p3, seen_ids, req.unseen_only, weak_phonemes)[
                : req.part3_count
            ]

        # Determine realistic default time & point allocation (total = 9.00)
        default_times = {
            "only_part_1": 6,
            "only_part_2": 4,
            "only_part_3": 8,
            "part_1_2": 10,
            "part_2_3": 10,
            "full_1_2_3": 15,
        }
        time_limit = (
            req.custom_time_limit_minutes
            if req.custom_time_limit_minutes is not None
            else default_times[mode]
        )
        mode_labels = {
            "only_part_1": "Part 1",
            "only_part_2": "Part 2",
            "only_part_3": "Part 3",
            "part_1_2": "Part 1 + 2",
            "part_2_3": "Part 2 + 3",
            "full_1_2_3": "Full (Part 1 + 2 + 3)",
        }

        now_label = datetime.now(timezone.utc).strftime("%d/%m %H:%M")
        test = Test(
            id=uuid4(),
            title=f"Luyện tập Speaking {mode_labels[mode]} ({now_label})"[:255],
            description="Phiên luyện nói cá nhân được tạo tự động từ kho câu hỏi IELTS Speaking.",
            instructions="Ghi âm trực tiếp câu trả lời cho từng câu hỏi và nộp để AI chấm điểm + phân tích phát âm IPA.",
            total_points=Decimal("9.00"),
            time_limit_minutes=time_limit,
            passing_score=Decimal("60.00"),
            max_attempts=1,
            show_results_immediately=True,
            ai_grading_enabled=True,
            status=TestStatus.PUBLISHED,
            visibility=TestVisibility.PERSONAL_PRACTICE,
            owner_student_id=user_id,
            test_type=TestType.PRACTICE,
            created_by=user_id,
        )
        db.add(test)
        db.flush()

        sec = TestSection(
            id=uuid4(),
            test_id=test.id,
            name="Speaking Section",
            skill_area=SkillArea.SPEAKING,
            order_number=1,
            time_limit_minutes=time_limit,
            instructions=test.instructions,
            created_by=user_id,
        )
        db.add(sec)
        db.flush()

        part_budgets: Dict[str, Decimal] = {}
        if mode == "only_part_1":
            part_budgets = {"p1": Decimal("9.00")}
        elif mode == "only_part_2":
            part_budgets = {"p2": Decimal("9.00")}
        elif mode == "only_part_3":
            part_budgets = {"p3": Decimal("9.00")}
        elif mode == "part_1_2":
            part_budgets = {"p1": Decimal("4.50"), "p2": Decimal("4.50")}
        elif mode == "part_2_3":
            part_budgets = {"p2": Decimal("4.50"), "p3": Decimal("4.50")}
        else:
            part_budgets = {"p1": Decimal("3.00"), "p2": Decimal("3.00"), "p3": Decimal("3.00")}

        global_order = 1
        part_order = 1
        used_q_ids: Set[UUID] = set()
        total_pts_accum = Decimal("0.00")

        if selected_p1_groups:
            p1_all_raw = [q for _, qs in selected_p1_groups for q in qs]
            p1_unique_count = len({q.id for q in p1_all_raw})
            budget_p1 = part_budgets["p1"]
            base_p1 = (budget_p1 / Decimal(p1_unique_count)).quantize(Decimal("0.01"))
            p1_part = TestSectionPart(
                id=uuid4(),
                test_section_id=sec.id,
                name="Part 1: Introduction & Interview",
                order_number=part_order,
                instructions=(
                    f"Topics: {', '.join(t for t, _ in selected_p1_groups)}. "
                    "Answer naturally in 2-3 sentences."
                ),
                min_questions=p1_unique_count,
                max_questions=p1_unique_count,
                created_by=user_id,
            )
            db.add(p1_part)
            db.flush()
            part_order += 1

            p1_assigned = 0
            p1_sum = Decimal("0.00")
            for g_idx, (tname, qs) in enumerate(selected_p1_groups, start=1):
                grp = QuestionGroup(
                    id=uuid4(),
                    part_id=p1_part.id,
                    name=f"Topic: {tname}"[:255],
                    order_number=g_idx,
                    question_type=QuestionType.SPEAKING_PART_1,
                    instructions=f"Answer the interviewer's questions about {tname}.",
                    created_by=user_id,
                )
                db.add(grp)
                db.flush()
                for local_idx, qb in enumerate(qs, start=1):
                    if qb.id in used_q_ids:
                        continue
                    p1_assigned += 1
                    pts = (budget_p1 - p1_sum) if p1_assigned == p1_unique_count else base_p1
                    p1_sum += pts
                    db.add(
                        TestQuestion(
                            id=uuid4(),
                            test_id=test.id,
                            group_id=grp.id,
                            question_id=qb.id,
                            order_number=global_order,
                            group_order_number=local_idx,
                            points=pts,
                            required=True,
                            created_by=user_id,
                        )
                    )
                    global_order += 1
                    total_pts_accum += pts
                    used_q_ids.add(qb.id)

        if selected_p2 is not None:
            p2_pts = part_budgets["p2"]
            p2_cat = _tag_value(selected_p2.tags, "topic") or "Cue Card"
            p2_part = TestSectionPart(
                id=uuid4(),
                test_section_id=sec.id,
                name=f"Part 2: Cue Card — {p2_cat}"[:255],
                order_number=part_order,
                instructions="You have 1 minute to prepare notes and up to 2 minutes to speak.",
                min_questions=1,
                max_questions=1,
                created_by=user_id,
            )
            db.add(p2_part)
            db.flush()
            part_order += 1

            grp = QuestionGroup(
                id=uuid4(),
                part_id=p2_part.id,
                name="Part 2 Cue Card",
                order_number=1,
                question_type=QuestionType.SPEAKING_PART_2,
                instructions="Read the cue card carefully and cover all bullet points.",
                created_by=user_id,
            )
            db.add(grp)
            db.flush()
            db.add(
                TestQuestion(
                    id=uuid4(),
                    test_id=test.id,
                    group_id=grp.id,
                    question_id=selected_p2.id,
                    order_number=global_order,
                    group_order_number=1,
                    points=p2_pts,
                    required=True,
                    created_by=user_id,
                )
            )
            global_order += 1
            total_pts_accum += p2_pts
            used_q_ids.add(selected_p2.id)

        if selected_p3:
            p3_unique = [q for q in selected_p3 if q.id not in used_q_ids]
            budget_p3 = part_budgets["p3"]
            base_p3 = (budget_p3 / Decimal(len(p3_unique))).quantize(Decimal("0.01"))
            p3_part = TestSectionPart(
                id=uuid4(),
                test_section_id=sec.id,
                name="Part 3: Two-way Discussion",
                order_number=part_order,
                instructions="Discuss the broader questions in depth with reasoned arguments.",
                min_questions=len(p3_unique),
                max_questions=len(p3_unique),
                created_by=user_id,
            )
            db.add(p3_part)
            db.flush()

            grp = QuestionGroup(
                id=uuid4(),
                part_id=p3_part.id,
                name="Part 3 Discussion",
                order_number=1,
                question_type=QuestionType.SPEAKING_PART_3,
                instructions="Develop extended answers with reasons and examples.",
                created_by=user_id,
            )
            db.add(grp)
            db.flush()
            p3_sum = Decimal("0.00")
            for local_idx, qb in enumerate(p3_unique, start=1):
                pts = (budget_p3 - p3_sum) if local_idx == len(p3_unique) else base_p3
                p3_sum += pts
                db.add(
                    TestQuestion(
                        id=uuid4(),
                        test_id=test.id,
                        group_id=grp.id,
                        question_id=qb.id,
                        order_number=global_order,
                        group_order_number=local_idx,
                        points=pts,
                        required=True,
                        created_by=user_id,
                    )
                )
                global_order += 1
                total_pts_accum += pts
                used_q_ids.add(qb.id)

        test.total_points = total_pts_accum
        return self._finalize_and_start(
            db=db,
            test=test,
            user_id=user_id,
            skill=SkillArea.SPEAKING.value,
            mode=mode,
            total_questions=len(used_q_ids),
            used_q_ids=used_q_ids,
            used_p_ids=set(),
        )

    # ------------------------------------------------------------------
    # Path B2: Writing Dynamic Practice
    # ------------------------------------------------------------------
    def _generate_writing(
        self,
        db: Session,
        user_id: UUID,
        req: PracticeGenerateRequest,
    ) -> PracticeGenerateResponse:
        mode = (req.mode or "full_writing").strip().lower()
        if mode not in ("task_1", "task_2", "full_writing"):
            raise APIException(
                status_code=400,
                code="INVALID_WRITING_MODE",
                message=f"Chế độ Writing không hợp lệ: {mode}.",
            )

        seen_ids = _get_student_seen_question_ids(db, user_id) if req.unseen_only else set()
        rows = (
            db.query(QuestionBank)
            .filter(
                QuestionBank.deleted_at.is_(None),
                QuestionBank.status == ContentStatus.ACTIVE,
                QuestionBank.skill_area == SkillArea.WRITING,
                QuestionBank.content_scope.in_(IELTS_ALLOWED_SCOPES),
            )
            .all()
        )
        t1_pool_all = [q for q in rows if q.question_type == QuestionType.WRITING_TASK_1]
        t1_with_img = [q for q in t1_pool_all if (q.image_url or "").strip()]
        t1_pool = t1_with_img if t1_with_img else t1_pool_all
        t2_pool = [q for q in rows if q.question_type == QuestionType.WRITING_TASK_2]

        if req.difficulty is not None:
            t1_d = [q for q in t1_pool if q.difficulty_level == req.difficulty]
            t2_d = [q for q in t2_pool if q.difficulty_level == req.difficulty]
            if t1_d:
                t1_pool = t1_d
            if t2_d:
                t2_pool = t2_d
        if req.chart_type:
            ct_low = req.chart_type.strip().lower()
            t1_f = [q for q in t1_pool if (_tag_value(q.tags, "chart_type") or "").lower() == ct_low]
            if t1_f:
                t1_pool = t1_f
        if req.essay_type:
            et_low = req.essay_type.strip().lower()
            t2_f = [q for q in t2_pool if (_tag_value(q.tags, "essay_type") or "").lower() == et_low]
            if t2_f:
                t2_pool = t2_f
        if req.topics:
            t_low = {t.strip().lower() for t in req.topics if t.strip()}
            t1_t = [q for q in t1_pool if any(x in (_tag_value(q.tags, "topic") or "").lower() for x in t_low)]
            t2_t = [q for q in t2_pool if any(x in (_tag_value(q.tags, "topic") or "").lower() for x in t_low)]
            if t1_t:
                t1_pool = t1_t
            if t2_t:
                t2_pool = t2_t

        selected_tasks: List[Tuple[QuestionBank, Decimal, str]] = []
        if req.writing_question_ids:
            id_set = set(req.writing_question_ids)
            explicit = [q for q in rows if q.id in id_set]
            if len(explicit) != len(id_set):
                raise APIException(
                    status_code=400,
                    code="INVALID_WRITING_IDS",
                    message="Một số ID câu hỏi Writing không hợp lệ hoặc không thuộc kho IELTS.",
                )
            for q in sorted(explicit, key=lambda x: 1 if x.question_type == QuestionType.WRITING_TASK_1 else 2):
                pts = Decimal("3.00") if q.question_type == QuestionType.WRITING_TASK_1 else Decimal("6.00")
                label = "Task 1" if q.question_type == QuestionType.WRITING_TASK_1 else "Task 2"
                selected_tasks.append((q, pts, label))
        else:
            if mode in ("task_1", "full_writing") and t1_pool:
                pick1 = _prioritize_pool(t1_pool, seen_ids, req.unseen_only, [])[0]
                selected_tasks.append((pick1, Decimal("3.00"), "Task 1"))
            if mode in ("task_2", "full_writing") and t2_pool:
                pick2 = _prioritize_pool(t2_pool, seen_ids, req.unseen_only, [])[0]
                selected_tasks.append((pick2, Decimal("6.00"), "Task 2"))

        if not selected_tasks:
            raise APIException(
                status_code=404,
                code="NO_WRITING_PROMPTS",
                message="Không tìm thấy đề Writing phù hợp trong kho.",
            )

        default_time = 20 if mode == "task_1" else (40 if mode == "task_2" else 60)
        time_limit = (
            req.custom_time_limit_minutes
            if req.custom_time_limit_minutes is not None
            else default_time
        )
        now_label = datetime.now(timezone.utc).strftime("%d/%m %H:%M")
        total_pts = sum(pts for _, pts, _ in selected_tasks)

        test = Test(
            id=uuid4(),
            title=f"Luyện tập Writing {mode.replace('_', ' ').title()} ({now_label})"[:255],
            description="Đề luyện viết cá nhân được tạo tự động từ kho IELTS Writing.",
            instructions="Hoàn thành bài viết đúng số từ tối thiểu và nộp để AI chấm theo 4 tiêu chí Cambridge.",
            total_points=total_pts,
            time_limit_minutes=time_limit,
            passing_score=Decimal("60.00"),
            max_attempts=1,
            show_results_immediately=True,
            ai_grading_enabled=True,
            status=TestStatus.PUBLISHED,
            visibility=TestVisibility.PERSONAL_PRACTICE,
            owner_student_id=user_id,
            test_type=TestType.PRACTICE,
            created_by=user_id,
        )
        db.add(test)
        db.flush()

        sec = TestSection(
            id=uuid4(),
            test_id=test.id,
            name="Writing Section",
            skill_area=SkillArea.WRITING,
            order_number=1,
            time_limit_minutes=time_limit,
            instructions=test.instructions,
            created_by=user_id,
        )
        db.add(sec)
        db.flush()

        used_q_ids: Set[UUID] = set()
        for idx, (qb, pts, label) in enumerate(selected_tasks, start=1):
            # WritingSectionView reads image from currentPart.imageUrl or passage.imageUrl
            part = TestSectionPart(
                id=uuid4(),
                test_section_id=sec.id,
                name=f"{label}: {qb.title[:80]}"[:255],
                order_number=idx,
                instructions=qb.question_text,
                image_url=qb.image_url,
                min_questions=1,
                max_questions=1,
                created_by=user_id,
            )
            db.add(part)
            db.flush()

            grp = QuestionGroup(
                id=uuid4(),
                part_id=part.id,
                name=f"{label} Prompt",
                order_number=1,
                question_type=qb.question_type,
                instructions=(
                    "Write at least 150 words."
                    if qb.question_type == QuestionType.WRITING_TASK_1
                    else "Write at least 250 words."
                ),
                image_url=qb.image_url,
                created_by=user_id,
            )
            db.add(grp)
            db.flush()

            db.add(
                TestQuestion(
                    id=uuid4(),
                    test_id=test.id,
                    group_id=grp.id,
                    question_id=qb.id,
                    order_number=idx,
                    group_order_number=1,
                    points=pts,
                    required=True,
                    created_by=user_id,
                )
            )
            used_q_ids.add(qb.id)

        return self._finalize_and_start(
            db=db,
            test=test,
            user_id=user_id,
            skill=SkillArea.WRITING.value,
            mode=mode,
            total_questions=len(used_q_ids),
            used_q_ids=used_q_ids,
            used_p_ids=set(),
        )

    # ------------------------------------------------------------------
    # Path B3: Reading / Listening Section Bundles (single_part / full_mock)
    # ------------------------------------------------------------------
    def _generate_objective_sections(
        self,
        db: Session,
        user_id: UUID,
        req: PracticeGenerateRequest,
    ) -> PracticeGenerateResponse:
        skill = req.skill
        assert skill in (SkillArea.READING, SkillArea.LISTENING)
        mode = (req.mode or ("single_part" if (req.passage_ids or req.part_number) else "full_mock")).strip().lower()
        if mode not in ("single_part", "full_mock"):
            raise APIException(
                status_code=400,
                code="INVALID_SECTION_MODE",
                message=f"Chế độ {skill.value} không hợp lệ: {mode}.",
            )

        all_passages = (
            db.query(ContentPassage)
            .filter(
                ContentPassage.deleted_at.is_(None),
                ContentPassage.status == ContentStatus.ACTIVE,
                ContentPassage.is_bank_item.is_(True),
            )
            .all()
        )
        skill_passages = [
            p
            for p in all_passages
            if isinstance(p.tags, dict) and (p.tags.get("skill") or "").lower() == skill.value
        ]

        attempted_passages: Set[UUID] = set()
        if req.unseen_only:
            rows = (
                db.query(QuestionBank.passage_id)
                .join(TestResponse, TestResponse.question_id == QuestionBank.id)
                .join(TestAttempt, TestAttempt.id == TestResponse.attempt_id)
                .filter(
                    TestAttempt.student_id == user_id,
                    TestAttempt.deleted_at.is_(None),
                    TestAttempt.status != AttemptStatus.CANCELLED,
                    TestResponse.deleted_at.is_(None),
                    QuestionBank.passage_id.is_not(None),
                )
                .distinct()
                .all()
            )
            attempted_passages = {r[0] for r in rows if r[0] is not None}

        chosen_passages: List[ContentPassage] = []
        if req.passage_ids:
            id_set = set(req.passage_ids)
            chosen_passages = [p for p in skill_passages if p.id in id_set]
            if len(chosen_passages) != len(id_set):
                raise APIException(
                    status_code=400,
                    code="INVALID_PASSAGE_IDS",
                    message="Một số phần thi (passage_ids) không tồn tại hoặc không thuộc kỹ năng đã chọn.",
                )
            chosen_passages.sort(key=lambda p: int((p.tags or {}).get("part_number") or 1))
        elif mode == "single_part":
            pool = list(skill_passages)
            if req.part_number is not None:
                pool = [p for p in pool if int((p.tags or {}).get("part_number") or 1) == req.part_number]
            if req.difficulty is not None:
                d_pool = [p for p in pool if p.difficulty_level == req.difficulty]
                if d_pool:
                    pool = d_pool
            if req.question_types:
                wt = {qt.strip().lower() for qt in req.question_types if qt.strip()}
                q_pool = [p for p in pool if wt & {str(x).lower() for x in ((p.tags or {}).get("question_types") or [])}]
                if q_pool:
                    pool = q_pool
            if req.source:
                src_low = req.source.strip().lower()
                s_pool = [p for p in pool if src_low in str((p.tags or {}).get("source") or "").lower()]
                if s_pool:
                    pool = s_pool
            if not pool:
                raise APIException(
                    status_code=404,
                    code="NO_SECTION_FOUND",
                    message="Không tìm thấy phần thi phù hợp trong kho.",
                )
            random.shuffle(pool)
            pool.sort(key=lambda p: 1 if (req.unseen_only and p.id in attempted_passages) else 0)
            chosen_passages = [pool[0]]
        else:
            # full_mock: 3 passages for Reading, 4 parts for Listening
            expected_parts = (1, 2, 3) if skill == SkillArea.READING else (1, 2, 3, 4)
            for pnum in expected_parts:
                p_pool = [p for p in skill_passages if int((p.tags or {}).get("part_number") or 1) == pnum]
                if not p_pool:
                    continue
                random.shuffle(p_pool)
                p_pool.sort(key=lambda p: 1 if (req.unseen_only and p.id in attempted_passages) else 0)
                chosen_passages.append(p_pool[0])

        if not chosen_passages:
            raise APIException(
                status_code=404,
                code="NO_SECTION_FOUND",
                message="Không đủ phần thi trong kho để tạo đề.",
            )

        default_time = (
            (20 if skill == SkillArea.READING else 10) * len(chosen_passages)
            if mode == "single_part"
            else (60 if skill == SkillArea.READING else 40)
        )
        time_limit = (
            req.custom_time_limit_minutes
            if req.custom_time_limit_minutes is not None
            else default_time
        )
        now_label = datetime.now(timezone.utc).strftime("%d/%m %H:%M")
        label = (
            chosen_passages[0].title[:60]
            if len(chosen_passages) == 1
            else f"{mode.replace('_', ' ').title()} ({len(chosen_passages)} parts)"
        )

        test = Test(
            id=uuid4(),
            title=f"Luyện tập {skill.value.title()} — {label} ({now_label})"[:255],
            description=f"Bài luyện tập {skill.value.title()} được tạo từ kho Section Bundles.",
            instructions=f"Hoàn thành các câu hỏi {skill.value.title()} dưới đây.",
            total_points=Decimal("0.00"),
            time_limit_minutes=time_limit,
            passing_score=Decimal("60.00"),
            max_attempts=1,
            show_results_immediately=True,
            ai_grading_enabled=False,
            status=TestStatus.PUBLISHED,
            visibility=TestVisibility.PERSONAL_PRACTICE,
            owner_student_id=user_id,
            test_type=TestType.PRACTICE,
            created_by=user_id,
        )
        db.add(test)
        db.flush()

        sec = TestSection(
            id=uuid4(),
            test_id=test.id,
            name=f"{skill.value.title()} Section",
            skill_area=skill,
            order_number=1,
            time_limit_minutes=time_limit,
            instructions=test.instructions,
            created_by=user_id,
        )
        db.add(sec)
        db.flush()

        global_order = 1
        total_pts = Decimal("0.00")
        used_q_ids: Set[UUID] = set()
        used_p_ids: Set[UUID] = set()

        for p_idx, passage in enumerate(chosen_passages, start=1):
            part = TestSectionPart(
                id=uuid4(),
                test_section_id=sec.id,
                name=passage.title[:255],
                order_number=p_idx,
                passage_id=passage.id,
                audio_url=passage.audio_url,
                image_url=passage.image_url,
                instructions=(
                    "Read the passage carefully and answer the questions."
                    if skill == SkillArea.READING
                    else "Listen carefully to the recording and answer the questions."
                ),
                created_by=user_id,
            )
            db.add(part)
            db.flush()

            global_order, part_q_ids, part_pts = _attach_passage_groups_to_part(
                db=db,
                test=test,
                part=part,
                passage_id=passage.id,
                global_order_start=global_order,
                user_id=user_id,
            )
            used_q_ids.update(part_q_ids)
            used_p_ids.add(passage.id)
            total_pts += part_pts

        test.total_points = total_pts
        return self._finalize_and_start(
            db=db,
            test=test,
            user_id=user_id,
            skill=skill.value,
            mode=mode,
            total_questions=len(used_q_ids),
            used_q_ids=used_q_ids,
            used_p_ids=used_p_ids,
            ignore_title_series_hint=True,
        )

    def _finalize_and_start(
        self,
        *,
        db: Session,
        test: Test,
        user_id: UUID,
        skill: str,
        mode: str,
        total_questions: int,
        used_q_ids: Set[UUID],
        used_p_ids: Set[UUID],
        ignore_title_series_hint: bool = False,
    ) -> PracticeGenerateResponse:
        db.flush()
        diff, bmin, bmax = calibrate_test(test, db, ignore_title_series_hint=ignore_title_series_hint)
        test.difficulty_level = diff
        test.target_band_min = bmin
        test.target_band_max = bmax

        _increment_usage_counts(db, used_q_ids, used_p_ids)

        attempt = TestAttempt(
            id=uuid4(),
            test_id=test.id,
            student_id=user_id,
            attempt_number=1,
            started_at=datetime.now(timezone.utc),
            status=AttemptStatus.IN_PROGRESS,
        )
        db.add(attempt)
        db.commit()

        return PracticeGenerateResponse(
            test_id=test.id,
            attempt_id=attempt.id,
            title=test.title,
            skill=skill,
            mode=mode,
            total_questions=total_questions,
            time_limit_minutes=test.time_limit_minutes,
            difficulty_level=diff.value if diff else None,
            target_band_min=float(bmin) if bmin is not None else None,
            target_band_max=float(bmax) if bmax is not None else None,
            redirect_url=f"/student/tests/{test.id}/take/{attempt.id}",
        )

    def cleanup_abandoned_personal_practices(self, db: Session, older_than_days: int = 7) -> int:
        """Soft-delete abandoned personal_practice tests with no submitted/graded attempts."""
        cutoff = datetime.now(timezone.utc) - timedelta(days=older_than_days)
        candidates = (
            db.query(Test)
            .filter(
                Test.visibility == TestVisibility.PERSONAL_PRACTICE,
                Test.deleted_at.is_(None),
                Test.created_at < cutoff,
            )
            .all()
        )
        now = datetime.now(timezone.utc)
        cleaned = 0
        for test in candidates:
            has_completed = (
                db.query(TestAttempt.id)
                .filter(
                    TestAttempt.test_id == test.id,
                    TestAttempt.deleted_at.is_(None),
                    TestAttempt.status.in_([AttemptStatus.SUBMITTED, AttemptStatus.GRADED]),
                )
                .first()
            )
            if has_completed:
                continue
            test.deleted_at = now
            cleaned += 1
        if cleaned:
            db.commit()
        return cleaned


dynamic_practice_service = DynamicPracticeService()
