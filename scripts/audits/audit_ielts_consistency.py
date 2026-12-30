r"""
Read-only audit (and optional safe fixer) for IELTS test & QuestionBank consistency.

Usage:
    .\venv\Scripts\python.exe scripts\audits\audit_ielts_consistency.py
    .\venv\Scripts\python.exe scripts\audits\audit_ielts_consistency.py --report path/to/report.md
    .\venv\Scripts\python.exe scripts\audits\audit_ielts_consistency.py --fix-safe --report path/to/report.md
"""

from __future__ import annotations

import argparse
import re
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

BE_ROOT = Path(__file__).resolve().parents[2]
if str(BE_ROOT) not in sys.path:
    sys.path.insert(0, str(BE_ROOT))

from sqlalchemy import func
from sqlalchemy.orm import Session, joinedload

from app.core.database import SessionLocal
from app.models.test import (
    ContentPassage,
    ContentScope,
    ContentStatus,
    QuestionBank,
    QuestionGroup,
    QuestionType,
    SkillArea,
    Test,
    TestAttempt,
    TestQuestion,
    TestSection,
    TestSectionPart,
    TestStatus,
    TestVisibility,
)

OBJECTIVE_TYPES = {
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
    QuestionType.DIAGRAM_LABELING,
}

MATCHING_TYPES = {
    QuestionType.MATCHING_HEADINGS,
    QuestionType.MATCHING_INFORMATION,
    QuestionType.MATCHING_FEATURES,
}

COMPLETION_TYPES = {
    QuestionType.SENTENCE_COMPLETION,
    QuestionType.SUMMARY_COMPLETION,
    QuestionType.NOTE_COMPLETION,
}

SHORT_COMPLETION_TYPES = COMPLETION_TYPES | {QuestionType.SHORT_ANSWER}

# Bidirectional UK <-> US spelling pairs (lowercase)
UK_US_PAIRS: list[tuple[str, str]] = [
    ("behaviour", "behavior"),
    ("behavioural", "behavioral"),
    ("behaviours", "behaviors"),
    ("colour", "color"),
    ("colours", "colors"),
    ("coloured", "colored"),
    ("favour", "favor"),
    ("favourite", "favorite"),
    ("harbour", "harbor"),
    ("honour", "honor"),
    ("labour", "labor"),
    ("neighbour", "neighbor"),
    ("neighbourhood", "neighborhood"),
    ("centre", "center"),
    ("centres", "centers"),
    ("metre", "meter"),
    ("metres", "meters"),
    ("kilometre", "kilometer"),
    ("kilometres", "kilometers"),
    ("litre", "liter"),
    ("theatre", "theater"),
    ("fibre", "fiber"),
    ("licence", "license"),
    ("defence", "defense"),
    ("offence", "offense"),
    ("programme", "program"),
    ("programmes", "programs"),
    ("organisation", "organization"),
    ("organisations", "organizations"),
    ("organise", "organize"),
    ("organised", "organized"),
    ("organising", "organizing"),
    ("realise", "realize"),
    ("realised", "realized"),
    ("recognise", "recognize"),
    ("recognised", "recognized"),
    ("summarise", "summarize"),
    ("emphasise", "emphasize"),
    ("fertiliser", "fertilizer"),
    ("fertilisers", "fertilizers"),
    ("analyse", "analyze"),
    ("analysed", "analyzed"),
    ("catalogue", "catalog"),
    ("travelling", "traveling"),
    ("travelled", "traveled"),
    ("traveller", "traveler"),
    ("travellers", "travelers"),
    ("cancelled", "canceled"),
    ("cancelling", "canceling"),
    ("modelling", "modeling"),
    ("labelled", "labeled"),
    ("labelling", "labeling"),
    ("counsellor", "counselor"),
    ("jewellery", "jewelry"),
    ("grey", "gray"),
    ("tyre", "tire"),
    ("tyres", "tires"),
    ("enrol", "enroll"),
    ("fulfil", "fulfill"),
    ("skilful", "skillful"),
    ("artefact", "artifact"),
    ("artefacts", "artifacts"),
    ("archaeology", "archeology"),
    ("archaeologist", "archeologist"),
    ("paediatric", "pediatric"),
    ("plough", "plow"),
]

