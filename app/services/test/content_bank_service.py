"""Service layer for Unified IELTS Content Bank browsing & facet aggregation."""
from __future__ import annotations

from collections import Counter, defaultdict
import re
from typing import Dict, List, Optional, Set, Tuple
from uuid import UUID

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.core.exceptions import APIException
from app.models.test import (
    AttemptStatus,
    ContentPassage,
    ContentScope,
    ContentStatus,
    DifficultyLevel,
    QuestionBank,
    QuestionType,
    SkillArea,
    TestAttempt,
    TestResponse,
)
from app.schemas.test.content_bank import (
    BankFacetsResponse,
    FacetOption,
    SectionBundleBankItem,
    SectionBundleDetailResponse,
    SectionBundleGroupDetail,
    SectionBundleGroupQuestion,
    SpeakingCueCardBankItem,
    SpeakingQuestionBankItem,
    SpeakingTopicBankItem,
    WritingBankItem,
)

IELTS_ALLOWED_SCOPES = (ContentScope.IELTS, ContentScope.SHARED)


def _to_facets(counter: Counter) -> List[FacetOption]:
    return [
        FacetOption(value=str(k), count=int(v))
        for k, v in sorted(counter.items(), key=lambda x: (-x[1], str(x[0])))
        if k is not None and str(k).strip() != ""
    ]


def _extract_dict_tag(tags: object, key: str) -> Optional[str]:
    if isinstance(tags, dict):
        val = tags.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    return None


def _base_ielts_question_query(db: Session, skill: Optional[SkillArea] = None):
    """Centralized CAT-isolated base query for QuestionBank."""
    q = db.query(QuestionBank).filter(
        QuestionBank.deleted_at.is_(None),
        QuestionBank.status == ContentStatus.ACTIVE,
        QuestionBank.content_scope.in_(IELTS_ALLOWED_SCOPES),
    )
    if skill is not None:
        q = q.filter(QuestionBank.skill_area == skill)
    return q


def _parse_uuid_safe(raw: Optional[str]) -> Optional[UUID]:
    if not raw:
        return None
    try:
        return UUID(str(raw))
    except (ValueError, TypeError):
        return None


def _writing_row_rank(qb: QuestionBank) -> Tuple[int, int, int, str]:
    tags = qb.tags if isinstance(qb.tags, dict) else {}
    has_source = 1 if _extract_dict_tag(tags, "source") else 0
    has_tags = 1 if tags else 0
    has_img = 1 if qb.image_url else 0
    is_generic = 1 if re.match(r"^(câu|question)\s+\d+$", (qb.title or "").strip(), re.I) else 0
    return (has_source, has_tags, has_img, -is_generic)


def _get_curated_writing_rows(
    db: Session,
    *,
    task: Optional[int] = None,
    difficulty: Optional[DifficultyLevel] = None,
    search: Optional[str] = None,
) -> List[QuestionBank]:
    """Return deduplicated, curated-first Writing bank rows excluding chartless legacy Task 1 rows."""
    query = _base_ielts_question_query(db, SkillArea.WRITING)
    if task == 1:
        query = query.filter(QuestionBank.question_type == QuestionType.WRITING_TASK_1)
    elif task == 2:
        query = query.filter(QuestionBank.question_type == QuestionType.WRITING_TASK_2)
    if difficulty is not None:
        query = query.filter(QuestionBank.difficulty_level == difficulty)
    if search and search.strip():
        like_q = f"%{search.strip()}%"
        query = query.filter(
            or_(QuestionBank.title.ilike(like_q), QuestionBank.question_text.ilike(like_q))
        )

    best_by_key: Dict[Tuple[str, str], QuestionBank] = {}
    for qb in query.all():
        tags = qb.tags if isinstance(qb.tags, dict) else {}
        if qb.question_type == QuestionType.WRITING_TASK_1 and not qb.image_url and not tags:
            continue
        norm_text = re.sub(r"\s+", " ", (qb.question_text or "").strip().lower())
        dedup_key = (qb.question_type.value, norm_text)
        existing = best_by_key.get(dedup_key)
        if existing is None or _writing_row_rank(qb) > _writing_row_rank(existing):
            best_by_key[dedup_key] = qb

    rows = list(best_by_key.values())
    rows.sort(
        key=lambda qb: (
            0 if _extract_dict_tag(qb.tags if isinstance(qb.tags, dict) else {}, "source") else (1 if isinstance(qb.tags, dict) and qb.tags else 2),
            0 if qb.question_type == QuestionType.WRITING_TASK_1 else 1,
            (qb.title or "").lower(),
        )
    )
    return rows


