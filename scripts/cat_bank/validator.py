"""Strict validator for CAT question bank JSON batches."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import httpx

BE_ROOT = Path(__file__).resolve().parents[2]
if str(BE_ROOT) not in sys.path:
    sys.path.insert(0, str(BE_ROOT))

from app.services.adaptive_quiz.cat_bank_service import (
    HARD_ERROR_FLAGS,
    normalize_question_text,
    validate_cat_item_dict,
)

TIER_SPECS: List[Tuple[str, float, float]] = [
    ("tier1_very_easy", -2.5, -1.5),
    ("tier2_easy", -1.5, -0.5),
    ("tier3_medium", -0.5, 0.5),
    ("tier4_hard", 0.5, 1.5),
    ("tier5_very_hard", 1.5, 2.5),
]


def get_b_tier(b_val: float) -> Optional[str]:
    for idx, (name, lo, hi) in enumerate(TIER_SPECS):
        is_last = idx == len(TIER_SPECS) - 1
        if (lo <= b_val < hi) or (is_last and lo <= b_val <= hi):
            return name
    return None


def validate_items(
    items: List[Dict[str, Any]],
    *,
    require_audio_for_listening: bool = False,
    verify_audio_http: bool = False,
) -> Dict[str, Any]:
    """Validate a collection of CAT items. Returns structured summary and errors."""
    errors: List[str] = []
    warnings: List[str] = []
    seen_keys: Set[Tuple[str, str]] = set()
    by_skill: Dict[str, int] = {}
    by_skill_tier: Dict[str, Dict[str, int]] = {}
    audio_urls_to_check: List[Tuple[int, str]] = []

    for idx, item in enumerate(items, start=1):
        flags = validate_cat_item_dict(item)
        blocking = [f for f in flags if f in HARD_ERROR_FLAGS]
        if blocking:
            errors.append(f"Item #{idx} ({item.get('title', 'untitled')}): {blocking}")

        skill = str(item.get("skill_area") or "").strip().lower()
        qtext = normalize_question_text(str(item.get("question_text") or ""))
        dedupe_key = (skill, qtext)
        if qtext:
            if dedupe_key in seen_keys:
                errors.append(f"Item #{idx}: duplicate ({skill}) question_text")
            else:
                seen_keys.add(dedupe_key)

        by_skill[skill] = by_skill.get(skill, 0) + 1
        by_skill_tier.setdefault(skill, {name: 0 for name, _, _ in TIER_SPECS})

        b_raw = item.get("irt_difficulty")
        if b_raw is not None:
            try:
                tier = get_b_tier(float(b_raw))
                if tier:
                    by_skill_tier[skill][tier] += 1
                else:
                    warnings.append(f"Item #{idx}: irt_difficulty={b_raw} outside [-2.5, 2.5]")
            except (TypeError, ValueError):
                errors.append(f"Item #{idx}: invalid irt_difficulty={b_raw}")
        else:
            warnings.append(f"Item #{idx}: missing irt_difficulty")

        if skill == "listening":
            audio_url = str(item.get("audio_url") or "").strip()
            if require_audio_for_listening and not audio_url:
                errors.append(f"Item #{idx} ({item.get('title', '')}): missing audio_url")
            elif verify_audio_http and audio_url:
                audio_urls_to_check.append((idx, audio_url))

        soft = [f for f in flags if f not in HARD_ERROR_FLAGS]
        if soft and not (skill == "listening" and not require_audio_for_listening and soft == ["MISSING_AUDIO"]):
            warnings.append(f"Item #{idx} ({item.get('title', '')}): {soft}")

    if verify_audio_http and audio_urls_to_check:
        with httpx.Client(timeout=15.0, follow_redirects=True) as client:
            for idx, url in audio_urls_to_check:
                try:
                    resp = client.head(url)
                    if resp.status_code != 200:
                        errors.append(f"Item #{idx}: audio URL returned HTTP {resp.status_code} ({url})")
                except Exception as exc:
                    errors.append(f"Item #{idx}: audio URL failed ({exc})")

    return {
        "valid": len(errors) == 0,
        "total": len(items),
        "by_skill": by_skill,
        "by_skill_tier": by_skill_tier,
        "error_count": len(errors),
        "warning_count": len(warnings),
        "errors": errors[:50],
        "warnings": warnings[:50],
    }


def load_batch_files(paths: List[Path]) -> List[Dict[str, Any]]:
    combined: List[Dict[str, Any]] = []
    for p in paths:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, list):
            combined.extend(data)
        elif isinstance(data, dict) and isinstance(data.get("items"), list):
            combined.extend(data["items"])
    return combined


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate CAT question bank JSON batches")
    parser.add_argument("--input-dir", type=Path, default=BE_ROOT / "data" / "private_cat_bank")
    parser.add_argument("--file", type=Path, default=None)
    parser.add_argument("--require-audio", action="store_true")
    parser.add_argument("--verify-audio", action="store_true")
    args = parser.parse_args()

    paths = [args.file] if args.file else sorted(args.input_dir.glob("batch_*.json"))
    if not paths:
        print("No batch files found.")
        return 1

    items = load_batch_files(paths)
    report = validate_items(
        items,
        require_audio_for_listening=args.require_audio or args.verify_audio,
        verify_audio_http=args.verify_audio,
    )
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if report["valid"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
