"""
Rule-based IELTS Difficulty & Target Band Calibrator (Tier 1).

Computes realistic difficulty_level and (target_band_min, target_band_max)
for both individual section bundles (Reading Passages / Listening Audio Parts)
and complete/partial Tests so the UI never falls back to a hardcoded "Medium" badge.
"""
from __future__ import annotations

import re
from decimal import Decimal
from typing import Iterable, Optional, Tuple

from sqlalchemy.orm import Session, selectinload

from app.models.test import (
    DifficultyLevel,
    QuestionBank,
    QuestionGroup,
    QuestionType,
    SkillArea,
    Test,
    TestQuestion,
    TestSection,
    TestSectionPart,
)

BAND_MAP: dict[DifficultyLevel, Tuple[Decimal, Decimal]] = {
    DifficultyLevel.VERY_EASY: (Decimal("4.0"), Decimal("5.0")),
    DifficultyLevel.EASY: (Decimal("4.5"), Decimal("5.5")),
    DifficultyLevel.MEDIUM: (Decimal("5.5"), Decimal("6.5")),
    DifficultyLevel.HARD: (Decimal("6.5"), Decimal("7.5")),
    DifficultyLevel.VERY_HARD: (Decimal("7.5"), Decimal("8.5")),
}

_DIFF_SCORE: dict[DifficultyLevel, float] = {
    DifficultyLevel.VERY_EASY: 26.0,
    DifficultyLevel.EASY: 40.0,
    DifficultyLevel.MEDIUM: 56.0,
    DifficultyLevel.HARD: 72.0,
    DifficultyLevel.VERY_HARD: 86.0,
}


_DIFF_NUMERIC: dict[DifficultyLevel, float] = {
    DifficultyLevel.VERY_EASY: 1.0,
    DifficultyLevel.EASY: 2.0,
    DifficultyLevel.MEDIUM: 3.0,
    DifficultyLevel.HARD: 4.0,
    DifficultyLevel.VERY_HARD: 5.0,
}


def _score_to_difficulty(score: float) -> Tuple[DifficultyLevel, Decimal, Decimal]:
    if score < 30:
        level = DifficultyLevel.VERY_EASY
    elif score < 46:
        level = DifficultyLevel.EASY
    elif score < 68:
        level = DifficultyLevel.MEDIUM
    elif score < 85:
        level = DifficultyLevel.HARD
    else:
        level = DifficultyLevel.VERY_HARD
    bmin, bmax = BAND_MAP[level]
    return level, bmin, bmax


def _numeric_to_difficulty(avg: float) -> Tuple[DifficultyLevel, Decimal, Decimal]:
    if avg < 1.6:
        level = DifficultyLevel.VERY_EASY
    elif avg < 2.5:
        level = DifficultyLevel.EASY
    elif avg < 3.45:
        level = DifficultyLevel.MEDIUM
    elif avg < 4.35:
        level = DifficultyLevel.HARD
    else:
        level = DifficultyLevel.VERY_HARD
    bmin, bmax = BAND_MAP[level]
    return level, bmin, bmax


def calibrate_passage(
    skill: str,
    part_number: int,
    word_count: int,
    question_types: Iterable[str],
    source: Optional[str] = None,
) -> Tuple[DifficultyLevel, Decimal, Decimal]:
    """Compute (difficulty_level, target_band_min, target_band_max) for a single Reading/Listening part."""
    skill_norm = (skill or "").strip().lower()
    qtypes = {(q or "").strip().lower() for q in question_types if q}
    part_num = max(1, int(part_number or 1))
    wc = int(word_count or 0)
    src = (source or "").lower()

    if skill_norm == SkillArea.READING.value:
        base = {1: 36.0, 2: 56.0, 3: 74.0}.get(part_num, 58.0)
        if qtypes & {"matching_headings", "matching_information"}:
            base += 8.0
        if "yes_no_not_given" in qtypes:
            base += 6.0
        if "matching_features" in qtypes:
            base += 3.0
        if wc >= 950:
            base += 4.0
        elif 0 < wc < 700 and qtypes.issubset(
            {"sentence_completion", "note_completion", "summary_completion", "true_false_not_given", "short_answer"}
        ):
            base -= 5.0
        if "trainer" in src:
            base -= 2.0
        elif "cambridge" in src:
            base += 2.0
        return _score_to_difficulty(base)

    if skill_norm == SkillArea.LISTENING.value:
        base = {1: 32.0, 2: 48.0, 3: 65.0, 4: 78.0}.get(part_num, 52.0)
        if part_num in (2, 3) and (qtypes & {"diagram_labeling", "matching_features"}):
            base += 6.0
        if part_num == 3 and "multiple_choice" in qtypes:
            base += 6.0
        if part_num == 4 and "note_completion" in qtypes:
            base += 2.0
        if "trainer" in src:
            base -= 2.0
        elif "cambridge" in src:
            base += 2.0
        return _score_to_difficulty(base)

    return DifficultyLevel.MEDIUM, Decimal("5.5"), Decimal("6.5")