def _format_speaking_item(qb: QuestionBank) -> SpeakingQuestionBankItem:
    return SpeakingQuestionBankItem(
        id=qb.id,
        title=qb.title,
        question_text=qb.question_text,
        difficulty_level=qb.difficulty_level.value if qb.difficulty_level else None,
        tags=qb.tags if isinstance(qb.tags, dict) else None,
        usage_count=int(qb.usage_count or 0),
    )


class ContentBankService:
    """Read-only browsing, filtering, and facet aggregation over the IELTS Content Bank."""

    def get_facets(self, db: Session, skill: SkillArea) -> BankFacetsResponse:
        topics: Counter = Counter()
        categories: Counter = Counter()
        sources: Counter = Counter()
        chart_types: Counter = Counter()
        essay_types: Counter = Counter()
        part_numbers: Counter = Counter()
        question_types: Counter = Counter()
        difficulties: Counter = Counter()

        if skill in (SkillArea.READING, SkillArea.LISTENING):
            passages = (
                db.query(ContentPassage)
                .filter(
                    ContentPassage.deleted_at.is_(None),
                    ContentPassage.status == ContentStatus.ACTIVE,
                    ContentPassage.is_bank_item.is_(True),
                )
                .all()
            )
            for p in passages:
                tags = p.tags if isinstance(p.tags, dict) else {}
                if (tags.get("skill") or "").lower() != skill.value:
                    continue
                if tags.get("topic"):
                    topics[str(tags["topic"])] += 1
                if tags.get("source"):
                    sources[str(tags["source"])] += 1
                if tags.get("part_number") is not None:
                    part_numbers[str(tags["part_number"])] += 1
                for qt in tags.get("question_types") or []:
                    question_types[str(qt)] += 1
                if p.difficulty_level:
                    difficulties[p.difficulty_level.value] += 1
        elif skill == SkillArea.SPEAKING:
            rows = _base_ielts_question_query(db, SkillArea.SPEAKING).all()
            for qb in rows:
                tags = qb.tags if isinstance(qb.tags, dict) else {}
                src = _extract_dict_tag(tags, "source") or _extract_dict_tag(qb.extra_metadata, "source")
                if src:
                    sources[src] += 1
                question_types[qb.question_type.value] += 1
                if qb.difficulty_level:
                    difficulties[qb.difficulty_level.value] += 1
                if qb.question_type == QuestionType.SPEAKING_PART_1:
                    topics[_extract_dict_tag(tags, "topic") or "general"] += 1
                    part_numbers["1"] += 1
                elif qb.question_type == QuestionType.SPEAKING_PART_2:
                    categories[_extract_dict_tag(tags, "topic") or "Others"] += 1
                    part_numbers["2"] += 1
                elif qb.question_type == QuestionType.SPEAKING_PART_3:
                    part_numbers["3"] += 1
        elif skill == SkillArea.WRITING:
            rows = _get_curated_writing_rows(db)
            for qb in rows:
                tags = qb.tags if isinstance(qb.tags, dict) else {}
                topic = _extract_dict_tag(tags, "topic")
                if topic:
                    topics[topic] += 1
                src = _extract_dict_tag(tags, "source") or _extract_dict_tag(qb.extra_metadata, "source")
                if src:
                    sources[src] += 1
                ct = _extract_dict_tag(tags, "chart_type")
                if ct:
                    chart_types[ct] += 1
                et = _extract_dict_tag(tags, "essay_type")
                if et:
                    essay_types[et] += 1
                part_numbers["1" if qb.question_type == QuestionType.WRITING_TASK_1 else "2"] += 1
                question_types[qb.question_type.value] += 1
                if qb.difficulty_level:
                    difficulties[qb.difficulty_level.value] += 1

        return BankFacetsResponse(
            skill=skill.value,
            topics=_to_facets(topics),
            categories=_to_facets(categories),
            sources=_to_facets(sources),
            chart_types=_to_facets(chart_types),
            essay_types=_to_facets(essay_types),
            part_numbers=sorted(_to_facets(part_numbers), key=lambda f: f.value),
            question_types=_to_facets(question_types),
            difficulties=_to_facets(difficulties),
        )

    def list_speaking_topics(
        self,
        db: Session,
        *,
        search: Optional[str] = None,
        source: Optional[str] = None,
    ) -> List[SpeakingTopicBankItem]:
        rows = (
            _base_ielts_question_query(db, SkillArea.SPEAKING)
            .filter(QuestionBank.question_type == QuestionType.SPEAKING_PART_1)
            .order_by(QuestionBank.title.asc())
            .all()
        )
        grouped: Dict[str, List[QuestionBank]] = defaultdict(list)
        sources_by_topic: Dict[str, Set[str]] = defaultdict(set)

        search_low = (search or "").strip().lower()
        source_low = (source or "").strip().lower()

        for qb in rows:
            tags = qb.tags if isinstance(qb.tags, dict) else {}
            topic = _extract_dict_tag(tags, "topic") or "general"
            src = _extract_dict_tag(tags, "source") or _extract_dict_tag(qb.extra_metadata, "source") or "official"
            if source_low and source_low not in src.lower():
                continue
            if search_low and search_low not in topic.lower() and search_low not in qb.question_text.lower():
                continue
            grouped[topic].append(qb)
            sources_by_topic[topic].add(src)

        result: List[SpeakingTopicBankItem] = []
        for topic_name in sorted(grouped.keys(), key=lambda s: s.lower()):
            qs = grouped[topic_name]
            result.append(
                SpeakingTopicBankItem(
                    topic=topic_name,
                    question_count=len(qs),
                    sources=sorted(sources_by_topic[topic_name]),
                    sample_questions=[q.question_text for q in qs[:2]],
                    questions=[_format_speaking_item(q) for q in qs],
                )
            )
        return result

    def list_speaking_cue_cards(
        self,
        db: Session,
        *,
        category: Optional[str] = None,
        source: Optional[str] = None,
        search: Optional[str] = None,
        include_part3: bool = True,
    ) -> List[SpeakingCueCardBankItem]:
        rows = (
            _base_ielts_question_query(db, SkillArea.SPEAKING)
            .filter(QuestionBank.question_type == QuestionType.SPEAKING_PART_2)
            .order_by(QuestionBank.title.asc())
            .all()
        )

        cat_low = (category or "").strip().lower()
        source_low = (source or "").strip().lower()
        search_low = (search or "").strip().lower()

        filtered: List[QuestionBank] = []
        for qb in rows:
            tags = qb.tags if isinstance(qb.tags, dict) else {}
            meta = qb.extra_metadata if isinstance(qb.extra_metadata, dict) else {}
            cat = _extract_dict_tag(tags, "topic") or str(meta.get("category") or "Others")
            src = _extract_dict_tag(tags, "source") or str(meta.get("source") or "")
            cue_title = str(meta.get("cue_card_title") or qb.title)

            if cat_low and cat.lower() != cat_low:
                continue
            if source_low and source_low not in src.lower():
                continue
            if search_low and (
                search_low not in cue_title.lower()
                and search_low not in qb.question_text.lower()
                and search_low not in cat.lower()
            ):
                continue
            filtered.append(qb)

        if not filtered:
            return []

        p3_by_parent: Dict[UUID, List[QuestionBank]] = defaultdict(list)
        if include_part3:
            p2_ids = [qb.id for qb in filtered]
            p3_rows = (
                _base_ielts_question_query(db, SkillArea.SPEAKING)
                .filter(
                    QuestionBank.question_type == QuestionType.SPEAKING_PART_3,
                    QuestionBank.parent_question_id.in_(p2_ids),
                )
                .order_by(QuestionBank.title.asc())
                .all()
            )
            for p3 in p3_rows:
                if p3.parent_question_id:
                    p3_by_parent[p3.parent_question_id].append(p3)

        items: List[SpeakingCueCardBankItem] = []
        for qb in filtered:
            tags = qb.tags if isinstance(qb.tags, dict) else {}
            meta = qb.extra_metadata if isinstance(qb.extra_metadata, dict) else {}
            cat = _extract_dict_tag(tags, "topic") or str(meta.get("category") or "Others")
            src = _extract_dict_tag(tags, "source") or _extract_dict_tag(meta, "source")
            cue_title = str(meta.get("cue_card_title") or qb.title)
            linked_p3 = p3_by_parent.get(qb.id, [])
            items.append(
                SpeakingCueCardBankItem(
                    id=qb.id,
                    title=qb.title,
                    category=cat,
                    cue_card_title=cue_title,
                    question_text=qb.question_text,
                    difficulty_level=qb.difficulty_level.value if qb.difficulty_level else None,
                    source=src,
                    usage_count=int(qb.usage_count or 0),
                    part3_count=len(linked_p3),
                    part3_questions=[_format_speaking_item(p3) for p3 in linked_p3],
                )
            )
        items.sort(
            key=lambda it: (
                0 if (it.part3_count > 0 or it.source) else 1,
                (it.cue_card_title or it.title).lower(),
            )
        )
        return items

    def list_writing_prompts(
        self,
        db: Session,
        *,
        task: Optional[int] = None,
        chart_type: Optional[str] = None,
        essay_type: Optional[str] = None,
        topic: Optional[str] = None,
        difficulty: Optional[DifficultyLevel] = None,
        source: Optional[str] = None,
        has_sample_essay: Optional[bool] = None,
        search: Optional[str] = None,
        skip: int = 0,
        limit: int = 20,
    ) -> Tuple[List[WritingBankItem], int]:
        rows = _get_curated_writing_rows(
            db,
            task=task,
            difficulty=difficulty,
            search=search,
        )

        chart_low = (chart_type or "").strip().lower()
        essay_low = (essay_type or "").strip().lower()
        topic_low = (topic or "").strip().lower()
        source_low = (source or "").strip().lower()

        filtered: List[WritingBankItem] = []
        for qb in rows:
            tags = qb.tags if isinstance(qb.tags, dict) else {}
            meta = qb.extra_metadata if isinstance(qb.extra_metadata, dict) else {}
            ct = _extract_dict_tag(tags, "chart_type")
            et = _extract_dict_tag(tags, "essay_type")
            tp = _extract_dict_tag(tags, "topic")
            src = _extract_dict_tag(tags, "source") or _extract_dict_tag(meta, "source")
            has_essay = bool(meta.get("has_sample_essay") or (qb.explanation and "bài mẫu" in qb.explanation.lower()))

            if chart_low and (ct or "").lower() != chart_low:
                continue
            if essay_low and (et or "").lower() != essay_low:
                continue
            if topic_low and topic_low not in (tp or "").lower():
                continue
            if source_low and source_low not in (src or "").lower():
                continue
            if has_sample_essay is not None and has_essay != has_sample_essay:
                continue

            filtered.append(
                WritingBankItem(
                    id=qb.id,
                    title=qb.title,
                    question_text=qb.question_text,
                    question_type=qb.question_type.value,
                    difficulty_level=qb.difficulty_level.value if qb.difficulty_level else None,
                    image_url=qb.image_url,
                    topic=tp,
                    chart_type=ct,
                    essay_type=et,
                    source=src,
                    has_sample_essay=has_essay,
                    usage_count=int(qb.usage_count or 0),
                    tags=tags or None,
                )
            )

        total = len(filtered)
        return filtered[skip : skip + limit], total

    def list_section_bundles(
        self,
        db: Session,
        *,
        skill: Optional[SkillArea] = None,
        part_number: Optional[int] = None,
        question_types: Optional[List[str]] = None,
        source: Optional[str] = None,
        difficulty: Optional[DifficultyLevel] = None,
        topic: Optional[str] = None,
        search: Optional[str] = None,
        user_id: Optional[UUID] = None,
        status_filter: Optional[str] = None,  # 'unseen' | 'attempted'
        skip: int = 0,
        limit: int = 20,
    ) -> Tuple[List[SectionBundleBankItem], int]:
        passages = (
            db.query(ContentPassage)
            .filter(
                ContentPassage.deleted_at.is_(None),
                ContentPassage.status == ContentStatus.ACTIVE,
                ContentPassage.is_bank_item.is_(True),
            )
            .order_by(ContentPassage.title.asc())
            .all()
        )

        # Single batch query for attempted passage_ids if user is known
        attempted_passage_ids: Set[UUID] = set()
        if user_id is not None:
            attempted_rows = (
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
            attempted_passage_ids = {r[0] for r in attempted_rows if r[0] is not None}

        wanted_qtypes = {qt.strip().lower() for qt in (question_types or []) if qt.strip()}
        source_low = (source or "").strip().lower()
        topic_low = (topic or "").strip().lower()
        search_low = (search or "").strip().lower()
        status_low = (status_filter or "").strip().lower()

        items: List[SectionBundleBankItem] = []
        for p in passages:
            tags = p.tags if isinstance(p.tags, dict) else {}
            p_skill = (tags.get("skill") or "").lower()
            if p_skill not in (SkillArea.READING.value, SkillArea.LISTENING.value):
                continue
            if skill is not None and p_skill != skill.value:
                continue

            p_part = int(tags.get("part_number") or 1)
            if part_number is not None and p_part != part_number:
                continue

            p_qtypes = [str(qt).lower() for qt in (tags.get("question_types") or [])]
            if wanted_qtypes and not (wanted_qtypes & set(p_qtypes)):
                continue

            p_source = str(tags.get("source") or "")
            if source_low and source_low not in p_source.lower():
                continue

            if difficulty is not None and p.difficulty_level != difficulty:
                continue

            p_topic = str(tags.get("topic") or p.topic or "")
            if topic_low and topic_low not in p_topic.lower():
                continue

            if search_low and (
                search_low not in (p.title or "").lower()
                and search_low not in p_topic.lower()
                and search_low not in p_source.lower()
                and search_low not in str(tags.get("source_test_title") or "").lower()
            ):
                continue

            user_attempted = p.id in attempted_passage_ids
            if status_low == "unseen" and user_attempted:
                continue
            if status_low == "attempted" and not user_attempted:
                continue

            items.append(
                SectionBundleBankItem(
                    passage_id=p.id,
                    title=p.title,
                    skill=p_skill,
                    part_number=p_part,
                    source=p_source or None,
                    source_test_id=_parse_uuid_safe(tags.get("source_test_id")),
                    source_test_title=tags.get("source_test_title"),
                    topic=p_topic or None,
                    question_types=p_qtypes,
                    question_count=int(tags.get("question_count") or 0),
                    difficulty_level=p.difficulty_level.value if p.difficulty_level else None,
                    target_band_min=float(p.target_band_min) if p.target_band_min is not None else None,
                    target_band_max=float(p.target_band_max) if p.target_band_max is not None else None,
                    word_count=p.word_count,
                    duration_seconds=p.duration_seconds,
                    audio_url=p.audio_url,
                    user_attempted=user_attempted,
                    usage_count=int(p.usage_count or 0),
                )
            )

        # Natural sort: skill -> part_number -> source -> title
        items.sort(key=lambda x: (x.skill, x.part_number, x.source or "", x.title))
        total = len(items)
        return items[skip : skip + limit], total

    def get_section_bundle_detail(
        self,
        db: Session,
        passage_id: UUID,
        user_id: Optional[UUID] = None,
        include_answers: bool = False,
    ) -> SectionBundleDetailResponse:
        passage = (
            db.query(ContentPassage)
            .filter(
                ContentPassage.id == passage_id,
                ContentPassage.deleted_at.is_(None),
                ContentPassage.status == ContentStatus.ACTIVE,
                ContentPassage.is_bank_item.is_(True),
            )
            .first()
        )
        if not passage:
            raise APIException(
                status_code=404,
                code="SECTION_BUNDLE_NOT_FOUND",
                message="Không tìm thấy phần thi này trong kho.",
            )

        tags = passage.tags if isinstance(passage.tags, dict) else {}
        qbs = (
            _base_ielts_question_query(db)
            .filter(QuestionBank.passage_id == passage.id)
            .all()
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
                    "question_type": qb.question_type.value,
                    "instructions": meta.get("section_group_instructions"),
                    "image_url": meta.get("section_group_image_url"),
                    "questions": [],
                }
            safe_meta = (
                meta
                if include_answers
                else {
                    k: v
                    for k, v in meta.items()
                    if k not in {
                        "structured_explanation",
                        "group_template",
                        "group_metadata",
                        "sample_answer",
                        "ai_review_meta",
                    }
                }
            )
            groups_map[g_order]["questions"].append(
                (
                    q_order,
                    SectionBundleGroupQuestion(
                        id=qb.id,
                        title=qb.title,
                        question_text=qb.question_text,
                        question_type=qb.question_type.value,
                        skill_area=qb.skill_area.value,
                        difficulty_level=qb.difficulty_level.value if qb.difficulty_level else None,
                        options=qb.options,
                        correct_answer=qb.correct_answer if include_answers else None,
                        explanation=qb.explanation if include_answers else None,
                        image_url=qb.image_url,
                        audio_url=qb.audio_url,
                        points=float(qb.points or 1.0),
                        tags=qb.tags,
                        extra_metadata=safe_meta or None,
                        order_number=q_order,
                    ),
                )
            )

        reconstructed_groups: List[SectionBundleGroupDetail] = []
        for g_order in sorted(groups_map.keys()):
            gdata = groups_map[g_order]
            sorted_qs = [q for _, q in sorted(gdata["questions"], key=lambda pair: pair[0])]
            reconstructed_groups.append(
                SectionBundleGroupDetail(
                    order_number=gdata["order_number"],
                    name=gdata["name"],
                    question_type=gdata["question_type"],
                    instructions=gdata["instructions"],
                    image_url=gdata["image_url"],
                    questions=sorted_qs,
                )
            )

        user_attempted = False
        if user_id is not None and qbs:
            q_ids = [q.id for q in qbs]
            exists = (
                db.query(TestResponse.id)
                .join(TestAttempt, TestAttempt.id == TestResponse.attempt_id)
                .filter(
                    TestAttempt.student_id == user_id,
                    TestAttempt.deleted_at.is_(None),
                    TestAttempt.status != AttemptStatus.CANCELLED,
                    TestResponse.question_id.in_(q_ids),
                    TestResponse.deleted_at.is_(None),
                )
                .first()
            )
            user_attempted = exists is not None

        return SectionBundleDetailResponse(
            passage_id=passage.id,
            title=passage.title,
            skill=str(tags.get("skill") or ("reading" if passage.content_type == "reading_passage" else "listening")),
            part_number=int(tags.get("part_number") or 1),
            source=tags.get("source"),
            source_test_id=_parse_uuid_safe(tags.get("source_test_id")),
            source_test_title=tags.get("source_test_title"),
            topic=tags.get("topic") or passage.topic,
            question_types=[str(qt) for qt in (tags.get("question_types") or [])],
            question_count=len(qbs),
            difficulty_level=passage.difficulty_level.value if passage.difficulty_level else None,
            target_band_min=float(passage.target_band_min) if passage.target_band_min is not None else None,
            target_band_max=float(passage.target_band_max) if passage.target_band_max is not None else None,
            word_count=passage.word_count,
            duration_seconds=passage.duration_seconds,
            audio_url=passage.audio_url,
            text_content=passage.text_content,
            image_url=passage.image_url,
            user_attempted=user_attempted,
            usage_count=int(passage.usage_count or 0),
            question_groups=reconstructed_groups,
        )


content_bank_service = ContentBankService()
