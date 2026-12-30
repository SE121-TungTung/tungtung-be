"""Calibrate IRT parameters for existing auto-gradable questions in question_bank.

NOTE: Hardcoded exam questions have been removed from the public repository.
Use `--input <path.json>` to import a private CAT batch (via scripts/cat_bank/importer.py),
or `--include-sample` for the tiny 10-item CI/dev smoke fixture.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import datetime, timezone
from pathlib import Path

BE_ROOT = Path(__file__).resolve().parents[2]
if str(BE_ROOT) not in sys.path:
    sys.path.insert(0, str(BE_ROOT))

from sqlalchemy import text
from app.core.database import SessionLocal, engine
from app.models.test import (
    ContentStatus,
    DifficultyLevel,
    QuestionBank,
    QuestionType,
    SkillArea,
)
from scripts.cat_bank.importer import import_items_to_db

engine.echo = False

DIFFICULTY_B_MAP = {
    DifficultyLevel.VERY_EASY: -2.0,
    DifficultyLevel.EASY: -1.0,
    DifficultyLevel.MEDIUM: 0.0,
    DifficultyLevel.HARD: 1.0,
    DifficultyLevel.VERY_HARD: 2.0,
}

DIFFICULTY_A_MAP = {
    DifficultyLevel.VERY_EASY: 1.0,
    DifficultyLevel.EASY: 1.1,
    DifficultyLevel.MEDIUM: 1.25,
    DifficultyLevel.HARD: 1.45,
    DifficultyLevel.VERY_HARD: 1.65,
}

GUESSING_MAP = {
    QuestionType.MULTIPLE_CHOICE: 0.25,
    QuestionType.TRUE_FALSE_NOT_GIVEN: 0.3333,
    QuestionType.YES_NO_NOT_GIVEN: 0.3333,
}

AUTO_GRADABLE_TYPES = [
    QuestionType.MULTIPLE_CHOICE,
    QuestionType.TRUE_FALSE_NOT_GIVEN,
    QuestionType.YES_NO_NOT_GIVEN,
]


def calibrate_existing_db_questions() -> None:
    db = SessionLocal()
    now = datetime.now(timezone.utc)
    try:
        questions = (
            db.query(QuestionBank)
            .filter(
                QuestionBank.deleted_at.is_(None),
                QuestionBank.status == ContentStatus.ACTIVE,
                QuestionBank.question_type.in_(AUTO_GRADABLE_TYPES),
            )
            .all()
        )

        updated_count = 0
        for q in questions:
            stats = db.execute(
                text(
                    """
                    SELECT count(*) as total,
                           count(*) FILTER (WHERE is_correct = true) as correct
                    FROM test_responses
                    WHERE question_id = :qid
                    """
                ),
                {"qid": str(q.id)},
            ).fetchone()

            total_resp = stats[0] if stats else 0
            correct_resp = stats[1] if stats else 0

            if total_resp >= 10:
                p_emp = max(0.05, min(0.95, correct_resp / total_resp))
                b_val = round(-math.log(p_emp / (1.0 - p_emp)), 4)
                a_val = round(1.0 + 0.5 * (1.0 - 4.0 * ((p_emp - 0.5) ** 2)), 4)
            else:
                level = q.difficulty_level or DifficultyLevel.MEDIUM
                b_val = round(DIFFICULTY_B_MAP.get(level, 0.0), 4)
                a_val = round(DIFFICULTY_A_MAP.get(level, 1.25), 4)

            c_val = round(GUESSING_MAP.get(q.question_type, 0.25), 4)
            q.irt_discrimination = a_val
            q.irt_difficulty = b_val
            q.irt_guessing = c_val
            q.irt_calibrated = True
            q.irt_calibrated_at = now
            q.is_cat_eligible = True
            updated_count += 1

        db.commit()
        print(f"Calibrated {updated_count} existing DB questions.")

        for sk in (SkillArea.READING, SkillArea.LISTENING, SkillArea.GRAMMAR, SkillArea.VOCABULARY):
            cnt = (
                db.query(QuestionBank)
                .filter(
                    QuestionBank.deleted_at.is_(None),
                    QuestionBank.is_cat_eligible == True,
                    QuestionBank.skill_area == sk,
                )
                .count()
            )
            print(f"  {sk.value}: {cnt} CAT-eligible")
    finally:
        db.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Calibrate IRT params and optionally import CAT JSON")
    parser.add_argument("--input", type=Path, default=None, help="Path to private CAT JSON batch file")
    parser.add_argument("--include-sample", action="store_true", help="Import the 10-item sample fixture")
    args = parser.parse_args()

    calibrate_existing_db_questions()

    import_path = args.input
    if import_path is None and args.include_sample:
        import_path = BE_ROOT / "scripts" / "cat_bank" / "sample_cat_10.json"

    if import_path is not None and import_path.exists():
        items = json.loads(import_path.read_text(encoding="utf-8"))
        summary = import_items_to_db(items, batch_label=import_path.stem)
        print("Imported:", json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