def _extract_title_band_hint(title: str) -> Optional[Tuple[DifficultyLevel, Decimal, Decimal]]:
    t = (title or "").lower()
    if re.search(r"\bielts\s*3\.?5\b", t):
        return DifficultyLevel.VERY_EASY, Decimal("3.5"), Decimal("4.5")
    if re.search(r"\bielts\s*4\+?\b", t):
        return DifficultyLevel.EASY, Decimal("4.0"), Decimal("5.0")
    if re.search(r"\bielts\s*5(\.0)?\+?\b", t):
        return DifficultyLevel.EASY, Decimal("4.5"), Decimal("5.5")
    if re.search(r"\bielts\s*7(\.0)?\+?\b", t):
        return DifficultyLevel.HARD, Decimal("6.5"), Decimal("7.5")
    if re.search(r"\bielts\s*8(\.0)?\+?\b", t):
        return DifficultyLevel.VERY_HARD, Decimal("7.5"), Decimal("8.5")
    return None


def _writing_difficulty(questions: list[QuestionBank]) -> Tuple[DifficultyLevel, Decimal, Decimal]:
    if not questions:
        return DifficultyLevel.MEDIUM, Decimal("5.5"), Decimal("6.5")
    weighted_sum = 0.0
    total_weight = 0.0
    for q in questions:
        diff = q.difficulty_level or DifficultyLevel.MEDIUM
        weight = 2.0 if q.question_type == QuestionType.WRITING_TASK_2 else 1.0
        weighted_sum += _DIFF_NUMERIC.get(diff, 3.0) * weight
        total_weight += weight
    return _numeric_to_difficulty(weighted_sum / total_weight)


def _speaking_difficulty(questions: list[QuestionBank]) -> Tuple[DifficultyLevel, Decimal, Decimal]:
    if not questions:
        return DifficultyLevel.MEDIUM, Decimal("5.5"), Decimal("6.5")
    qtypes = {q.question_type for q in questions}
    has_p1 = QuestionType.SPEAKING_PART_1 in qtypes
    has_p2 = QuestionType.SPEAKING_PART_2 in qtypes
    has_p3 = QuestionType.SPEAKING_PART_3 in qtypes

    if has_p1 and not has_p2 and not has_p3:
        return DifficultyLevel.EASY, Decimal("5.0"), Decimal("6.0")
    if has_p3 and not has_p1 and not has_p2:
        return DifficultyLevel.HARD, Decimal("6.5"), Decimal("7.5")
    if has_p1 and has_p2 and not has_p3:
        return DifficultyLevel.MEDIUM, Decimal("5.5"), Decimal("6.5")
    if has_p2 and has_p3 and not has_p1:
        return DifficultyLevel.HARD, Decimal("6.5"), Decimal("7.5")
    if has_p2 and not has_p1 and not has_p3:
        return DifficultyLevel.MEDIUM, Decimal("6.0"), Decimal("7.0")
    # Full 1 + 2 + 3
    return DifficultyLevel.MEDIUM, Decimal("6.0"), Decimal("7.0")


