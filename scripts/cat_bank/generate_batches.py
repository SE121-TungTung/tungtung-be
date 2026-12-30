"""Generate 500 calibrated CAT questions (10 batches x 50) via Gemini Flash.

Outputs into gitignored `tungtung-be/data/private_cat_bank/batch_01.json`..`batch_10.json`.
Each batch is built in 5 sub-chunks of 10 items (1 chunk per difficulty tier b in [-2.5, +2.5])
with strict schema validation, deduplication, and incremental checkpointing.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Set, Tuple

BE_ROOT = Path(__file__).resolve().parents[2]
if str(BE_ROOT) not in sys.path:
    sys.path.insert(0, str(BE_ROOT))

from app.services.adaptive_quiz.cat_bank_service import (
    HARD_ERROR_FLAGS,
    normalize_cat_options,
    normalize_question_text,
    validate_cat_item_dict,
)
from app.services.infra.gemini_client import call_gemini_multimodal_json

OUTPUT_DIR = BE_ROOT / "data" / "private_cat_bank"

BATCH_SPECS: List[Dict[str, Any]] = [
    {"batch": 1, "skill": "reading", "types": ["multiple_choice", "true_false_not_given"], "themes": "environment, urban planning, renewable energy, marine biology, architecture"},
    {"batch": 2, "skill": "reading", "types": ["yes_no_not_given", "multiple_choice"], "themes": "psychology, education, public health, economics, neuroscience"},
    {"batch": 3, "skill": "reading", "types": ["matching_headings", "sentence_completion", "multiple_choice"], "themes": "history, archaeology, linguistics, astronomy, materials science"},
    {"batch": 4, "skill": "listening", "types": ["multiple_choice", "sentence_completion"], "themes": "library orientation, travel booking, campus housing, sports club, clinic appointment"},
    {"batch": 5, "skill": "listening", "types": ["multiple_choice", "note_completion"], "themes": "museum tour, community festival, job interview, university lecture, workshop briefing"},
    {"batch": 6, "skill": "listening", "types": ["multiple_choice", "matching_features", "sentence_completion"], "themes": "academic tutorial, climate seminar, business case study, research presentation, radio interview"},
    {"batch": 7, "skill": "grammar", "types": ["multiple_choice", "sentence_completion"], "themes": "tenses, conditionals, passive voice, modals, subject-verb agreement, articles"},
    {"batch": 8, "skill": "grammar", "types": ["multiple_choice", "sentence_completion"], "themes": "relative clauses, participle clauses, inversion, cleft sentences, reported speech, subjunctive"},
    {"batch": 9, "skill": "vocabulary", "types": ["multiple_choice", "sentence_completion"], "themes": "academic collocations, phrasal verbs, education, work, environment, technology"},
    {"batch": 10, "skill": "vocabulary", "types": ["multiple_choice", "sentence_completion"], "themes": "AWL synonyms in context, nuance & register, economics, science, governance, culture"},
]

TIERS: List[Tuple[str, float, float, str, float]] = [
    ("very_easy", -2.5, -1.5, "CEFR A2 / IELTS 3.5-4.5", 1.0),
    ("easy", -1.5, -0.5, "CEFR B1 / IELTS 4.5-5.5", 1.15),
    ("medium", -0.5, 0.5, "CEFR B2 / IELTS 5.5-6.5", 1.3),
    ("hard", 0.5, 1.5, "CEFR C1 / IELTS 6.5-7.5", 1.45),
    ("very_hard", 1.5, 2.5, "CEFR C2 / IELTS 7.5-9.0", 1.6),
]


def _build_chunk_prompt(
    *,
    batch_spec: Dict[str, Any],
    tier_name: str,
    b_lo: float,
    b_hi: float,
    cefr_label: str,
    a_base: float,
    count: int,
    avoid_titles: List[str],
    chunk_seed_idx: int,
) -> str:
    skill = batch_spec["skill"]
    types_str = ", ".join(batch_spec["types"])
    avoid_str = "; ".join(avoid_titles[-20:]) if avoid_titles else "none"

    if skill == "reading":
        skill_rules = (
            "Each item MUST have a unique self-contained academic/semi-academic `passage_title` and "
            "`passage_text` (90-160 words). The answer must be unambiguously verifiable from `passage_text`. "
            "Include a short quote in `explanation`."
        )
    elif skill == "listening":
        skill_rules = (
            "Each item MUST have a realistic spoken `transcript` (55-120 words, natural English dialogue or monologue; "
            "DO NOT put labels like '[Audio]'). Leave `passage_text` empty/omitted. "
            "The answer must be clearly stated or implied in `transcript`. "
            "For `sentence_completion` or `note_completion`, `question_text` MUST contain `_______` for a 1-2 word exact answer from the transcript."
        )
    elif skill == "grammar":
        skill_rules = (
            "Focus on English grammar accuracy. Each item has a clear sentence with `_______` blank or error question, "
            "and a concise `grammar_tip` (1 sentence). For `multiple_choice`, exactly ONE option is grammatically correct."
        )
    else:
        skill_rules = (
            "Focus on English vocabulary (collocations, AWL academic words, context synonyms, phrasal verbs). "
            "Include `target_word`. For `multiple_choice`, distractors must be plausible same-part-of-speech words "
            "with clearly wrong collocation or meaning in context."
        )

    return f"""You are a senior IELTS psychometric item writer. Generate EXACTLY {count} original, high-quality, unambiguous CAT assessment items.