UK_TO_US = {uk: us for uk, us in UK_US_PAIRS}
US_TO_UK = {us: uk for uk, us in UK_US_PAIRS}


def normalize_uk_us(word: str) -> str:
    low = word.lower()
    if low in UK_TO_US:
        return UK_TO_US[low]
    # Generic -ise -> -ize / -ised -> -ized / -ising -> -izing / -isation -> -ization
    if len(low) > 5 and low.endswith("isation"):
        return low[:-7] + "ization"
    if len(low) > 5 and low.endswith("isations"):
        return low[:-8] + "izations"
    if len(low) > 5 and low.endswith("ised"):
        return low[:-4] + "ized"
    if len(low) > 5 and low.endswith("ising"):
        return low[:-5] + "izing"
    if len(low) > 4 and low.endswith("ise"):
        return low[:-3] + "ize"
    if len(low) > 4 and low.endswith("ises"):
        return low[:-4] + "izes"
    if len(low) > 4 and low.endswith("iser"):
        return low[:-4] + "izer"
    if len(low) > 5 and low.endswith("isers"):
        return low[:-5] + "izers"
    return low


def alternate_uk_us_phrase(phrase: str) -> str | None:
    """Return UK<->US swapped version if any word changes, else None."""
    changed = False

    def swap(match: re.Match[str]) -> str:
        nonlocal changed
        w = match.group(0)
        low = w.lower()
        repl = UK_TO_US.get(low) or US_TO_UK.get(low)
        if repl is None and len(low) > 4:
            if low.endswith("ise"):
                repl = low[:-3] + "ize"
            elif low.endswith("ize"):
                repl = low[:-3] + "ise"
            elif low.endswith("iser"):
                repl = low[:-4] + "izer"
            elif low.endswith("izer"):
                repl = low[:-4] + "iser"
            elif low.endswith("ised"):
                repl = low[:-4] + "ized"
            elif low.endswith("ized"):
                repl = low[:-4] + "ised"
            elif low.endswith("ising"):
                repl = low[:-5] + "izing"
            elif low.endswith("izing"):
                repl = low[:-5] + "ising"
            elif low.endswith("isation"):
                repl = low[:-7] + "ization"
            elif low.endswith("ization"):
                repl = low[:-7] + "isation"
            elif low.endswith("ises"):
                repl = low[:-4] + "izes"
            elif low.endswith("izes"):
                repl = low[:-4] + "ises"
            elif low.endswith("isers"):
                repl = low[:-5] + "izers"
            elif low.endswith("izers"):
                repl = low[:-5] + "isers"
        if repl and repl != low:
            changed = True
            if w.isupper():
                return repl.upper()
            if w[0].isupper():
                return repl.capitalize()
            return repl
        return w

    swapped = re.sub(r"[A-Za-z]+", swap, phrase)
    return swapped if changed else None


def normalize_text_for_match(text: str) -> str:
    """Normalize text for locating completion answers inside passages/transcripts."""
    s = text.lower()
    # Collapse spelled-out hyphen sequences: b-a-t-t-e-n-b-u-r-g -> battenburg, f-r-e-9-9-2 -> fre992
    def collapse_spelled(m: re.Match[str]) -> str:
        return re.sub(r"[-\s]+", "", m.group(0))

    s = re.sub(r"\b(?:[a-z0-9]-){2,}[a-z0-9]\b", collapse_spelled, s)
    # Remove spaces between single-char tokens like "0 5 4 4 3 c h i 7 7 1" or "f r e 9 9 2"
    s = re.sub(r"\b(?:[a-z0-9]\s+){2,}[a-z0-9]\b", collapse_spelled, s)
    # Remove currency symbols and commas inside numbers: $49.99 -> 49.99, 1,200 -> 1200
    s = re.sub(r"[$£€¥]\s*", "", s)
    s = re.sub(r"(\d),(?=\d{3}(?!\d))", r"\1", s)
    # Replace punctuation (keeping decimal dots inside digits and hyphens in words) with spaces
    s = re.sub(r"(?<!\d)\.(?!\d)", " ", s)
    s = re.sub(r"[,;:!?\"'“”‘’()\[\]{}]+", " ", s)
    # Normalize UK/US spelling word by word
    words = [normalize_uk_us(w) for w in s.split()]
    return " ".join(words)


