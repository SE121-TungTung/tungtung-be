"""
Idempotent Backfill Script for Unified IELTS Content Bank & Difficulty Calibration.

What it does (safe to re-run multiple times):
  1. Classifies question_bank.content_scope:
       - 'cat_only' : is_cat_eligible=True AND not linked to any non-deleted TestQuestion
       - 'shared'   : is_cat_eligible=True AND linked to at least one non-deleted TestQuestion
       - 'ielts'    : everything else (Speaking, Writing, non-CAT Reading/Listening)
  2. Links Speaking Part 3 -> Part 2 via question_bank.parent_question_id:
       - Speaking Q3/2025 batch by (category, cue_card_title)
       - Any existing Speaking Test with 1 Part 2 cue card and orphan Part 3 questions
  3. Builds Reading & Listening Section Bundles:
       - Marks content_passages.is_bank_item = True for passages in PUBLISHED public tests
         (class_id IS NULL, deleted_at IS NULL) with >= 1 question; False otherwise.
       - Populates question_bank.passage_id and extra_metadata section group templates.
       - Populates content_passages.tags (skill, part_number, source, question_types, etc.)
         and calibrates difficulty_level + target_band_min/max.
       - Propagates calibrated difficulty_level onto non-CAT Reading/Listening bank questions
         (leaves CAT IRT 5-tier difficulties untouched!).
  4. Backfills tests.visibility ('class' vs 'public', preserving 'personal_practice') and
     tests.difficulty_level + target_band_min/max (skips tests with difficulty_override=True).

Usage:
  python scripts/migrations/backfill_content_bank.py --dry-run
  python scripts/migrations/backfill_content_bank.py
"""
from __future__ import annotations

import argparse
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Dict, Set, Tuple
from uuid import UUID

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

from sqlalchemy.orm import Session

from app.core.database import SessionLocal
from app.models.test import (
    ContentPassage,
    ContentScope,
    QuestionBank,
    QuestionGroup,
    QuestionType,
    SkillArea,
    Test,
    TestQuestion,
    TestSection,
    TestSectionPart,
    TestStatus,
    TestVisibility,
)
from app.services.test.difficulty_calibrator import calibrate_passage, calibrate_test


def infer_source(test_title: str) -> str:
    t = (test_title or "").strip()
    low = t.lower()
    if "cambridge ielts 20" in low:
        return "Cambridge IELTS 20"
    if "cambridge ielts 19" in low:
        return "Cambridge IELTS 19"
    if "cambridge" in low:
        return "Cambridge IELTS"
    if "ielts trainer 2" in low:
        return "IELTS Trainer 2"
    if "ielts trainer" in low:
        return "IELTS Trainer"
    if "official practice" in low:
        return "IELTS Official Practice"
    if "mock test" in low:
        return "Lotus Mock Test"
    return "Lotus Center"


def pass_1_content_scope(db: Session) -> Dict[str, int]:
    linked_q_ids: Set[UUID] = {
        row[0]
        for row in db.query(TestQuestion.question_id)
        .join(Test, Test.id == TestQuestion.test_id)
        .filter(TestQuestion.deleted_at.is_(None), Test.deleted_at.is_(None))
        .distinct()
        .all()
    }

    counts: Counter = Counter()
    questions = db.query(QuestionBank).filter(QuestionBank.deleted_at.is_(None)).all()
    for qb in questions:
        if qb.is_cat_eligible:
            new_scope = ContentScope.SHARED if qb.id in linked_q_ids else ContentScope.CAT_ONLY
        else:
            new_scope = ContentScope.IELTS

        if qb.content_scope != new_scope:
            qb.content_scope = new_scope
        counts[new_scope.value] += 1

    db.flush()
    return dict(counts)