def calibrate_test(
    test: Test,
    db: Session,
    *,
    ignore_title_series_hint: bool = False,
) -> Tuple[DifficultyLevel, Decimal, Decimal]:
    """
    Compute (difficulty_level, target_band_min, target_band_max) for a Test record
    using its title hints, sections, parts, passages, and linked questions.
    """
    if not ignore_title_series_hint:
        hint = _extract_title_band_hint(test.title or "")
        if hint is not None:
            return hint

    sections = (
        db.query(TestSection)
        .options(
            selectinload(TestSection.parts)
            .selectinload(TestSectionPart.passage),
            selectinload(TestSection.parts)
            .selectinload(TestSectionPart.question_groups)
            .selectinload(QuestionGroup.test_questions)
            .selectinload(TestQuestion.question),
        )
        .filter(TestSection.test_id == test.id, TestSection.deleted_at.is_(None))
        .order_by(TestSection.order_number)
        .all()
    )
    if not sections:
        return DifficultyLevel.MEDIUM, Decimal("5.5"), Decimal("6.5")

    all_questions: list[QuestionBank] = []
    for sec in sections:
        for part in sec.parts or []:
            if part.deleted_at is not None:
                continue
            for grp in part.question_groups or []:
                if grp.deleted_at is not None:
                    continue
                for tq in grp.test_questions or []:
                    if tq.deleted_at is not None:
                        continue
                    qb = tq.question
                    if qb is not None and qb.deleted_at is None:
                        all_questions.append(qb)
    skills = {s.skill_area for s in sections}

    if skills == {SkillArea.WRITING}:
        return _writing_difficulty(all_questions)

    if skills == {SkillArea.SPEAKING}:
        return _speaking_difficulty(all_questions)

    # Reading / Listening / Mixed tests
    title_low = (test.title or "").lower()
    section_scores: list[float] = []

    for sec in sections:
        if sec.skill_area == SkillArea.WRITING:
            qs = [q for q in all_questions if q.skill_area == SkillArea.WRITING]
            d, _, _ = _writing_difficulty(qs)
            section_scores.append(_DIFF_SCORE[d])
            continue
        if sec.skill_area == SkillArea.SPEAKING:
            qs = [q for q in all_questions if q.skill_area == SkillArea.SPEAKING]
            d, _, _ = _speaking_difficulty(qs)
            section_scores.append(_DIFF_SCORE[d])
            continue

        parts = [
            p for p in sorted(sec.parts or [], key=lambda x: x.order_number)
            if p.deleted_at is None
        ]
        if not parts:
            continue

        part_scores: list[float] = []
        for part in parts:
            part_qtypes: list[str] = []
            for grp in part.question_groups or []:
                if grp.deleted_at is not None:
                    continue
                for tq in grp.test_questions or []:
                    if tq.deleted_at is not None or tq.question is None or tq.question.deleted_at is not None:
                        continue
                    part_qtypes.append(tq.question.question_type.value)
            passage = part.passage if (part.passage and part.passage.deleted_at is None) else None
            wc = passage.word_count if (passage and passage.word_count) else 0
            p_num = part.order_number
            if passage and isinstance(passage.tags, dict) and passage.tags.get("part_number"):
                p_num = int(passage.tags["part_number"])
            d, _, _ = calibrate_passage(
                skill=sec.skill_area.value,
                part_number=p_num,
                word_count=wc,
                question_types=part_qtypes,
                source=None if ignore_title_series_hint else test.title,
            )
            part_scores.append(_DIFF_SCORE[d])

        sec_avg = sum(part_scores) / len(part_scores)

        # Spread full-length practice tests realistically by question-type complexity & exam series
        sec_qtypes = [q.question_type.value for q in all_questions if q.skill_area == sec.skill_area]
        if sec_qtypes:
            hard_ratio = sum(
                1
                for qt in sec_qtypes
                if qt in ("matching_headings", "matching_information", "yes_no_not_given", "diagram_labeling")
            ) / len(sec_qtypes)
            sec_avg += (hard_ratio - 0.22) * 20.0

        # Subtle series adjustment only for full official/series tests (not extracted subsets)
        if not ignore_title_series_hint:
            test_num_match = re.search(r"test\s*(\d+)", title_low)
            if "trainer 2" in title_low and test_num_match:
                num = int(test_num_match.group(1))
                if num <= 2:
                    sec_avg -= 13.0  # Guided / easier entry tests
                elif num >= 5:
                    sec_avg += 11.0  # Challenging exam-level tests
            elif "cambridge" in title_low:
                sec_avg += 10.0  # Official Cambridge exams skew upper-intermediate/hard
            elif "official practice" in title_low:
                sec_avg -= 2.0

        section_scores.append(sec_avg)

    if not section_scores:
        return DifficultyLevel.MEDIUM, Decimal("5.5"), Decimal("6.5")

    return _score_to_difficulty(sum(section_scores) / len(section_scores))