MONTH_MAP = {
    "january": "jan",
    "february": "feb",
    "march": "mar",
    "april": "apr",
    "may": "may",
    "june": "jun",
    "july": "jul",
    "august": "aug",
    "september": "sep",
    "october": "oct",
    "november": "nov",
    "december": "dec",
}


def _ordinal_suffix(day_str: str) -> str:
    try:
        d = int(day_str)
    except ValueError:
        return "th"
    if 11 <= d <= 13:
        return "th"
    return {1: "st", 2: "nd", 3: "rd"}.get(d % 10, "th")


def build_date_variants(ans: str) -> list[str]:
    """Generate simple IELTS date variants (e.g. '14th November' -> ['14 november', 'november 14', '14 nov'])."""
    low = ans.lower().strip()
    m1 = re.fullmatch(r"(\d{1,2})(?:st|nd|rd|th)?\s+([a-z]+)", low)
    m2 = re.fullmatch(r"([a-z]+)\s+(\d{1,2})(?:st|nd|rd|th)?", low)
    variants: list[str] = []
    if m1 and m1.group(2) in MONTH_MAP:
        day, mon = m1.group(1), m1.group(2)
        short = MONTH_MAP[mon]
        suf = _ordinal_suffix(day)
        variants.extend([f"{day} {mon}", f"{mon} {day}", f"{day} {short}", f"{short} {day}", f"{day}{suf} {mon}"])
    elif m2 and m2.group(1) in MONTH_MAP:
        mon, day = m2.group(1), m2.group(2)
        short = MONTH_MAP[mon]
        suf = _ordinal_suffix(day)
        variants.extend([f"{day} {mon}", f"{mon} {day}", f"{day} {short}", f"{short} {day}", f"{day}{suf} {mon}"])
    return list(dict.fromkeys(variants))


def _contains_whole_phrase(norm_cand: str, norm_text: str) -> bool:
    if not norm_cand or not norm_text:
        return False
    pattern = r"(?<![a-z0-9])" + re.escape(norm_cand) + r"(?![a-z0-9])"
    return re.search(pattern, norm_text) is not None


def _split_answer_alternatives(correct_answer: str) -> list[str]:
    # Split on | or / (while avoiding splitting numeric fractions/dates like 12/05)
    parts = [p.strip() for p in re.split(r"\s*\|\s*", correct_answer) if p.strip()]
    out: list[str] = []
    for p in parts:
        if "/" in p and not re.fullmatch(r"\d{1,2}/\d{1,2}(?:/\d{2,4})?", p):
            out.extend([s.strip() for s in p.split("/") if s.strip()])
        else:
            out.append(p)
    return out


def answer_found_in_text(correct_answer: str, text_raw: str) -> tuple[bool, str | None]:
    """
    Returns (found, note). If found via alternate UK/US form, note='uk_us:<alt>'.
    """
    if not correct_answer or not text_raw:
        return False, None

    norm_text = normalize_text_for_match(text_raw)
    raw_low_compact = re.sub(r"[^a-z0-9]", "", text_raw.lower())

    raw_alts = _split_answer_alternatives(correct_answer)
    if not raw_alts:
        return False, None

    for alt in raw_alts:
        # Clean optional parentheses like "(a) cat" -> check both
        candidates = [alt]
        stripped_parens = re.sub(r"\([^)]*\)", "", alt).strip()
        if stripped_parens and stripped_parens != alt:
            candidates.append(stripped_parens)
        # Date variants
        candidates.extend(build_date_variants(alt))

        for cand in candidates:
            norm_cand = normalize_text_for_match(cand)
            if not norm_cand:
                continue
            if _contains_whole_phrase(norm_cand, norm_text):
                # Check if exact raw lower is missing while UK/US swap exists
                if alt.lower() not in text_raw.lower():
                    swapped = alternate_uk_us_phrase(alt)
                    if swapped and swapped.lower() in text_raw.lower():
                        return True, f"uk_us:{swapped}"
                return True, None
            # Alphanumeric compact match (handles spelled-out codes like 05443CHI771, FRE992, X-ray)
            compact = re.sub(r"[^a-z0-9]", "", cand.lower())
            if len(compact) >= 4 and compact in raw_low_compact:
                return True, None
            # Hyphenated vs unhyphenated
            no_hyphen = norm_cand.replace("-", " ")
            if _contains_whole_phrase(no_hyphen, norm_text):
                return True, None
            # Handle ordinal stripped e.g. "14th" -> "14"
            deord = re.sub(r"\b(\d+)(?:st|nd|rd|th)\b", r"\1", norm_cand)
            if deord != norm_cand and _contains_whole_phrase(deord, norm_text):
                return True, None

    return False, None


