"""Idempotent repair script for CAT Question Bank quality and multi-speaker Listening TTS.

Fixes:
1. All 38 Listening transcripts containing `_______` blanks (so TTS never says "underscore").
2. Regenerates MP3 audio with contrasting multi-speaker voices (and stripped speaker labels)
   for ALL Listening dialogues AND all 38 blank-fixed items, uploading under `cat_l_v2_<hash>`.
3. All leaked / no-blank / mistyped / giveaway / missing-instruction Completion & Vocabulary items.
4. Normalizes standalone 2-underscore `__` blanks to `_______` and `*demonstrate*` to `__demonstrate__`.
5. Applies updates to STG DB, local `data/private_cat_bank/batch_*.json`, and writes a SQL script
   for applying identical updates to PRD DB via `psql`.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import create_engine, text

BE_ROOT = Path(__file__).resolve().parents[2]
if str(BE_ROOT) not in sys.path:
    sys.path.insert(0, str(BE_ROOT))

from app.services.adaptive_quiz.cat_bank_service import (
    DEFAULT_TTS_VOICE,
    parse_dialogue_turns,
    synthesize_tts_mp3,
)
from app.services.infra.cloudinary import upload_bytes_to_cloudinary

# Explicit transcript overrides for ambiguous / unlabeled-dialogue / leaked items.
TRANSCRIPT_OVERRIDES: Dict[str, str] = {
    "Campus Housing Internet Issue": (
        "Maintenance Staff: Hello, maintenance office. How can I help you today?\n"
        "Student: Hi, my room number is B4, and the Wi-Fi in my room is not working at all since this morning.\n"
        "Maintenance Staff: I am sorry to hear that. Let me log a ticket for our tech team. "
        "They usually fix network problems within twenty-four hours."
    ),
    "Molecular Biology Seminar on Epigenetics": (
        "Our recent assays on histone methylation patterns demonstrate that environmental stressors "
        "can induce remarkably stable modifications across cellular generations. Specifically, the "
        "demethylation of lysine residues on histone H3 triggers sustained transcriptional activation "
        "of metabolic pathways, bypassing standard regulatory checkpoints."
    ),
    "Corporate Governance and Equity Structure": (
        "The board’s decision to implement a dual-class share structure was intended to insulate "
        "management from short-term shareholder pressure. However, this has inadvertently created "
        "an accountability void. Without the corrective force of external oversight, executive "
        "compensation has become untethered from performance metrics, leading to what analysts "
        "describe as an accountability void within the firm's leadership hierarchy."
    ),
    "Ethnomusicological Fieldwork Methodology Discussion": (
        "When documenting rare polyphonic chants, the researcher must avoid imposing Western tonal "
        "biases. It is tempting to transcribe these using standard notation, but that often obscures "
        "the subtle microtonal variations that define the genre's character. Instead, we advocate for "
        "an immersive field model where the primary data is encoded through participatory observation "
        "to ensure the indigenous aesthetic remains intact."
    ),
    "Community Festival Date Check": (
        "Caller: Hello, I am calling to ask about the upcoming summer community festival in the park. "
        "Is it still happening on Saturday, July the tenth?\n"
        "Staff: Ah, let me check my calendar. No, the committee changed the date because of the weather "
        "forecast, so it will take place on July the eleventh instead."
    ),
    "Museum Tour Audio Guide": (
        "Visitor: Hi, I would like to rent an audio guide for the dinosaur exhibition, please.\n"
        "Staff: Certainly. That costs five pounds for adults. However, if you are a student with a "
        "valid ID card, you can get it for three pounds."
    ),
    "Workshop Sign Up Deadline": (
        "Sarah: Hi Mark, are you planning to join the digital photography workshop next month? "
        "The instructor is really good.\n"
        "Mark: Oh, I would love to go, but I need to check my work schedule first.\n"
        "Sarah: Just make sure you sign up before next Friday because spaces are limited and it fills up fast."
    ),
    "Rail Pass Excursion Modification": (
        "Traveler: Hello, I booked a multi-country rail pass last month, but my itinerary has drastically "
        "changed due to a conference delay in Zurich. Can I switch my departure corridor without incurring "
        "a hefty reissue fee?\n"
        "Agent: You can modify the regional segments as long as you submit the adjustment request at least "
        "forty-eight hours prior to the scheduled departure time of your first altered leg."
    ),
}

# Exact curated field fixes keyed by question UUID prefix (or title fallback below).
CURATED_FIXES_BY_TITLE: List[Dict[str, Any]] = [
    # --- Listening completion fixes ---
    {
        "match_title": "Molecular Biology Seminar on Epigenetics",
        "skill_area": "listening",
        "correct_answer": "regulatory",
    },
    {
        "match_title": "Corporate Governance and Equity Structure",
        "skill_area": "listening",
        "correct_answer": "accountability void",
    },
    # --- 4 leaked / no-blank vocab completion ---
    {
        "match_title": "Online Learning Platform Vocabulary",
        "skill_area": "vocabulary",
        "question_text": (
            "Complete the sentence with the correct form of the word in parentheses: "
            "Course materials are easily _______ from the virtual learning environment. (download)"
        ),
        "correct_answer": "downloadable",
        "instructions": "Điền dạng đúng của từ trong ngoặc vào chỗ trống.",
    },
    {
        "match_title": "Academic Research Vocabulary Word",
        "skill_area": "vocabulary",
        "question_text": (
            "Complete the sentence with the correct form of the word in parentheses: "
            "Scientists must _______ reliable data before writing their final research paper. (collection)"
        ),
        "correct_answer": "collect",
        "instructions": "Điền dạng đúng của từ trong ngoặc vào chỗ trống.",
    },
    {
        "match_title": "University Library Borrowing Terms",
        "skill_area": "vocabulary",
        "question_text": (
            "Complete the sentence with the correct form of the word in parentheses: "
            "Students must show their student ID card when _______ books from the main campus library. (borrow)"
        ),
        "correct_answer": "borrowing",
        "instructions": "Điền dạng đúng của từ trong ngoặc vào chỗ trống.",
    },
    {
        "match_title": "Renewable Energy Vocabulary Item",
        "skill_area": "vocabulary",
        "question_text": (
            "Complete the sentence with the correct form of the word in parentheses: "
            "Solar panels support the _______ of clean electricity from natural sunlight. (produce)"
        ),
        "correct_answer": "production",
        "instructions": "Điền dạng đúng của từ trong ngoặc vào chỗ trống.",
    },
    # --- 1 Reading missing sentence ---
    {
        "match_title": "Revitalizing Dying Languages",
        "skill_area": "reading",
        "question_text": (
            "Complete the sentence below with ONE WORD ONLY from the passage: "
            "Both _______ and dominant national languages are accelerating the disappearance of indigenous tongues."
        ),
        "correct_answer": "globalization",
        "instructions": "Điền MỘT TỪ duy nhất lấy từ bài đọc vào chỗ trống.",
    },
    # --- 3 Reading Wh-questions mistyped as sentence_completion ---
    {
        "match_title": "Cuneiform Tablet Epigraphy",
        "skill_area": "reading",
        "question_type": "short_answer",
        "instructions": "Trả lời ngắn gọn dựa vào thông tin trong bài đọc.",
    },
    {
        "match_title": "Polynuclear Aromatic Hydrocarbons",
        "skill_area": "reading",
        "question_type": "short_answer",
        "instructions": "Trả lời ngắn gọn dựa vào thông tin trong bài đọc.",
    },
    {
        "match_title": "Proto-Indo-European Lexical Reconstruction",
        "skill_area": "reading",
        "question_type": "short_answer",
        "instructions": "Trả lời ngắn gọn dựa vào thông tin trong bài đọc.",
    },
    # --- 10 Giveaway / fragment vocabulary completion items ---
    {
        "match_id_prefix": "4636dc72",
        "question_text": (
            "Complete the sentence with a verb meaning to find the size, weight, or amount of something: "
            "You can _______ the length of the table with a ruler."
        ),
        "correct_answer": "measure",
    },
    {
        "match_id_prefix": "e1972fa2",
        "question_text": (
            "Complete the sentence with a noun meaning a special social event or celebration: "
            "The town holds a big music _______ every summer."
        ),
        "correct_answer": "festival",
    },
    {
        "match_id_prefix": "34268c35",
        "question_text": (
            "Complete the sentence with an adjective meaning needed or very important: "
            "Water is _______ for all living things to survive."
        ),
        "correct_answer": "necessary",
    },
    {
        "match_id_prefix": "fca20612",
        "question_text": (
            "Complete the sentence with a noun meaning the group of leaders who run a city: "
            "The new _______ decided to build a bigger park downtown."
        ),
        "correct_answer": "government",
    },
    {
        "match_id_prefix": "c2cf519e",
        "question_text": (
            "Complete the sentence with the correct form of the word in parentheses: "
            "The ocean's biological carbon pump serves to _______ vast quantities of atmospheric "
            "carbon dioxide into the deep sea floor. (sequestration)"
        ),
        "correct_answer": "sequester",
        "instructions": "Điền dạng đúng của từ trong ngoặc vào chỗ trống.",
    },
    {
        "match_id_prefix": "6ed9ab02",
        "question_text": (
            "Complete the sentence with the correct form of the word in parentheses: "
            "Planting trees helps to clean the air and protect the _______. (environmental)"
        ),
        "correct_answer": "environment",
        "instructions": "Điền dạng đúng của từ trong ngoặc vào chỗ trống.",
    },
    {
        "match_id_prefix": "3b631f4b",
        "question_text": (
            "Complete the sentence with the correct form of the word in parentheses: "
            "Scientists are _______ more information before making a final decision. (gather)"
        ),
        "correct_answer": "gathering",
        "instructions": "Điền dạng đúng của từ trong ngoặc vào chỗ trống.",
    },
    {
        "match_id_prefix": "819a826d",
        "question_text": (
            "Complete the sentence with the correct form of the word in parentheses: "
            "Modern IT systems focus on _______ data securely across multiple international cloud servers without risking loss. (transfer)"
        ),
        "correct_answer": "transferring",
        "instructions": "Điền dạng đúng của từ trong ngoặc vào chỗ trống.",
    },
    {
        "match_id_prefix": "816b86ec",
        "question_text": (
            "Complete the sentence with the correct form of the word in parentheses: "
            "The city council announced the _______ of a new waste recycling program next month. (introduce)"
        ),
        "correct_answer": "introduction",
        "instructions": "Điền dạng đúng của từ trong ngoặc vào chỗ trống.",
    },
    {
        "match_id_prefix": "9ba91e33",
        "question_text": (
            "Complete the sentence with ONE suitable verb meaning 'delay until a later time': "
            "Due to unexpected technical delays, the management team had to _______ the annual meeting until the following week."
        ),
        "correct_answer": "postpone",
        "instructions": "Điền MỘT động từ thích hợp mang nghĩa 'trì hoãn đến sau'.",
    },
    # --- Grammar completion fixes ---
    {
        "match_id_prefix": "b5427a7e",
        "correct_answer": "had been working",
        "instructions": "Điền dạng đúng của động từ trong ngoặc vào chỗ trống.",
    },
    {
        "match_id_prefix": "cc9c688c",
        "question_text": (
            "Complete the sentence using the correct inverted form of the words in parentheses: "
            "Seldom _______ such an extraordinary display of artistic innovation in local galleries. (people / witness)"
        ),
        "correct_answer": "have people witnessed",
        "instructions": "Sử dụng cấu trúc đảo ngữ với từ gợi ý trong ngoặc.",
    },
    {
        "match_id_prefix": "0d236c67",
        "question_text": (
            "Complete the sentence with the correct relative pronoun: "
            "This is the book _______ I bought yesterday."
        ),
        "correct_answer": "which / that",
        "instructions": "Điền đại từ quan hệ thích hợp vào chỗ trống.",
    },
    {
        "match_id_prefix": "85d6b3c7",
        "question_text": (
            "Complete the negative sentence in the past simple tense: "
            "She _______ to the party because she was sick. (come)"
        ),
        "correct_answer": "didn't come / did not come",
        "instructions": "Chia động từ trong ngoặc ở dạng phủ định thì quá khứ đơn.",
    },
    {
        "match_id_prefix": "85f3199b",
        "question_text": (
            "Complete the sentence with the correct form of the verb in present simple: "
            "Everyone _______ a sunny day at the beach. (like)"
        ),
        "correct_answer": "likes",
        "instructions": "Chia động từ trong ngoặc ở thì hiện tại đơn.",
    },
    {
        "match_id_prefix": "4c46bc89",
        "correct_answer": "Having been reviewed / Reviewed",
        "instructions": "Điền dạng phân từ đúng của động từ trong ngoặc vào chỗ trống.",
    },
    {
        "match_id_prefix": "ab331b70",
        "question_text": (
            "Complete the sentence with the correct form of the verb in parentheses: "
            "I insist that she _______ the truth. (tell)"
        ),
        "correct_answer": "tell",
        "instructions": "Điền dạng đúng của động từ trong ngoặc vào chỗ trống.",
    },
    # --- 7 grammar giveaways: strip trailing (hint) + add clear instruction ---
    {
        "match_id_prefix": "5e3c1939",
        "question_text": "Scarcely had the economic summit commenced _______ unexpected protests erupted outside the venue.",
        "instructions": "Điền một liên từ thích hợp (cấu trúc đảo ngữ với Scarcely) vào chỗ trống.",
    },
    {
        "match_id_prefix": "650412d2",
        "question_text": "It was not until the manuscripts were fully restored _______ the true provenance of the text became clear.",
        "instructions": "Điền một từ thích hợp hoàn thành câu chẻ (It was not until... _______ ...).",
    },
    {
        "match_id_prefix": "8684ce39",
        "question_text": "It was due to unprecedented supply chain disruptions _______ the manufacturing plant had to suspend operations.",
        "instructions": "Điền một từ thích hợp hoàn thành câu chẻ (cleft sentence).",
    },
    {
        "match_id_prefix": "5e447869",
        "question_text": "It was only _______ the CEO intervened that the board reached a unanimous consensus.",
        "instructions": "Điền một từ chỉ thời gian thích hợp hoàn thành câu chẻ.",
    },
    {
        "match_id_prefix": "7110aa7f",
        "question_text": "We don't have _______ milk left in the refrigerator, so we need to buy some.",
        "instructions": "Điền lượng từ thích hợp (much / many) vào chỗ trống.",
    },
    {
        "match_id_prefix": "ae8102fd",
        "question_text": "The monetary policy was designed not merely to stabilize inflation, _______ to stimulate long-term industrial productivity.",
        "instructions": "Điền một liên từ thích hợp hoàn thành cấu trúc 'not merely ..., _______ ...'.",
    },
    {
        "match_id_prefix": "d8aca74a",
        "question_text": "In his youth, the naturalist _______ spend days observing avian migration patterns in the remote highlands without uttering a single word.",
        "instructions": "Điền một động từ khuyết thiếu thích hợp diễn tả thói quen trong quá khứ.",
    },
    # --- Remaining grammar/vocab completion items without instructions ---
    {
        "match_id_prefix": "e8891699",
        "instructions": "Điền giới từ thích hợp vào chỗ trống.",
    },
    {
        "match_id_prefix": "0cdb49c3",
        "instructions": "Điền cụm động từ (phrasal verb) thích hợp dựa trên động từ trong ngoặc.",
    },
    {
        "match_id_prefix": "3aa2924b",
        "instructions": "Điền cụm động từ (verb + preposition) thích hợp dựa trên động từ trong ngoặc.",
    },
    {
        "match_id_prefix": "736d52af",
        "instructions": "Điền dạng đúng của động từ trong ngoặc (V-ing hoặc to V) vào chỗ trống.",
    },
    {
        "match_id_prefix": "0d214911",
        "instructions": "Điền dạng đúng của động từ trong ngoặc vào chỗ trống.",
    },
    {
        "match_id_prefix": "4a98c8dc",
        "instructions": "Điền dạng so sánh hơn đúng của tính từ trong ngoặc vào chỗ trống.",
    },
    {
        "match_id_prefix": "41316b28",
        "instructions": "Điền dạng bị động đúng của động từ trong ngoặc (gợi ý: to have been + V3/ed hoặc tương đương).",
    },
    {
        "match_id_prefix": "e6cee352",
        "instructions": "Điền dạng đúng của trợ động từ trong ngoặc để tạo cấu trúc đảo ngữ điều kiện loại 3.",
    },
    {
        "match_id_prefix": "905c913b",
        "instructions": "Điền dạng phân từ đúng của động từ trong ngoặc vào chỗ trống.",
    },
    {
        "match_id_prefix": "d11d2ade",
        "instructions": "Điền dạng đúng của trợ động từ trong ngoặc vào chỗ trống.",
    },
    {
        "match_id_prefix": "65862982",
        "instructions": "Điền dạng đúng của động từ trong ngoặc vào chỗ trống.",
    },
    {
        "match_id_prefix": "8fab6ba7",
        "instructions": "Điền dạng đúng của động từ trong ngoặc vào chỗ trống.",
    },
    {
        "match_id_prefix": "5b726e28",
        "instructions": "Điền dạng đúng của động từ trong ngoặc vào chỗ trống.",
    },
    {
        "match_id_prefix": "626e21cb",
        "instructions": "Điền dạng đúng của động từ trong ngoặc vào chỗ trống.",
    },
]

STANDALONE_DOUBLE_UNDERSCORE_RE = re.compile(r"(?<![_\w])__(?![_\w])")
SINGLE_STAR_TARGET_RE = re.compile(r"(?<!\*)\*([A-Za-z][A-Za-z\s'-]{0,30})\*(?!\*)")


def _load_db_url() -> str:
    env_path = BE_ROOT / ".env"
    for line in env_path.read_text(encoding="utf-8").splitlines():
        if line.strip().startswith("DATABASE_URL="):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    raise RuntimeError("DATABASE_URL not found in .env")


def _normalize_question_markers(qt: str) -> str:
    # Convert standalone ` __ ` blanks to `_______` (leaving `__word__` intact).
    updated = STANDALONE_DOUBLE_UNDERSCORE_RE.sub("_______", qt)
    # Normalize single-star `*demonstrate*` -> `__demonstrate__` for consistent target highlight.
    updated = SINGLE_STAR_TARGET_RE.sub(r"__\1__", updated)
    return updated


def _sql_quote(value: Optional[str]) -> str:
    if value is None:
        return "NULL"
    return "'" + value.replace("'", "''") + "'"


async def _regen_audio_batch(
    jobs: List[Dict[str, Any]],
    concurrency: int = 3,
) -> Dict[str, str]:
    """Synthesize multi-speaker/clean MP3s and upload to Cloudinary. Reuses already-uploaded cat_l_v2_* assets."""
    import cloudinary.api

    sem = asyncio.Semaphore(concurrency)
    results: Dict[str, str] = {}
    failed: List[str] = []
    reused = 0
    fallback_voices = ["en-US-JennyNeural", "en-GB-SoniaNeural", "en-US-GuyNeural", "en-AU-NatashaNeural"]

    def _lookup_existing(full_public_id: str) -> Optional[str]:
        try:
            info = cloudinary.api.resource(full_public_id, resource_type="video")
            url = info.get("secure_url")
            return str(url) if url else None
        except Exception:
            return None

    async def _one(idx: int, job: Dict[str, Any]) -> None:
        nonlocal reused
        row_id = job["id"]
        title = job["title"]
        transcript = job["transcript"]
        voice = job["voice"]
        digest = hashlib.sha256(f"v2:{voice}:{transcript}".encode("utf-8")).hexdigest()[:12]
        public_id = f"cat_l_v2_{digest}"

        async with sem:
            existing = await asyncio.to_thread(_lookup_existing, f"cat_listening_audio/{public_id}")
            if existing:
                results[row_id] = existing
                reused += 1
                if (idx + 1) % 20 == 0 or idx + 1 == len(jobs):
                    print(f"  Audio progress: {idx + 1}/{len(jobs)} (reused={reused})", flush=True)
                return

            voice_candidates = [voice] + [v for v in fallback_voices if v != voice]
            for attempt in range(4):
                try:
                    use_voice = voice_candidates[min(attempt, len(voice_candidates) - 1)]
                    mp3_bytes = await synthesize_tts_mp3(transcript, voice=use_voice)
                    upload = await asyncio.to_thread(
                        upload_bytes_to_cloudinary,
                        mp3_bytes,
                        public_id,
                        "cat_listening_audio",
                        "video",
                        True,
                    )
                    results[row_id] = upload["file_url"]
                    print(f"  [UPLOADED] {idx + 1}/{len(jobs)} ({title}, voice={use_voice})", flush=True)
                    return
                except Exception as exc:
                    if attempt == 3:
                        print(f"  [FAIL AUDIO] {title}: {exc}", flush=True)
                        failed.append(f"{title}: {exc}")
                        return
                    await asyncio.sleep(2.0 * (attempt + 1))

    await asyncio.gather(*[_one(i, j) for i, j in enumerate(jobs)])
    print(f"  Audio summary: total={len(results)}, reused={reused}, newly_uploaded={len(results) - reused}", flush=True)
    if failed:
        raise RuntimeError(f"{len(failed)} audio generations failed: {failed[:5]}")
    return results


def _apply_local_json_updates(updates_by_title: Dict[Tuple[str, str], Dict[str, Any]]) -> int:
    batch_dir = BE_ROOT / "data" / "private_cat_bank"
    if not batch_dir.exists():
        return 0
    touched_items = 0
    for path in sorted(batch_dir.glob("batch_*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        changed = False
        for item in data:
            key = (str(item.get("skill_area") or "").lower(), str(item.get("title") or "").strip())
            patch = updates_by_title.get(key)
            if not patch:
                continue
            if "question_text" in patch:
                item["question_text"] = patch["question_text"]
            if "correct_answer" in patch:
                item["correct_answer"] = patch["correct_answer"]
            if "question_type" in patch:
                item["question_type"] = patch["question_type"]
            if "audio_url" in patch:
                item["audio_url"] = patch["audio_url"]
            if "transcript" in patch:
                item["transcript"] = patch["transcript"]
            if "instructions" in patch:
                item["instructions"] = patch["instructions"]
            changed = True
            touched_items += 1
        if changed:
            path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    return touched_items


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply-stg", action="store_true")
    parser.add_argument("--prd-sql-out", type=Path, default=None)
    parser.add_argument("--update-local-json", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    engine = create_engine(_load_db_url())
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                """
                SELECT id, title, skill_area, question_type, question_text,
                       correct_answer, audio_url, extra_metadata
                FROM question_bank
                WHERE is_cat_eligible = TRUE AND deleted_at IS NULL
                ORDER BY skill_area, title
                """
            )
        ).mappings().all()

    row_by_id: Dict[str, Dict[str, Any]] = {}
    patches: Dict[str, Dict[str, Any]] = {}
    audio_jobs: List[Dict[str, Any]] = []
    audio_job_ids = set()

    def _ensure_patch(rid: str) -> Dict[str, Any]:
        return patches.setdefault(rid, {})

    for r in rows:
        rid = str(r["id"])
        meta = dict(r["extra_metadata"]) if isinstance(r["extra_metadata"], dict) else {}
        skill = str(r["skill_area"] or "").lower()
        title = str(r["title"] or "").strip()
        qt = str(r["question_text"] or "")
        ans = str(r["correct_answer"] or "").strip()
        qtype = str(r["question_type"] or "").lower()
        row_by_id[rid] = {
            "id": rid,
            "title": title,
            "skill_area": skill,
            "question_type": qtype,
            "question_text": qt,
            "correct_answer": ans,
            "audio_url": r["audio_url"],
            "meta": meta,
        }

        # 1. Normalize standalone __ blanks & *word* targets across ALL CAT items
        norm_qt = _normalize_question_markers(qt)
        if norm_qt != qt:
            _ensure_patch(rid)["question_text"] = norm_qt

    # 2. Apply curated question / answer / type / instruction fixes
    for fix in CURATED_FIXES_BY_TITLE:
        matched_ids: List[str] = []
        if "match_id_prefix" in fix:
            pref = fix["match_id_prefix"]
            matched_ids = [rid for rid in row_by_id if rid.startswith(pref)]
        else:
            for rid, info in row_by_id.items():
                if info["title"] == fix["match_title"] and info["skill_area"] == fix["skill_area"]:
                    matched_ids.append(rid)
        if not matched_ids:
            print(f"[WARN] Curated fix matched 0 rows: {fix}", flush=True)
            continue
        for rid in matched_ids:
            p = _ensure_patch(rid)
            for field in ("question_text", "correct_answer", "question_type", "instructions"):
                if field in fix:
                    p[field] = fix[field]

    # 3. Fix all Listening transcripts with blanks + queue multi-speaker dialogue audio regens
    blank_fixed_count = 0
    dialogue_regen_count = 0
    for rid, info in row_by_id.items():
        if info["skill_area"] != "listening":
            continue
        meta = info["meta"]
        raw_tr = str(meta.get("transcript") or "").strip()
        if not raw_tr:
            continue

        title = info["title"]
        cur_ans = patches.get(rid, {}).get("correct_answer", info["correct_answer"])
        had_blank = bool(re.search(r"_{2,}", raw_tr))

        if title in TRANSCRIPT_OVERRIDES:
            clean_tr = TRANSCRIPT_OVERRIDES[title]
        elif had_blank:
            clean_tr = re.sub(r"_{2,}", cur_ans, raw_tr)
        else:
            clean_tr = raw_tr

        if re.search(r"_{2,}", clean_tr):
            raise RuntimeError(f"Transcript still has blanks after fix: {rid} {title}: {clean_tr}")

        turns = parse_dialogue_turns(clean_tr)
        distinct_speakers = list(dict.fromkeys(sp for sp, _ in turns))
        has_speaker_label = len(turns) > 1 or (len(turns) == 1 and turns[0][0] != "Narrator")
        is_dialogue = len(distinct_speakers) >= 2

        if clean_tr != raw_tr:
            _ensure_patch(rid)["transcript"] = clean_tr
            if had_blank:
                blank_fixed_count += 1

        if had_blank or is_dialogue or has_speaker_label:
            if is_dialogue:
                dialogue_regen_count += 1
            if rid not in audio_job_ids:
                audio_job_ids.add(rid)
                audio_jobs.append(
                    {
                        "id": rid,
                        "title": title,
                        "transcript": clean_tr,
                        "voice": str(meta.get("tts_voice") or DEFAULT_TTS_VOICE),
                        "is_dialogue": is_dialogue,
                        "had_blank": had_blank,
                        "speakers": distinct_speakers,
                    }
                )

    print(
        f"Planned fixes: total_patched_rows={len(patches)}, blank_transcripts_fixed={blank_fixed_count}, "
        f"audio_regen_jobs={len(audio_jobs)} (dialogues={dialogue_regen_count})",
        flush=True,
    )

    if args.dry_run:
        return 0

    # 4. Regenerate & upload TTS audio for all queued listening items
    print(f"Synthesizing & uploading {len(audio_jobs)} MP3 audio files...", flush=True)
    new_audio_urls = asyncio.run(_regen_audio_batch(audio_jobs, concurrency=3))
    for rid, new_url in new_audio_urls.items():
        _ensure_patch(rid)["audio_url"] = new_url
    print(f"Uploaded {len(new_audio_urls)} audio files cleanly.", flush=True)

    # Build SQL statements (matching by id OR (skill_area, title) safe fallback on PRD)
    sql_lines: List[str] = ["BEGIN;"]
    updates_by_title: Dict[Tuple[str, str], Dict[str, Any]] = {}

    if args.apply_stg:
        with engine.begin() as conn:
            for rid, p in patches.items():
                info = row_by_id[rid]
                meta = dict(info["meta"])
                meta_changed = False
                if "transcript" in p:
                    meta["transcript"] = p["transcript"]
                    meta_changed = True
                if "instructions" in p:
                    meta["instructions"] = p["instructions"]
                    meta_changed = True

                sets = []
                params: Dict[str, Any] = {"id": rid}
                for col in ("question_text", "correct_answer", "question_type", "audio_url"):
                    if col in p:
                        sets.append(f"{col} = :{col}")
                        params[col] = p[col]
                if meta_changed:
                    sets.append("extra_metadata = CAST(:meta AS jsonb)")
                    params["meta"] = json.dumps(meta, ensure_ascii=False)
                if sets:
                    conn.execute(
                        text(f"UPDATE question_bank SET {', '.join(sets)} WHERE id = :id"),
                        params,
                    )
        print(f"STG DB updated: {len(patches)} rows.", flush=True)

    for rid, p in patches.items():
        info = row_by_id[rid]
        updates_by_title[(info["skill_area"], info["title"])] = p
        set_clauses: List[str] = []
        for col in ("question_text", "correct_answer", "question_type", "audio_url"):
            if col in p:
                set_clauses.append(f"{col} = {_sql_quote(str(p[col]))}")
        jsonb_expr = "COALESCE(extra_metadata, '{}'::jsonb)"
        if "transcript" in p:
            jsonb_expr = f"jsonb_set({jsonb_expr}, '{{transcript}}', to_jsonb({_sql_quote(p['transcript'])}::text), true)"
        if "instructions" in p:
            jsonb_expr = f"jsonb_set({jsonb_expr}, '{{instructions}}', to_jsonb({_sql_quote(p['instructions'])}::text), true)"
        if "transcript" in p or "instructions" in p:
            set_clauses.append(f"extra_metadata = {jsonb_expr}")
        if set_clauses:
            sql_lines.append(
                f"UPDATE question_bank SET {', '.join(set_clauses)} "
                f"WHERE id = {_sql_quote(rid)};"
            )
    sql_lines.append("COMMIT;")

    if args.prd_sql_out:
        args.prd_sql_out.parent.mkdir(parents=True, exist_ok=True)
        args.prd_sql_out.write_text("\n".join(sql_lines) + "\n", encoding="utf-8")
        print(f"Wrote PRD SQL script to {args.prd_sql_out} ({len(sql_lines) - 2} UPDATE statements).", flush=True)

    if args.update_local_json:
        touched = _apply_local_json_updates(updates_by_title)
        print(f"Updated {touched} items in local data/private_cat_bank/batch_*.json.", flush=True)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
