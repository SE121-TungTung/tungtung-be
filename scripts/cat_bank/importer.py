"""Idempotent importer from CAT JSON batch files into PostgreSQL question_bank."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List
from uuid import uuid4

BE_ROOT = Path(__file__).resolve().parents[2]
if str(BE_ROOT) not in sys.path:
    sys.path.insert(0, str(BE_ROOT))

from app.core.database import SessionLocal, engine
from app.models.test import (
    ContentStatus,
    DifficultyLevel,
    QuestionBank,
    QuestionType,
    SkillArea,
)
from app.services.adaptive_quiz.cat_bank_service import (
    infer_initial_irt,
    normalize_cat_options,
    normalize_question_text,
)
from scripts.cat_bank.validator import get_b_tier, load_batch_files, validate_items

engine.echo = False


def _difficulty_from_b(b: float) -> DifficultyLevel:
    if b < -1.5:
        return DifficultyLevel.VERY_EASY
    if b < -0.5:
        return DifficultyLevel.EASY
    if b < 0.5:
        return DifficultyLevel.MEDIUM
    if b < 1.5:
        return DifficultyLevel.HARD
    return DifficultyLevel.VERY_HARD


def import_items_to_db(items: List[Dict[str, Any]], *, batch_label: str = "cat_bank_v1") -> Dict[str, Any]:
    db = SessionLocal()
    now = datetime.now(timezone.utc)
    inserted = 0
    updated = 0
    by_skill: Dict[str, int] = {}
    by_skill_tier: Dict[str, Dict[str, int]] = {}

    try:
        existing_rows = db.query(QuestionBank).filter(QuestionBank.deleted_at.is_(None)).all()
        by_key = {}
        for q in existing_rows:
            s_val = (q.skill_area.value if hasattr(q.skill_area, "value") else str(q.skill_area)).lower()
            by_key[(s_val, normalize_question_text(q.question_text))] = q

        for item in items:
            skill = str(item["skill_area"]).strip().lower()
            qtype = str(item["question_type"]).strip().lower()
            qtext = str(item["question_text"]).strip()
            norm_key = (skill, normalize_question_text(qtext))

            init_a, init_b, init_c = infer_initial_irt(item.get("difficulty_level"), qtype)
            a_val = float(item.get("irt_discrimination", init_a))
            b_val = float(item.get("irt_difficulty", init_b))
            c_val = float(item.get("irt_guessing", init_c))
            options = normalize_cat_options(item.get("options"), qtype)
            diff_enum = _difficulty_from_b(b_val)

            meta: Dict[str, Any] = {
                "batch_id": item.get("batch_id") or batch_label,
            }
            if item.get("passage_title"):
                meta["passage_title"] = str(item["passage_title"]).strip()
            if item.get("instructions"):
                meta["instructions"] = str(item["instructions"]).strip()
            if item.get("grammar_tip"):
                meta["grammar_tip"] = str(item["grammar_tip"]).strip()
            if item.get("target_word"):
                meta["target_word"] = str(item["target_word"]).strip()
            if item.get("tts_voice"):
                meta["tts_voice"] = str(item["tts_voice"]).strip()
            if skill == "listening":
                if item.get("transcript") or item.get("passage_text"):
                    meta["transcript"] = str(item.get("transcript") or item.get("passage_text")).strip()
            else:
                if item.get("passage_text"):
                    meta["passage_text"] = str(item["passage_text"]).strip()

            existing = by_key.get(norm_key)
            if existing is not None:
                existing.title = str(item["title"]).strip()
                existing.question_type = QuestionType(qtype)
                existing.difficulty_level = diff_enum
                existing.options = options if options else None
                existing.correct_answer = str(item["correct_answer"]).strip()
                existing.explanation = str(item.get("explanation") or "").strip() or None
                if item.get("audio_url"):
                    existing.audio_url = str(item["audio_url"]).strip()
                merged_meta = dict(existing.extra_metadata or {})
                merged_meta.update(meta)
                existing.extra_metadata = merged_meta
                existing.irt_discrimination = round(a_val, 4)
                existing.irt_difficulty = round(b_val, 4)
                existing.irt_guessing = round(c_val, 4)
                existing.irt_calibrated = True
                existing.irt_calibrated_at = now
                existing.is_cat_eligible = True
                updated += 1
            else:
                new_q = QuestionBank(
                    id=uuid4(),
                    title=str(item["title"]).strip(),
                    question_text=qtext,
                    question_type=QuestionType(qtype),
                    skill_area=SkillArea(skill),
                    difficulty_level=diff_enum,
                    options=options if options else None,
                    correct_answer=str(item["correct_answer"]).strip(),
                    explanation=str(item.get("explanation") or "").strip() or None,
                    audio_url=str(item.get("audio_url") or "").strip() or None,
                    points=1.0,
                    usage_count=0,
                    status=ContentStatus.ACTIVE,
                    extra_metadata=meta,
                    irt_discrimination=round(a_val, 4),
                    irt_difficulty=round(b_val, 4),
                    irt_guessing=round(c_val, 4),
                    irt_calibrated=True,
                    irt_calibrated_at=now,
                    is_cat_eligible=True,
                )
                db.add(new_q)
                by_key[norm_key] = new_q
                inserted += 1

            by_skill[skill] = by_skill.get(skill, 0) + 1
            tier = get_b_tier(b_val) or "other"
            by_skill_tier.setdefault(skill, {})[tier] = by_skill_tier.get(skill, {}).get(tier, 0) + 1

        db.commit()
        return {
            "inserted": inserted,
            "updated": updated,
            "total_processed": len(items),
            "by_skill": by_skill,
            "by_skill_tier": by_skill_tier,
        }
    finally:
        db.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate and import CAT JSON batches into DB")
    parser.add_argument("--input-dir", type=Path, default=BE_ROOT / "data" / "private_cat_bank")
    parser.add_argument("--file", type=Path, default=None)
    parser.add_argument("--require-audio", action="store_true")
    parser.add_argument("--skip-validation", action="store_true")
    args = parser.parse_args()

    paths = [args.file] if args.file else sorted(args.input_dir.glob("batch_*.json"))
    if not paths:
        print("No input batch files found.")
        return 1

    items = load_batch_files(paths)
    if not args.skip_validation:
        report = validate_items(items, require_audio_for_listening=args.require_audio)
        if not report["valid"]:
            print("Validation FAILED — aborting import:")
            print(json.dumps(report, indent=2, ensure_ascii=False))
            return 1

    summary = import_items_to_db(items)
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