def extract_option_keys(options: Any) -> set[str]:
    keys: set[str] = set()
    if isinstance(options, list):
        for item in options:
            if isinstance(item, dict):
                k = item.get("key") or item.get("id") or item.get("value") or item.get("label")
                if k is not None:
                    keys.add(str(k).strip().upper())
            elif isinstance(item, str):
                m = re.match(r"^\s*([A-Za-z0-9ivxIVX]+)\s*[.):-]", item)
                if m:
                    keys.add(m.group(1).upper())
    elif isinstance(options, dict):
        for k in options.keys():
            keys.add(str(k).strip().upper())
    return keys


def normalize_q_text(text: str | None) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def run_audit(db: Session, fix_safe: bool = False) -> dict[str, Any]:
    findings: dict[str, list[dict[str, Any]]] = defaultdict(list)
    fixes_applied: list[str] = []

    tests = (
        db.query(Test)
        .filter(
            Test.deleted_at.is_(None),
            Test.visibility == TestVisibility.PUBLIC,
        )
        .options(
            joinedload(Test.sections)
            .joinedload(TestSection.parts)
            .joinedload(TestSectionPart.passage),
            joinedload(Test.sections)
            .joinedload(TestSection.parts)
            .joinedload(TestSectionPart.question_groups)
            .joinedload(QuestionGroup.test_questions)
            .joinedload(TestQuestion.question),
        )
        .order_by(Test.created_at.asc())
        .all()
    )

    # Attempt counts per test
    attempt_counts: dict[Any, int] = dict(
        db.query(TestAttempt.test_id, func.count(TestAttempt.id))
        .filter(TestAttempt.deleted_at.is_(None))
        .group_by(TestAttempt.test_id)
        .all()
    )

    now = datetime.now(timezone.utc)
    seen_uk_us_qids: set[Any] = set()

    for test in tests:
        n_attempts = attempt_counts.get(test.id, 0)
        all_tqs: list[tuple[TestSection, TestSectionPart, QuestionGroup, TestQuestion, QuestionBank]] = []

        for sec in test.sections:
            if sec.deleted_at is not None:
                continue
            for part in sec.parts:
                if part.deleted_at is not None:
                    continue
                for grp in part.question_groups:
                    if grp.deleted_at is not None:
                        continue
                    for tq in grp.test_questions:
                        if tq.deleted_at is not None:
                            continue
                        if tq.question and tq.question.deleted_at is None:
                            all_tqs.append((sec, part, grp, tq, tq.question))

        # Rule 1: Leftover E2E Draft% draft tests with 0 questions & 0 attempts
        if (
            test.status == TestStatus.DRAFT
            and test.title.startswith("E2E Draft")
            and len(all_tqs) == 0
            and n_attempts == 0
        ):
            findings["01_e2e_draft_empty"].append({
                "test_id": str(test.id),
                "title": test.title,
                "status": test.status.value,
                "attempts": n_attempts,
                "questions": 0,
            })
            if fix_safe:
                test.deleted_at = now
                fixes_applied.append(f"Soft-deleted empty E2E Draft test: {test.title} ({test.id})")
            continue

        # Rule 10: total_points <= 0 on published or tests with questions
        if (test.total_points is None or float(test.total_points) <= 0) and (
            test.status in (TestStatus.PUBLISHED, TestStatus.ACTIVE) or len(all_tqs) > 0
        ):
            findings["10_non_positive_total_points"].append({
                "test_id": str(test.id),
                "title": test.title,
                "status": test.status.value,
                "total_points": float(test.total_points or 0),
                "questions": len(all_tqs),
            })

        missing_obj_answers_in_test = 0
        reported_parts_passage: set[Any] = set()
        reported_parts_audio: set[Any] = set()

        for sec, part, grp, tq, q in all_tqs:
            qtype = q.question_type
            ans = (q.correct_answer or "").strip()
            passage = part.passage or q.passage
            passage_text = (passage.text_content or "").strip() if passage else ""
            audio_url = (part.audio_url or q.audio_url or (passage.audio_url if passage else "") or "").strip()
            image_url = (q.image_url or grp.image_url or part.image_url or (passage.image_url if passage else "") or "").strip()

            # Rule 2: Missing correct_answer on objective questions
            if qtype in OBJECTIVE_TYPES and not ans:
                missing_obj_answers_in_test += 1
                findings["02_missing_correct_answer"].append({
                    "test_id": str(test.id),
                    "test_title": test.title,
                    "status": test.status.value,
                    "question_id": str(q.id),
                    "order": tq.order_number,
                    "question_type": qtype.value,
                    "question_text": (q.question_text or "")[:80],
                })

            # Rule 3: MCQ <2 options or invalid key
            if qtype == QuestionType.MULTIPLE_CHOICE:
                opts = q.options
                opt_keys = extract_option_keys(opts)
                n_opts = len(opts) if isinstance(opts, (list, dict)) else 0
                if n_opts < 2:
                    findings["03_mcq_invalid_options_or_key"].append({
                        "test_id": str(test.id),
                        "test_title": test.title,
                        "question_id": str(q.id),
                        "order": tq.order_number,
                        "reason": f"Only {n_opts} option(s)",
                        "answer": ans,
                    })
                elif ans and opt_keys:
                    # Support multi-answer "A, B" or "A|B" or "AB"
                    ans_parts = [p.strip().upper() for p in re.split(r"[,|;/\s]+", ans) if p.strip()]
                    invalid = [p for p in ans_parts if p not in opt_keys]
                    if invalid and len(ans) == 2 and ans[0].upper() in opt_keys and ans[1].upper() in opt_keys:
                        invalid = []
                    if invalid:
                        findings["03_mcq_invalid_options_or_key"].append({
                            "test_id": str(test.id),
                            "test_title": test.title,
                            "question_id": str(q.id),
                            "order": tq.order_number,
                            "reason": f"Invalid key(s) {invalid} not in {sorted(opt_keys)}",
                            "answer": ans,
                        })

            # Rule 4: Matching invalid key / missing options
            if qtype in MATCHING_TYPES:
                opts = q.options
                opt_keys = extract_option_keys(opts)
                n_opts = len(opts) if isinstance(opts, (list, dict)) else 0
                if n_opts == 0:
                    findings["04_matching_invalid_key"].append({
                        "test_id": str(test.id),
                        "test_title": test.title,
                        "question_id": str(q.id),
                        "order": tq.order_number,
                        "reason": "Missing options list",
                        "answer": ans,
                    })
                elif ans and opt_keys:
                    ans_parts = [p.strip().upper() for p in re.split(r"[,|;/\s]+", ans) if p.strip()]
                    invalid = [p for p in ans_parts if p not in opt_keys]
                    if invalid:
                        findings["04_matching_invalid_key"].append({
                            "test_id": str(test.id),
                            "test_title": test.title,
                            "question_id": str(q.id),
                            "order": tq.order_number,
                            "reason": f"Key(s) {invalid} not in {sorted(opt_keys)[:12]}",
                            "answer": ans,
                        })

            # Rule 5: Reading missing passage (<50 chars)
            if sec.skill_area == SkillArea.READING and part.id not in reported_parts_passage:
                if len(passage_text) < 50:
                    reported_parts_passage.add(part.id)
                    findings["05_reading_missing_passage"].append({
                        "test_id": str(test.id),
                        "test_title": test.title,
                        "part_id": str(part.id),
                        "part_name": part.name,
                        "text_len": len(passage_text),
                    })

            # Rule 6: Listening missing audio_url or transcript <50 chars
            if sec.skill_area == SkillArea.LISTENING and part.id not in reported_parts_audio:
                missing_reasons = []
                if not audio_url:
                    missing_reasons.append("missing audio_url")
                if len(passage_text) < 50:
                    missing_reasons.append(f"transcript_len={len(passage_text)}")
                if missing_reasons:
                    reported_parts_audio.add(part.id)
                    findings["06_listening_missing_audio_or_transcript"].append({
                        "test_id": str(test.id),
                        "test_title": test.title,
                        "part_id": str(part.id),
                        "part_name": part.name,
                        "reason": ", ".join(missing_reasons),
                    })

            # Rule 7: Writing Task 1 / Diagram Labeling missing image
            if qtype in (QuestionType.WRITING_TASK_1, QuestionType.DIAGRAM_LABELING) and not image_url:
                findings["07_missing_required_image"].append({
                    "test_id": str(test.id),
                    "test_title": test.title,
                    "status": test.status.value,
                    "question_id": str(q.id),
                    "order": tq.order_number,
                    "question_type": qtype.value,
                    "title": q.title,
                })

            # Rule 8: Completion {{N}} blank count mismatch
            if qtype in COMPLETION_TYPES:
                blanks = re.findall(r"\{\{\s*\d+\s*\}\}", q.question_text or "")
                if len(blanks) > 1 and ans:
                    ans_items = [a.strip() for a in ans.split("|") if a.strip()]
                    if len(ans_items) != len(blanks):
                        findings["08_completion_blank_mismatch"].append({
                            "test_id": str(test.id),
                            "test_title": test.title,
                            "question_id": str(q.id),
                            "order": tq.order_number,
                            "blanks": len(blanks),
                            "answers": len(ans_items),
                            "answer": ans,
                        })

            # Rule 9: Completion / Short Answer answer not found in passage/transcript
            if qtype in SHORT_COMPLETION_TYPES and ans and len(passage_text) >= 50:
                found, note = answer_found_in_text(ans, passage_text)
                if not found:
                    findings["09_answer_not_in_text"].append({
                        "test_id": str(test.id),
                        "test_title": test.title,
                        "skill": sec.skill_area.value,
                        "question_id": str(q.id),
                        "order": tq.order_number,
                        "question_type": qtype.value,
                        "answer": ans,
                        "passage_title": passage.title if passage else "",
                    })
                elif note and note.startswith("uk_us:") and q.id not in seen_uk_us_qids:
                    alt_form = note.split("uk_us:", 1)[1]
                    existing_alts_low = {a.lower() for a in _split_answer_alternatives(ans)}
                    if "|" not in ans and "/" not in ans and alt_form.lower() not in existing_alts_low:
                        seen_uk_us_qids.add(q.id)
                        findings["09b_uk_us_dual_candidate"].append({
                            "test_id": str(test.id),
                            "test_title": test.title,
                            "question_id": str(q.id),
                            "order": tq.order_number,
                            "current_answer": ans,
                            "suggested_answer": f"{ans} | {alt_form}",
                        })
                        if fix_safe:
                            q.correct_answer = f"{ans} | {alt_form}"
                            fixes_applied.append(
                                f"Added UK/US dual answer on {q.id}: '{ans}' -> '{q.correct_answer}'"
                            )

        # Safe fix: unpublish PUBLISHED tests with >= 5 missing objective answers ONLY if 0 attempts
        if test.status == TestStatus.PUBLISHED and missing_obj_answers_in_test >= 5:
            if n_attempts == 0:
                findings["02b_published_broken_unpublishable"].append({
                    "test_id": str(test.id),
                    "title": test.title,
                    "missing_answers": missing_obj_answers_in_test,
                    "attempts": n_attempts,
                })
                if fix_safe:
                    test.status = TestStatus.DRAFT
                    fixes_applied.append(
                        f"Unpublished broken test (0 attempts, {missing_obj_answers_in_test} missing answers): {test.title} ({test.id})"
                    )
            else:
                findings["02c_published_broken_has_attempts"].append({
                    "test_id": str(test.id),
                    "title": test.title,
                    "missing_answers": missing_obj_answers_in_test,
                    "attempts": n_attempts,
                })

    # Rule 11: Duplicate active question_bank rows (IELTS / SHARED only)
    bank_rows = (
        db.query(QuestionBank)
        .filter(
            QuestionBank.deleted_at.is_(None),
            QuestionBank.status == ContentStatus.ACTIVE,
            QuestionBank.content_scope != ContentScope.CAT_ONLY,
        )
        .all()
    )
    dup_groups: dict[tuple[str, str, str], list[QuestionBank]] = defaultdict(list)
    for row in bank_rows:
        key = (
            row.skill_area.value,
            row.question_type.value,
            normalize_q_text(row.question_text),
        )
        if key[2]:
            dup_groups[key].append(row)

    for (skill_v, qtype_v, norm_txt), rows in dup_groups.items():
        if len(rows) > 1:
            findings["11_duplicate_active_question_bank"].append({
                "skill": skill_v,
                "question_type": qtype_v,
                "count": len(rows),
                "ids": [str(r.id) for r in rows[:6]],
                "sample_text": norm_txt[:100],
            })

    # Rule 12: Speaking Part 3 missing parent_question_id
    sp3_rows = (
        db.query(QuestionBank)
        .filter(
            QuestionBank.deleted_at.is_(None),
            QuestionBank.status == ContentStatus.ACTIVE,
            QuestionBank.question_type == QuestionType.SPEAKING_PART_3,
            QuestionBank.content_scope != ContentScope.CAT_ONLY,
        )
        .all()
    )
    for row in sp3_rows:
        if row.parent_question_id is None:
            findings["12_speaking_p3_missing_parent"].append({
                "question_id": str(row.id),
                "title": row.title,
                "question_text": (row.question_text or "")[:90],
            })

    # Check also standalone active Writing Task 1 in question_bank missing image (informational)
    if fix_safe:
        db.commit()

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "total_public_tests_scanned": len(tests),
        "total_active_bank_rows_scanned": len(bank_rows),
        "fix_safe": fix_safe,
        "fixes_applied": fixes_applied,
        "findings": dict(findings),
    }