def pass_2_link_speaking_p3_to_p2(db: Session) -> Dict[str, int]:
    # 2a. Link speaking_q3_2025 batch by (category, cue_card_title)
    p2_map: Dict[Tuple[str, str], UUID] = {}
    p2_qbs = (
        db.query(QuestionBank)
        .filter(
            QuestionBank.question_type == QuestionType.SPEAKING_PART_2,
            QuestionBank.deleted_at.is_(None),
        )
        .all()
    )
    for qb in p2_qbs:
        meta = qb.extra_metadata or {}
        cat = (meta.get("category") or "").strip().lower()
        cue = (meta.get("cue_card_title") or "").strip().lower()
        if cat and cue:
            p2_map[(cat, cue)] = qb.id

    linked_by_meta = 0
    p3_qbs = (
        db.query(QuestionBank)
        .filter(
            QuestionBank.question_type == QuestionType.SPEAKING_PART_3,
            QuestionBank.deleted_at.is_(None),
        )
        .all()
    )
    for qb in p3_qbs:
        meta = qb.extra_metadata or {}
        cat = (meta.get("category") or "").strip().lower()
        cue = (meta.get("cue_card_title") or "").strip().lower()
        target_id = p2_map.get((cat, cue))
        if target_id and qb.parent_question_id != target_id:
            qb.parent_question_id = target_id
            linked_by_meta += 1

    db.flush()

    # 2b. Fallback: link orphan P3 questions inside any Speaking Test with exactly 1 P2 question
    linked_by_test = 0
    speaking_sections = (
        db.query(TestSection)
        .join(Test, Test.id == TestSection.test_id)
        .filter(
            TestSection.skill_area == SkillArea.SPEAKING,
            TestSection.deleted_at.is_(None),
            Test.deleted_at.is_(None),
        )
        .all()
    )
    for sec in speaking_sections:
        tqs = (
            db.query(QuestionBank)
            .join(TestQuestion, TestQuestion.question_id == QuestionBank.id)
            .filter(TestQuestion.test_id == sec.test_id, TestQuestion.deleted_at.is_(None))
            .all()
        )
        p2s = [q for q in tqs if q.question_type == QuestionType.SPEAKING_PART_2]
        if len(p2s) != 1:
            continue
        p2_id = p2s[0].id
        for q in tqs:
            if q.question_type == QuestionType.SPEAKING_PART_3 and q.parent_question_id is None:
                q.parent_question_id = p2_id
                linked_by_test += 1

    db.flush()

    total_p3 = (
        db.query(QuestionBank)
        .filter(
            QuestionBank.question_type == QuestionType.SPEAKING_PART_3,
            QuestionBank.deleted_at.is_(None),
        )
        .count()
    )
    total_linked = (
        db.query(QuestionBank)
        .filter(
            QuestionBank.question_type == QuestionType.SPEAKING_PART_3,
            QuestionBank.deleted_at.is_(None),
            QuestionBank.parent_question_id.is_not(None),
        )
        .count()
    )
    return {
        "linked_by_meta": linked_by_meta,
        "linked_by_test": linked_by_test,
        "total_p3_linked": total_linked,
        "total_p3": total_p3,
    }


def pass_3_section_bundles(db: Session) -> Dict[str, int]:
    all_passages = db.query(ContentPassage).filter(ContentPassage.deleted_at.is_(None)).all()
    passage_by_id = {p.id: p for p in all_passages}

    # Gather all parts referencing passages, ordered so PUBLISHED public tests win canonical metadata
    part_rows = (
        db.query(TestSectionPart, TestSection, Test)
        .join(TestSection, TestSection.id == TestSectionPart.test_section_id)
        .join(Test, Test.id == TestSection.test_id)
        .filter(
            TestSectionPart.passage_id.is_not(None),
            TestSectionPart.deleted_at.is_(None),
            TestSection.deleted_at.is_(None),
            Test.deleted_at.is_(None),
        )
        .all()
    )

    def _priority(row: Tuple[TestSectionPart, TestSection, Test]) -> Tuple[int, int, str]:
        _, _, test = row
        is_pub_public = 0 if (test.status == TestStatus.PUBLISHED and test.class_id is None) else 1
        is_pub = 0 if test.status == TestStatus.PUBLISHED else 1
        return (is_pub_public, is_pub, test.title or "")

    part_rows.sort(key=_priority)

    bank_passage_ids: Set[UUID] = set()
    updated_passages = 0
    updated_questions = 0
    processed_canonical: Set[UUID] = set()
    diff_counter: Counter = Counter()

    for part, section, test in part_rows:
        passage = passage_by_id.get(part.passage_id)
        if not passage:
            continue
        if passage.id in processed_canonical:
            continue

        skill_val = section.skill_area.value
        if skill_val not in (SkillArea.READING.value, SkillArea.LISTENING.value):
            continue

        groups = (
            db.query(QuestionGroup)
            .filter(QuestionGroup.part_id == part.id, QuestionGroup.deleted_at.is_(None))
            .order_by(QuestionGroup.order_number)
            .all()
        )
        qtypes_ordered: list[str] = []
        qtypes_seen: Set[str] = set()
        part_qbs: list[QuestionBank] = []

        source = infer_source(test.title or "")

        for grp in groups:
            tqs = (
                db.query(TestQuestion, QuestionBank)
                .join(QuestionBank, QuestionBank.id == TestQuestion.question_id)
                .filter(TestQuestion.group_id == grp.id, TestQuestion.deleted_at.is_(None))
                .order_by(TestQuestion.group_order_number)
                .all()
            )
            if not tqs:
                continue
            gqt = grp.question_type.value
            if gqt not in qtypes_seen:
                qtypes_seen.add(gqt)
                qtypes_ordered.append(gqt)

            for tq, qb in tqs:
                part_qbs.append(qb)
                if qb.passage_id != passage.id:
                    qb.passage_id = passage.id
                    updated_questions += 1
                meta = dict(qb.extra_metadata or {})
                meta.update(
                    {
                        "section_group_order": grp.order_number,
                        "section_group_name": grp.name,
                        "section_group_instructions": grp.instructions,
                        "section_group_image_url": grp.image_url,
                        "section_question_order": tq.group_order_number,
                        "source": meta.get("source") or source,
                    }
                )
                qb.extra_metadata = meta

        if not part_qbs:
            continue

        has_media = bool((passage.text_content or "").strip() or (passage.audio_url or "").strip())
        is_pub_public = test.status == TestStatus.PUBLISHED and test.class_id is None
        is_bank = bool(is_pub_public and has_media and len(part_qbs) > 0)
        if is_bank:
            bank_passage_ids.add(passage.id)

        diff_level, bmin, bmax = calibrate_passage(
            skill=skill_val,
            part_number=part.order_number,
            word_count=passage.word_count or 0,
            question_types=qtypes_ordered,
            source=source,
        )
        passage.is_bank_item = is_bank
        passage.difficulty_level = diff_level
        passage.target_band_min = bmin
        passage.target_band_max = bmax
        passage.tags = {
            "skill": skill_val,
            "part_number": part.order_number,
            "source": source,
            "source_test_id": str(test.id),
            "source_test_title": test.title,
            "question_types": qtypes_ordered,
            "question_count": len(part_qbs),
            "topic": passage.topic or "General",
        }
        updated_passages += 1
        if is_bank:
            diff_counter[f"{skill_val}:{diff_level.value}"] += 1

        # Propagate difficulty to non-CAT Reading/Listening questions (keep CAT 5-tier IRT untouched)
        for qb in part_qbs:
            if not qb.is_cat_eligible:
                qb.difficulty_level = diff_level

        processed_canonical.add(passage.id)

    # Any passage not in a valid PUBLISHED public test section becomes is_bank_item=False
    non_bank_count = 0
    for p in all_passages:
        if p.id not in bank_passage_ids:
            if p.is_bank_item:
                p.is_bank_item = False
            non_bank_count += 1

    db.flush()
    return {
        "updated_passages": updated_passages,
        "bank_passages": len(bank_passage_ids),
        "non_bank_passages": non_bank_count,
        "updated_questions": updated_questions,
        "bank_difficulty_spread": dict(sorted(diff_counter.items())),
    }