TARGET SPEC:
- skill_area: "{skill}"
- allowed question_type values (mix them naturally): [{types_str}]
- difficulty_level: "{tier_name}" ({cefr_label})
- irt_difficulty (b): spread evenly inside [{b_lo}, {b_hi - 0.05:.2f}] (e.g. step across the interval)
- irt_discrimination (a): around {a_base} (+/- 0.12)
- themes (vary topics across items, seed {chunk_seed_idx}): {batch_spec['themes']}
- DO NOT reuse or closely mimic these existing titles/topics: {avoid_str}

SKILL-SPECIFIC RULES:
{skill_rules}

STRICT JSON FORMAT — return a JSON array of {count} objects ONLY (no markdown, no prose):
[
  {{
    "title": "Short unique title (4-8 words)",
    "skill_area": "{skill}",
    "question_type": "multiple_choice",
    "difficulty_level": "{tier_name}",
    "passage_title": "Optional title for reading",
    "passage_text": "Required for reading (90-160 words), null for others",
    "transcript": "Required for listening (55-120 words), null for others",
    "question_text": "Clear unambiguous prompt",
    "options": [{{"id":"A","text":"..."}},{{"id":"B","text":"..."}},{{"id":"C","text":"..."}},{{"id":"D","text":"..."}}],
    "correct_answer": "A",
    "explanation": "Concise evidence-based explanation",
    "grammar_tip": "Optional short tip for grammar",
    "target_word": "Optional word/collocation for vocabulary",
    "irt_discrimination": {a_base},
    "irt_difficulty": {round((b_lo + b_hi) / 2, 2)},
    "irt_guessing": 0.25
  }}
]

