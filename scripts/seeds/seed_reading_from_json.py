"""Seed IELTS Reading tests into PostgreSQL directly from local structured JSON files."""

import argparse
import json
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List

from dotenv import load_dotenv

BE_ROOT = Path(__file__).resolve().parents[2]
if str(BE_ROOT) not in sys.path:
    sys.path.insert(0, str(BE_ROOT))

load_dotenv(BE_ROOT / ".env")

import logging

logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

from app.core.database import SessionLocal
from app.models.academic import Course
from app.models.test import (
    ContentPassage,
    ContentStatus,
    DifficultyLevel,
    QuestionBank,
    QuestionGroup,
    QuestionType,
    SkillArea,
    Test,
    TestQuestion,
    TestSection,
    TestSectionPart,
    TestStatus,
    TestType,
)
from app.models.user import User


def delete_existing_tests_by_title(db, titles: List[str]) -> None:
    """Idempotently delete tests matching exact target titles without touching any other tests."""
    existing = db.query(Test).filter(Test.title.in_(titles)).all()
    for test_obj in existing:
        print(f"[*] Removing existing test '{test_obj.title}' for clean re-seed...")
        tqs = db.query(TestQuestion).filter(TestQuestion.test_id == test_obj.id).all()
        q_ids = [tq.question_id for tq in tqs]
        for tq in tqs:
            db.delete(tq)
        db.flush()

        for q_id in q_ids:
            qb = db.query(QuestionBank).filter(QuestionBank.id == q_id).first()
            if qb:
                db.delete(qb)
        db.flush()

        for sec in test_obj.sections:
            for part in sec.parts:
                for grp in part.question_groups:
                    db.delete(grp)
                db.flush()
                passage_id = part.passage_id
                db.delete(part)
                db.flush()
                if passage_id:
                    passage = db.query(ContentPassage).filter(ContentPassage.id == passage_id).first()
                    if passage:
                        db.delete(passage)
            db.delete(sec)
        db.delete(test_obj)
    db.commit()


def validate_test_payload(payload: Dict[str, Any]) -> None:
    """Strict pre-seed validation so no passages or questions are missing."""
    title = str(payload.get("title") or "").strip()
    if not title:
        raise ValueError("Test payload missing title")

    passages = payload.get("passages") or []
    if len(passages) != 3:
        raise ValueError(f"Expected 3 passages in '{title}', got {len(passages)}")

    seen_orders: List[int] = []
    for p_idx, passage in enumerate(passages, 1):
        content = str(passage.get("content") or "").strip()
        if len(content) < 1500:
            raise ValueError(f"Passage {p_idx} in '{title}' looks truncated ({len(content)} chars)")

        groups = passage.get("question_groups") or []
        if not groups:
            raise ValueError(f"Passage {p_idx} in '{title}' has no question_groups")

        for g_idx, grp in enumerate(groups, 1):
            q_type_val = str(grp.get("question_type") or "").strip()
            QuestionType(q_type_val)  # validates enum value
            questions = grp.get("questions") or []
            if not questions:
                raise ValueError(f"Passage {p_idx} group {g_idx} in '{title}' has 0 questions")

            for q in questions:
                order_num = int(q["order_number"])
                seen_orders.append(order_num)
                if not str(q.get("question_text") or "").strip():
                    raise ValueError(f"Q{order_num} in '{title}' has empty question_text")
                if not str(q.get("correct_answer") or "").strip():
                    raise ValueError(f"Q{order_num} in '{title}' has empty correct_answer")

    expected = list(range(1, 41))
    if sorted(seen_orders) != expected:
        raise ValueError(
            f"Questions in '{title}' are not contiguous 1..40: got {sorted(seen_orders)}"
        )


def resolve_difficulty(passage_number: int) -> DifficultyLevel:
    if passage_number == 1:
        return DifficultyLevel.EASY
    if passage_number == 2:
        return DifficultyLevel.MEDIUM
    return DifficultyLevel.HARD