def render_markdown_report(result: dict[str, Any]) -> str:
    lines: list[str] = [
        "# Phase 3.5 — IELTS Content Consistency Audit Report",
        "",
        f"- **Generated at (UTC):** `{result['generated_at']}`",
        f"- **Mode:** `{'FIX-SAFE' if result['fix_safe'] else 'DRY-RUN'}`",
        f"- **Public Tests Scanned:** `{result['total_public_tests_scanned']}`",
        f"- **Active IELTS/Shared QuestionBank Rows Scanned:** `{result['total_active_bank_rows_scanned']}`",
        f"- **Safe Fixes Applied:** `{len(result['fixes_applied'])}`",
        "",
        "## Summary Counts",
        "",
        "| Rule | Count |",
        "| --- | ---: |",
    ]

    findings = result["findings"]
    for rule in sorted(findings.keys()):
        lines.append(f"| `{rule}` | {len(findings[rule])} |")

    if not findings:
        lines.append("| (no issues) | 0 |")

    if result["fixes_applied"]:
        lines.extend(["", "## Safe Fixes Applied", ""])
        for fx in result["fixes_applied"]:
            lines.append(f"- {fx}")

    for rule in sorted(findings.keys()):
        items = findings[rule]
        lines.extend(["", f"## `{rule}` ({len(items)})", ""])
        for item in items[:40]:
            summary = ", ".join(f"{k}=`{v}`" for k, v in item.items())
            lines.append(f"- {summary}")
        if len(items) > 40:
            lines.append(f"- _...and {len(items) - 40} more items._")

    lines.append("")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="Audit IELTS content consistency across tests and QuestionBank.")
    parser.add_argument("--report", type=str, default=None, help="Path to write Markdown report.")
    parser.add_argument("--fix-safe", action="store_true", help="Apply safe, reversible fixes only.")
    args = parser.parse_args()

    db = SessionLocal()
    try:
        result = run_audit(db, fix_safe=args.fix_safe)
    finally:
        db.close()

    md = render_markdown_report(result)
    if args.report:
        out_path = Path(args.report)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(md, encoding="utf-8")
        print(f"Wrote audit report to: {out_path}")

    # Print concise summary
    print(f"Mode: {'FIX-SAFE' if args.fix_safe else 'DRY-RUN'}")
    print(f"Public tests scanned: {result['total_public_tests_scanned']}")
    print(f"Active bank rows scanned: {result['total_active_bank_rows_scanned']}")
    for rule in sorted(result["findings"].keys()):
        print(f"  {rule}: {len(result['findings'][rule])}")
    if result["fixes_applied"]:
        print(f"Fixes applied ({len(result['fixes_applied'])}):")
        for fx in result["fixes_applied"]:
            print(f"  - {fx}")


if __name__ == "__main__":
    main()