OPTION RULES:
- For `multiple_choice`: 4 options with ids A, B, C, D. `correct_answer` is "A", "B", "C", or "D".
- For `true_false_not_given`: options [{{"id":"TRUE","text":"True"}},{{"id":"FALSE","text":"False"}},{{"id":"NOT GIVEN","text":"Not Given"}}], `irt_guessing`: 0.3333.
- For `yes_no_not_given`: options [{{"id":"YES","text":"Yes"}},{{"id":"NO","text":"No"}},{{"id":"NOT GIVEN","text":"Not Given"}}], `irt_guessing`: 0.3333.
- For `matching_headings` or `matching_features`: 4-5 distinct options (id A..E), `irt_guessing`: 0.20.
- For `sentence_completion` or `note_completion`: options [], `correct_answer` is a 1-2 word exact phrase, `irt_guessing`: 0.0.
- For `grammar` / `vocabulary` `sentence_completion`: give a clear base word hint in parentheses at the end e.g. "(decide)".
"""


def _clean_item(raw: Dict[str, Any], skill: str, tier_name: str, b_lo: float, b_hi: float, a_base: float, idx_in_tier: int, batch_id: str) -> Dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    qtype = str(raw.get("question_type") or "multiple_choice").strip().lower()
    options = normalize_cat_options(raw.get("options"), qtype)
    # Assign clean evenly distributed b inside the tier so the histogram is strictly balanced
    target_b = round(b_lo + ((idx_in_tier + 0.5) / 10.0) * (b_hi - b_lo), 2)
    if target_b > 2.5:
        target_b = 2.48
    if qtype in {"true_false_not_given", "yes_no_not_given"}:
        c_val = 0.3333
    elif qtype in {"matching_headings", "matching_information", "matching_features"}:
        c_val = 0.2
    elif qtype in {"sentence_completion", "note_completion", "summary_completion", "short_answer"}:
        c_val = 0.0
    else:
        c_val = 0.25

    try:
        a_val = float(raw.get("irt_discrimination") or a_base)
    except (TypeError, ValueError):
        a_val = a_base
    a_val = round(max(0.85, min(2.0, a_val)), 2)

    item: Dict[str, Any] = {
        "batch_id": batch_id,
        "title": str(raw.get("title") or "").strip(),
        "skill_area": skill,
        "question_type": qtype,
        "difficulty_level": tier_name,
        "question_text": str(raw.get("question_text") or "").strip(),
        "options": options,
        "correct_answer": str(raw.get("correct_answer") or "").strip(),
        "explanation": str(raw.get("explanation") or "").strip() or None,
        "irt_discrimination": a_val,
        "irt_difficulty": target_b,
        "irt_guessing": c_val,
    }
    if skill == "reading":
        item["passage_title"] = str(raw.get("passage_title") or item["title"]).strip()
        item["passage_text"] = str(raw.get("passage_text") or "").strip()
    elif skill == "listening":
        item["transcript"] = str(raw.get("transcript") or raw.get("passage_text") or "").strip()
    if raw.get("grammar_tip"):
        item["grammar_tip"] = str(raw["grammar_tip"]).strip()
    if raw.get("target_word"):
        item["target_word"] = str(raw["target_word"]).strip()

    flags = validate_cat_item_dict(item)
    if any(f in HARD_ERROR_FLAGS for f in flags):
        return None
    if skill == "reading" and "MISSING_PASSAGE" in flags:
        return None
    if skill == "listening" and not item.get("transcript"):
        return None
    return item


async def generate_batch(
    spec: Dict[str, Any],
    global_seen: Set[Tuple[str, str]],
    *,
    per_tier: int = 10,
) -> Path:
    batch_num = spec["batch"]
    batch_id = f"batch_{batch_num:02d}"
    out_path = OUTPUT_DIR / f"{batch_id}.json"
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    existing_items: List[Dict[str, Any]] = []
    if out_path.exists():
        existing_items = json.loads(out_path.read_text(encoding="utf-8"))
        for it in existing_items:
            global_seen.add((it["skill_area"], normalize_question_text(it["question_text"])))

    skill = spec["skill"]
    avoid_titles = [it.get("title", "") for it in existing_items]

    for tier_idx, (tier_name, b_lo, b_hi, cefr_label, a_base) in enumerate(TIERS):
        tier_items = [it for it in existing_items if it.get("difficulty_level") == tier_name]
        needed = per_tier - len(tier_items)
        attempts = 0
        while needed > 0 and attempts < 4:
            attempts += 1
            ask_count = min(needed, 10)
            prompt = _build_chunk_prompt(
                batch_spec=spec,
                tier_name=tier_name,
                b_lo=b_lo,
                b_hi=b_hi,
                cefr_label=cefr_label,
                a_base=a_base,
                count=ask_count,
                avoid_titles=avoid_titles,
                chunk_seed_idx=batch_num * 100 + tier_idx * 10 + attempts,
            )
            try:
                raw_resp = await call_gemini_multimodal_json(
                    prompt,
                    temperature=0.75,
                    timeout=90.0,
                    max_output_tokens=8192,
                )
            except Exception as exc:
                print(f"[WARN] {batch_id} {tier_name} attempt {attempts} failed: {exc}", flush=True)
                await asyncio.sleep(2.5 * attempts)
                continue

            candidates = raw_resp if isinstance(raw_resp, list) else (raw_resp.get("items", []) if isinstance(raw_resp, dict) else [])
            added_now = 0
            for raw in candidates:
                if len(tier_items) >= per_tier:
                    break
                cleaned = _clean_item(raw, skill, tier_name, b_lo, b_hi, a_base, len(tier_items), batch_id)
                if not cleaned:
                    continue
                key = (skill, normalize_question_text(cleaned["question_text"]))
                if not key[1] or key in global_seen:
                    continue
                global_seen.add(key)
                tier_items.append(cleaned)
                existing_items.append(cleaned)
                avoid_titles.append(cleaned["title"])
                added_now += 1

            needed = per_tier - len(tier_items)
            out_path.write_text(json.dumps(existing_items, indent=2, ensure_ascii=False), encoding="utf-8")
            print(f"[{batch_id}] {skill} {tier_name}: +{added_now} ({len(tier_items)}/{per_tier})", flush=True)
            await asyncio.sleep(1.0)

    print(f"DONE {batch_id}: total={len(existing_items)} items -> {out_path}", flush=True)
    return out_path


async def main_async(batches: List[int], per_tier: int) -> int:
    global_seen: Set[Tuple[str, str]] = set()
    # Preload any already-generated batches for cross-batch dedupe
    if OUTPUT_DIR.exists():
        for p in sorted(OUTPUT_DIR.glob("batch_*.json")):
            try:
                for it in json.loads(p.read_text(encoding="utf-8")):
                    global_seen.add((it["skill_area"], normalize_question_text(it["question_text"])))
            except Exception:
                pass

    selected = [s for s in BATCH_SPECS if s["batch"] in batches]
    for spec in selected:
        await generate_batch(spec, global_seen, per_tier=per_tier)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate CAT batches into data/private_cat_bank/")
    parser.add_argument("--batches", type=str, default="1-10", help="e.g. 1-10 or 1,2,3")
    parser.add_argument("--per-tier", type=int, default=10)
    args = parser.parse_args()

    selected: List[int] = []
    for part in args.batches.split(","):
        part = part.strip()
        if "-" in part:
            lo, hi = part.split("-", 1)
            selected.extend(range(int(lo), int(hi) + 1))
        else:
            selected.append(int(part))
    return asyncio.run(main_async(sorted(set(selected)), args.per_tier))


if __name__ == "__main__":
    raise SystemExit(main())