def seed_single_test(db, payload: Dict[str, Any], admin_id, course_id) -> None:
    title = payload["title"]
    total_points = Decimal(str(payload.get("total_points", "40.0")))
    time_limit = int(payload.get("time_limit_minutes", 60))

    test_obj = Test(
        title=title,
        description=payload.get("description")
        or "Official IELTS Academic Reading practice test (3 passages, 40 questions, 60 minutes).",
        instructions=payload.get("instructions")
        or "Read the three passages and answer all 40 questions within 60 minutes.",
        total_points=total_points,
        time_limit_minutes=time_limit,
        passing_score=Decimal(str(payload.get("passing_score", "20.0"))),
        max_attempts=int(payload.get("max_attempts", 999)),
        status=TestStatus.PUBLISHED,
        created_by=admin_id,
        course_id=course_id,
        test_type=TestType.IELTS_FULL,
        ai_grading_enabled=False,
        show_results_immediately=True,
    )
    db.add(test_obj)
    db.flush()

    sec = TestSection(
        test_id=test_obj.id,
        name="Reading Section",
        skill_area=SkillArea.READING,
        order_number=1,
        time_limit_minutes=time_limit,
        instructions="You should spend about 20 minutes on each of the three Reading Passages.",
    )
    db.add(sec)
    db.flush()

    seeded_count = 0
    for p_idx, passage_data in enumerate(payload["passages"], 1):
        p_content = passage_data["content"].strip()
        p_title = passage_data["title"].strip()
        full_passage_title = p_title if p_title.startswith("Passage ") else f"Passage {p_idx}: {p_title}"

        passage_row = ContentPassage(
            title=full_passage_title,
            content_type="reading_passage",
            text_content=p_content,
            word_count=len(p_content.split()),
            status=ContentStatus.ACTIVE,
            created_by=admin_id,
        )
        db.add(passage_row)
        db.flush()

        q_count_in_part = sum(len(g["questions"]) for g in passage_data["question_groups"])
        part = TestSectionPart(
            test_section_id=sec.id,
            name=full_passage_title,
            order_number=p_idx,
            passage_id=passage_row.id,
            instructions=passage_data.get("instructions")
            or f"You should spend about 20 minutes on Questions in Passage {p_idx}.",
            min_questions=q_count_in_part,
            max_questions=q_count_in_part,
        )
        db.add(part)
        db.flush()

        for g_idx, grp_data in enumerate(passage_data["question_groups"], 1):
            q_type = QuestionType(grp_data["question_type"])
            group_template = grp_data.get("group_template")
            group_meta = grp_data.get("group_metadata")

            q_group = QuestionGroup(
                part_id=part.id,
                name=grp_data.get("name") or f"Questions Group {g_idx}",
                order_number=g_idx,
                question_type=q_type,
                instructions=grp_data.get("instructions")
                or "Answer the questions based on the reading passage.",
                image_url=grp_data.get("image_url"),
            )
            db.add(q_group)
            db.flush()

            for local_idx, q_data in enumerate(grp_data["questions"], 1):
                extra_meta: Dict[str, Any] = {}
                if isinstance(q_data.get("extra_metadata"), dict):
                    extra_meta.update(q_data["extra_metadata"])
                if local_idx == 1 and isinstance(group_template, str) and group_template.strip():
                    extra_meta["group_template"] = group_template.strip()
                if local_idx == 1 and isinstance(group_meta, dict) and group_meta:
                    extra_meta["group_metadata"] = group_meta

                order_num = int(q_data["order_number"])
                qb = QuestionBank(
                    title=q_data.get("title") or f"{title} - Q{order_num}",
                    question_text=q_data["question_text"].strip(),
                    question_type=q_type,
                    skill_area=SkillArea.READING,
                    difficulty_level=resolve_difficulty(p_idx),
                    options=q_data.get("options"),
                    correct_answer=str(q_data["correct_answer"]).strip(),
                    explanation=q_data.get("explanation"),
                    extra_metadata=extra_meta or None,
                    points=Decimal("1.0"),
                    status=ContentStatus.ACTIVE,
                    created_by=admin_id,
                )
                db.add(qb)
                db.flush()

                tq = TestQuestion(
                    test_id=test_obj.id,
                    question_id=qb.id,
                    group_id=q_group.id,
                    order_number=order_num,
                    group_order_number=local_idx,
                    points=Decimal("1.0"),
                    required=True,
                )
                db.add(tq)
                seeded_count += 1

    print(f"[OK] Seeded '{title}': {len(payload['passages'])} passages, {seeded_count} questions.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed IELTS Reading tests from local JSON files.")
    parser.add_argument("--files", nargs="+", required=True, help="Paths to local structured JSON files")
    args = parser.parse_args()

    payloads: List[Dict[str, Any]] = []
    for raw_path in args.files:
        file_path = Path(raw_path)
        if not file_path.exists():
            raise FileNotFoundError(f"JSON file not found: {file_path}")
        payload = json.loads(file_path.read_text(encoding="utf-8"))
        validate_test_payload(payload)
        payloads.append(payload)

    db = SessionLocal()
    try:
        admin = db.query(User).filter(User.email == "admin@tungtung.edu.vn").first()
        if not admin:
            admin = db.query(User).first()
        if not admin:
            raise RuntimeError("No user found in database to assign as created_by")

        course = db.query(Course).first()
        titles = [p["title"] for p in payloads]
        delete_existing_tests_by_title(db, titles)

        for payload in payloads:
            seed_single_test(db, payload, admin.id, course.id if course else None)

        db.commit()
        print("[SUCCESS] All requested Reading JSON files seeded into PostgreSQL.")
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


if __name__ == "__main__":
    main()