def pass_4_tests_visibility_and_difficulty(db: Session) -> Dict[str, object]:
    tests = db.query(Test).filter(Test.deleted_at.is_(None)).all()
    pub_diff_counter: Counter = Counter()
    all_vis_counter: Counter = Counter()
    updated = 0

    for test in tests:
        if test.visibility != TestVisibility.PERSONAL_PRACTICE:
            new_vis = TestVisibility.CLASS if test.class_id is not None else TestVisibility.PUBLIC
            if test.visibility != new_vis:
                test.visibility = new_vis
                updated += 1
        all_vis_counter[test.visibility.value] += 1

        if not test.difficulty_override:
            diff_level, bmin, bmax = calibrate_test(test, db)
            test.difficulty_level = diff_level
            test.target_band_min = bmin
            test.target_band_max = bmax
            updated += 1

        if test.visibility == TestVisibility.PUBLIC and test.status == TestStatus.PUBLISHED:
            pub_diff_counter[test.difficulty_level.value if test.difficulty_level else "none"] += 1

    db.flush()
    return {
        "total_tests": len(tests),
        "visibility_counts": dict(all_vis_counter),
        "published_public_difficulty": dict(sorted(pub_diff_counter.items())),
        "updated_fields": updated,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Backfill Unified IELTS Content Bank columns.")
    parser.add_argument("--dry-run", action="store_true", help="Compute changes without committing.")
    args = parser.parse_args()

    db = SessionLocal()
    try:
        r1 = pass_1_content_scope(db)
        print(f"[PASS 1] content_scope: {r1}")

        r2 = pass_2_link_speaking_p3_to_p2(db)
        print(f"[PASS 2] speaking P3->P2: {r2}")

        r3 = pass_3_section_bundles(db)
        print(f"[PASS 3] section bundles: {r3}")

        r4 = pass_4_tests_visibility_and_difficulty(db)
        print(f"[PASS 4] tests visibility & difficulty: {r4}")

        if args.dry_run:
            db.rollback()
            print("\n[DRY-RUN] Rolled back cleanly. No DB changes committed.")
        else:
            db.commit()
            print("\n[SUCCESS] Backfill committed to PostgreSQL.")
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


if __name__ == "__main__":
    main()
