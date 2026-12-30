"""Service layer for CAT Question Bank CRUD, validation, and Cloudinary audio management."""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from uuid import UUID, uuid4

from sqlalchemy.orm import Session

from app.core.exceptions import APIException
from app.models.test import ContentStatus, DifficultyLevel, QuestionBank, QuestionType, SkillArea
from app.models.user import User
from app.repositories.adaptive_quiz_repository import AdaptiveQuestionPoolRepository
from app.services.infra.cloudinary import upload_bytes_to_cloudinary

logger = logging.getLogger(__name__)

ALLOWED_CAT_SKILLS = {"reading", "listening", "grammar", "vocabulary"}

ALLOWED_CAT_QUESTION_TYPES = {
    QuestionType.MULTIPLE_CHOICE.value,
    QuestionType.TRUE_FALSE_NOT_GIVEN.value,
    QuestionType.YES_NO_NOT_GIVEN.value,
    QuestionType.MATCHING_HEADINGS.value,
    QuestionType.MATCHING_INFORMATION.value,
    QuestionType.MATCHING_FEATURES.value,
    QuestionType.SENTENCE_COMPLETION.value,
    QuestionType.SUMMARY_COMPLETION.value,
    QuestionType.NOTE_COMPLETION.value,
    QuestionType.SHORT_ANSWER.value,
}

OPTIONS_REQUIRED_TYPES = {
    QuestionType.MULTIPLE_CHOICE.value,
    QuestionType.MATCHING_HEADINGS.value,
    QuestionType.MATCHING_INFORMATION.value,
    QuestionType.MATCHING_FEATURES.value,
}

DIFFICULTY_INITIAL_B: Dict[str, float] = {
    DifficultyLevel.VERY_EASY.value: -2.0,
    DifficultyLevel.EASY.value: -1.0,
    DifficultyLevel.MEDIUM.value: 0.0,
    DifficultyLevel.HARD.value: 1.0,
    DifficultyLevel.VERY_HARD.value: 2.0,
}

DIFFICULTY_INITIAL_A: Dict[str, float] = {
    DifficultyLevel.VERY_EASY.value: 1.0,
    DifficultyLevel.EASY.value: 1.1,
    DifficultyLevel.MEDIUM.value: 1.25,
    DifficultyLevel.HARD.value: 1.45,
    DifficultyLevel.VERY_HARD.value: 1.65,
}

GUESSING_BY_TYPE: Dict[str, float] = {
    QuestionType.MULTIPLE_CHOICE.value: 0.25,
    QuestionType.TRUE_FALSE_NOT_GIVEN.value: 0.3333,
    QuestionType.YES_NO_NOT_GIVEN.value: 0.3333,
    QuestionType.MATCHING_HEADINGS.value: 0.20,
    QuestionType.MATCHING_INFORMATION.value: 0.20,
    QuestionType.MATCHING_FEATURES.value: 0.20,
    QuestionType.SENTENCE_COMPLETION.value: 0.0,
    QuestionType.SUMMARY_COMPLETION.value: 0.0,
    QuestionType.NOTE_COMPLETION.value: 0.0,
    QuestionType.SHORT_ANSWER.value: 0.0,
}

DEFAULT_TTS_VOICE = "en-GB-SoniaNeural"
ALLOWED_AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".ogg"}
MAX_AUDIO_BYTES = 15 * 1024 * 1024

HARD_ERROR_FLAGS = {
    "INVALID_SKILL",
    "UNSUPPORTED_FOR_CAT",
    "MISSING_TITLE",
    "MISSING_QUESTION_TEXT",
    "MISSING_ANSWER",
    "INVALID_OPTIONS",
    "INVALID_IRT_PARAMS",
}


def normalize_question_text(text: str) -> str:
    return " ".join((text or "").strip().lower().split())


def infer_initial_irt(
    difficulty_level: Optional[str],
    question_type: Optional[str],
) -> Tuple[float, float, float]:
    """Infer initial (a, b, c) parameters from difficulty label and question type."""
    diff = str(difficulty_level or DifficultyLevel.MEDIUM.value).strip().lower()
    qtype = str(question_type or QuestionType.MULTIPLE_CHOICE.value).strip().lower()
    a = DIFFICULTY_INITIAL_A.get(diff, 1.25)
    b = DIFFICULTY_INITIAL_B.get(diff, 0.0)
    c = GUESSING_BY_TYPE.get(qtype, 0.25)
    return a, b, c


def normalize_cat_options(raw_options: Any, question_type: str) -> List[Dict[str, str]]:
    """Normalize option arrays into standard [{'id': 'A', 'text': '...'}] format."""
    qtype = str(question_type or "").strip().lower()
    if not raw_options:
        if qtype == QuestionType.TRUE_FALSE_NOT_GIVEN.value:
            return [
                {"id": "TRUE", "text": "True"},
                {"id": "FALSE", "text": "False"},
                {"id": "NOT GIVEN", "text": "Not Given"},
            ]
        if qtype == QuestionType.YES_NO_NOT_GIVEN.value:
            return [
                {"id": "YES", "text": "Yes"},
                {"id": "NO", "text": "No"},
                {"id": "NOT GIVEN", "text": "Not Given"},
            ]
        return []

    letters = ["A", "B", "C", "D", "E", "F", "G", "H", "I", "J"]
    result: List[Dict[str, str]] = []
    if isinstance(raw_options, dict):
        for key, val in raw_options.items():
            text_val = str(val.get("text", val) if isinstance(val, dict) else val).strip()
            result.append({"id": str(key).strip(), "text": text_val})
        return result

    if isinstance(raw_options, list):
        for idx, opt in enumerate(raw_options):
            fallback_id = letters[idx] if idx < len(letters) else str(idx + 1)
            if isinstance(opt, dict):
                opt_id = str(opt.get("id") or opt.get("key") or opt.get("value") or fallback_id).strip()
                opt_text = str(opt.get("text") or opt.get("label") or opt.get("content") or opt_id).strip()
            else:
                s = str(opt).strip()
                m = re.match(r"^([A-Za-z0-9]{1,3})\s*[.)]\s+(.+)$", s)
                if m:
                    opt_id = m.group(1).upper()
                    opt_text = m.group(2).strip()
                else:
                    opt_id = fallback_id
                    opt_text = s
            # Strip duplicate leading prefix like "A. "
            if opt_text.startswith(f"{opt_id}. "):
                opt_text = opt_text[len(opt_id) + 2:].strip()
            elif opt_text.startswith(f"{opt_id}) "):
                opt_text = opt_text[len(opt_id) + 2:].strip()
            result.append({"id": opt_id, "text": opt_text})
    return result


def validate_cat_item_dict(item: Dict[str, Any]) -> List[str]:
    """Validate a single CAT question dict. Returns list of review/error flags."""
    flags: List[str] = []

    skill = str(item.get("skill_area") or "").strip().lower()
    if skill not in ALLOWED_CAT_SKILLS:
        flags.append("INVALID_SKILL")

    qtype = str(item.get("question_type") or "").strip().lower()
    if qtype not in ALLOWED_CAT_QUESTION_TYPES:
        flags.append("UNSUPPORTED_FOR_CAT")

    if not str(item.get("title") or "").strip():
        flags.append("MISSING_TITLE")

    qtext = str(item.get("question_text") or "").strip()
    if not qtext:
        flags.append("MISSING_QUESTION_TEXT")

    correct = str(item.get("correct_answer") or "").strip()
    if not correct:
        flags.append("MISSING_ANSWER")

    # Options validation for MC / Matching
    if qtype in OPTIONS_REQUIRED_TYPES:
        opts = normalize_cat_options(item.get("options"), qtype)
        if len(opts) < 2:
            flags.append("INVALID_OPTIONS")
        elif correct:
            correct_low = correct.lower()
            valid_tokens = set()
            for opt in opts:
                valid_tokens.add(opt["id"].lower())
                valid_tokens.add(opt["text"].lower())
            if correct_low not in valid_tokens:
                flags.append("INVALID_OPTIONS")

    # TFNG / YNNG answer validation
    if qtype == QuestionType.TRUE_FALSE_NOT_GIVEN.value and correct:
        if correct.upper() not in {"TRUE", "FALSE", "NOT GIVEN", "T", "F", "NG"}:
            flags.append("INVALID_OPTIONS")
    if qtype == QuestionType.YES_NO_NOT_GIVEN.value and correct:
        if correct.upper() not in {"YES", "NO", "NOT GIVEN", "Y", "N", "NG"}:
            flags.append("INVALID_OPTIONS")

    # IRT bounds validation (if provided)
    for key, lo, hi in (
        ("irt_discrimination", 0.1, 4.0),
        ("irt_difficulty", -4.0, 4.0),
        ("irt_guessing", 0.0, 0.5),
    ):
        val = item.get(key)
        if val is not None:
            try:
                num = float(val)
                if num < lo or num > hi:
                    if "INVALID_IRT_PARAMS" not in flags:
                        flags.append("INVALID_IRT_PARAMS")
            except (TypeError, ValueError):
                if "INVALID_IRT_PARAMS" not in flags:
                    flags.append("INVALID_IRT_PARAMS")

    # Soft context warnings
    if skill == "reading":
        passage = str(item.get("passage_text") or "").strip()
        if len(passage) < 40:
            flags.append("MISSING_PASSAGE")

    if skill == "listening":
        audio_url = str(item.get("audio_url") or "").strip()
        transcript = str(item.get("transcript") or item.get("passage_text") or "").strip()
        if not audio_url and not transcript:
            flags.append("MISSING_AUDIO")
        elif not audio_url:
            flags.append("MISSING_AUDIO")
        if transcript and re.search(r"_{2,}", transcript):
            flags.append("TRANSCRIPT_CONTAINS_BLANK")

    if qtype in (
        QuestionType.SENTENCE_COMPLETION.value,
        QuestionType.NOTE_COMPLETION.value,
        QuestionType.SUMMARY_COMPLETION.value,
    ):
        if qtext and not re.search(r"_{3,}|\{\{.*?\}\}|\[_{2,}\]", qtext):
            flags.append("COMPLETION_MISSING_BLANK")
        if correct and len(correct) >= 3 and qtext:
            stem_no_paren = re.sub(r"\([^)]*\)\s*\.?\s*$", "", qtext)
            if re.search(r"\b" + re.escape(correct) + r"\b", stem_no_paren, re.IGNORECASE):
                flags.append("ANSWER_LEAKED_IN_QUESTION")

    return flags


def serialize_question_irt(q: QuestionBank) -> Dict[str, Any]:
    """Convert QuestionBank ORM object to API-friendly QuestionIRTRead dict."""
    meta = q.extra_metadata if isinstance(q.extra_metadata, dict) else {}
    return {
        "id": q.id,
        "title": q.title,
        "question_text": q.question_text,
        "question_type": q.question_type.value if hasattr(q.question_type, "value") else str(q.question_type),
        "skill_area": q.skill_area.value if hasattr(q.skill_area, "value") else str(q.skill_area),
        "difficulty_level": (
            q.difficulty_level.value
            if hasattr(q.difficulty_level, "value")
            else (str(q.difficulty_level) if q.difficulty_level else None)
        ),
        "options": q.options,
        "correct_answer": q.correct_answer,
        "explanation": q.explanation,
        "audio_url": q.audio_url,
        "passage_title": meta.get("passage_title"),
        "passage_text": meta.get("passage_text") or meta.get("transcript"),
        "extra_metadata": meta,
        "irt_discrimination": float(q.irt_discrimination),
        "irt_difficulty": float(q.irt_difficulty),
        "irt_guessing": float(q.irt_guessing),
        "irt_calibrated": bool(q.irt_calibrated),
        "irt_calibrated_at": q.irt_calibrated_at,
        "is_cat_eligible": bool(q.is_cat_eligible),
        "usage_count": int(q.usage_count or 0),
        "created_at": q.created_at,
    }


FEMALE_VOICES: List[str] = [
    "en-GB-SoniaNeural",
    "en-AU-NatashaNeural",
    "en-US-JennyNeural",
]

MALE_VOICES: List[str] = [
    "en-GB-RyanNeural",
    "en-AU-WilliamNeural",
    "en-US-GuyNeural",
]

_NON_SPEAKER_LABELS = {
    "note",
    "notes",
    "tip",
    "tips",
    "example",
    "important",
    "warning",
    "summary",
    "time",
    "date",
    "location",
    "place",
    "venue",
    "price",
    "cost",
    "fee",
    "topic",
    "title",
    "subject",
    "part",
    "section",
    "question",
    "answer",
    "recording",
    "task",
    "item",
    "step",
    "remember",
    "reminder",
}

_FEMALE_SPEAKER_HINTS = {
    "elena",
    "sarah",
    "lisa",
    "anna",
    "emma",
    "maria",
    "claire",
    "kate",
    "rachel",
    "sophia",
    "woman",
    "lady",
    "girl",
    "mother",
    "mom",
    "sister",
    "wife",
    "ms",
    "mrs",
    "receptionist",
    "nurse",
    "librarian",
}

_MALE_SPEAKER_HINTS = {
    "mark",
    "david",
    "john",
    "michael",
    "peter",
    "tom",
    "ben",
    "alex",
    "james",
    "robert",
    "paul",
    "man",
    "boy",
    "father",
    "dad",
    "brother",
    "husband",
    "mr",
}

# Match speaker turn label at start of string/newline OR after sentence-ending punctuation.
# Supports multi-word roles like "Staff member:", "Housing Officer:", "Maintenance Staff:".
_SPEAKER_TURN_RE = re.compile(
    r"(?:(?<=^)|(?<=\n)|(?<=[.?!])\s+)"
    r"([A-Z][A-Za-z]+(?:\s+[A-Za-z]+){0,2}):\s+"
)


def _is_valid_speaker_label(label: str) -> bool:
    clean = " ".join((label or "").strip().split())
    if not clean or len(clean) > 28:
        return False
    first_word = clean.split()[0].lower()
    if first_word in _NON_SPEAKER_LABELS:
        return False
    if clean.lower() in _NON_SPEAKER_LABELS:
        return False
    if re.search(r"\d", clean):
        return False
    return True


def parse_dialogue_turns(transcript: str) -> List[Tuple[str, str]]:
    """
    Parse a Listening transcript into ordered (speaker_label, utterance_text) turns.

    - Strips speaker labels so TTS never reads "Receptionist:" / "Professor:" aloud.
    - Assigns an unlabeled opening line before the first explicit speaker label to "Speaker 1".
    - Returns a single clean turn for monologues.
    """
    text = (transcript or "").strip()
    if not text:
        return []

    matches = [
        m
        for m in _SPEAKER_TURN_RE.finditer(text)
        if _is_valid_speaker_label(m.group(1))
    ]
    if not matches:
        return [("Narrator", text)]

    turns: List[Tuple[str, str]] = []
    first_start = matches[0].start()
    opening = text[:first_start].strip()
    if opening:
        # Opening line before first explicit speaker label belongs to a distinct speaker.
        first_label = matches[0].group(1).strip().lower()
        opening_speaker = "Speaker 1" if first_label != "speaker 1" else "Speaker 0"
        turns.append((opening_speaker, opening))

    for idx, match in enumerate(matches):
        speaker = " ".join(match.group(1).strip().split())
        utter_start = match.end()
        utter_end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        utterance = text[utter_start:utter_end].strip()
        if utterance:
            turns.append((speaker, utterance))

    return turns or [("Narrator", text)]


def _infer_speaker_gender(speaker: str) -> Optional[str]:
    tokens = {t.lower() for t in re.split(r"[^A-Za-z]+", speaker) if t}
    if tokens & _FEMALE_SPEAKER_HINTS:
        return "female"
    if tokens & _MALE_SPEAKER_HINTS:
        return "male"
    return None


def assign_speaker_voices(
    speakers: List[str],
    primary_voice: str = DEFAULT_TTS_VOICE,
) -> Dict[str, str]:
    """Assign distinct contrasting voices to speakers in a dialogue."""
    unique: List[str] = []
    seen_low = set()
    for sp in speakers:
        low = sp.strip().lower()
        if low and low not in seen_low:
            seen_low.add(low)
            unique.append(sp.strip())

    if not unique:
        return {}
    if len(unique) == 1:
        return {unique[0]: primary_voice or DEFAULT_TTS_VOICE}

    chosen_primary = primary_voice if (primary_voice in FEMALE_VOICES or primary_voice in MALE_VOICES) else DEFAULT_TTS_VOICE
    primary_gender = "female" if chosen_primary in FEMALE_VOICES else "male"

    female_pool = [chosen_primary] + [v for v in FEMALE_VOICES if v != chosen_primary] if primary_gender == "female" else list(FEMALE_VOICES)
    male_pool = [chosen_primary] + [v for v in MALE_VOICES if v != chosen_primary] if primary_gender == "male" else list(MALE_VOICES)

    assignment: Dict[str, str] = {}
    used_voices = set()
    f_idx = 0
    m_idx = 0
    next_gender = primary_gender

    def _next_voice(gender: str) -> str:
        nonlocal f_idx, m_idx
        pool = female_pool if gender == "female" else male_pool
        idx = f_idx if gender == "female" else m_idx
        for _ in range(len(pool)):
            candidate = pool[idx % len(pool)]
            idx += 1
            if candidate not in used_voices:
                if gender == "female":
                    f_idx = idx
                else:
                    m_idx = idx
                used_voices.add(candidate)
                return candidate
        candidate = pool[idx % len(pool)]
        if gender == "female":
            f_idx = idx + 1
        else:
            m_idx = idx + 1
        return candidate

    for sp in unique:
        inferred = _infer_speaker_gender(sp)
        if inferred:
            voice = _next_voice(inferred)
            next_gender = "male" if inferred == "female" else "female"
        else:
            voice = _next_voice(next_gender)
            next_gender = "male" if next_gender == "female" else "female"
        assignment[sp] = voice

    return assignment


def _concat_mp3_segments_with_silence(segments: List[bytes], silence_ms: int = 320) -> bytes:
    """Concatenate MP3 segments with a brief pause using ffmpeg when available, else silent MP3 frames."""
    if len(segments) == 1:
        return segments[0]

    import shutil
    import subprocess
    import tempfile
    from pathlib import Path

    ffmpeg_bin = shutil.which("ffmpeg")
    if ffmpeg_bin:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            silence_path = tmp / "silence.mp3"
            subprocess.run(
                [
                    ffmpeg_bin,
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    f"anullsrc=r=24000:cl=mono",
                    "-t",
                    f"{silence_ms / 1000.0:.3f}",
                    "-q:a",
                    "9",
                    "-c:a",
                    "libmp3lame",
                    str(silence_path),
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=True,
            )
            list_lines: List[str] = []
            for idx, seg in enumerate(segments):
                seg_path = tmp / f"seg_{idx}.mp3"
                seg_path.write_bytes(seg)
                list_lines.append(f"file '{seg_path.as_posix()}'")
                if idx < len(segments) - 1:
                    list_lines.append(f"file '{silence_path.as_posix()}'")
            concat_list = tmp / "concat.txt"
            concat_list.write_text("\n".join(list_lines), encoding="utf-8")
            out_path = tmp / "out.mp3"
            subprocess.run(
                [
                    ffmpeg_bin,
                    "-y",
                    "-f",
                    "concat",
                    "-safe",
                    "0",
                    "-i",
                    str(concat_list),
                    "-c:a",
                    "libmp3lame",
                    "-b:a",
                    "48k",
                    "-ar",
                    "24000",
                    "-ac",
                    "1",
                    str(out_path),
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=True,
            )
            return out_path.read_bytes()

    # Pure-Python fallback: MPEG-2 Layer 3, 24kHz, 48kbps, mono silent frame (144 bytes = 24ms)
    silent_frame = b"\xff\xf3\x64\xc4" + (b"\x00" * 140)
    frame_count = max(1, round(silence_ms / 24))
    gap = silent_frame * frame_count
    out = bytearray()
    for idx, seg in enumerate(segments):
        out.extend(seg)
        if idx < len(segments) - 1:
            out.extend(gap)
    return bytes(out)


async def _synthesize_single_edge_tts(text: str, voice: str) -> bytes:
    import edge_tts

    communicate = edge_tts.Communicate(text=text.strip(), voice=voice)
    buffer = bytearray()
    async for chunk in communicate.stream():
        if chunk.get("type") == "audio":
            buffer.extend(chunk["data"])
    if not buffer:
        raise APIException(
            status_code=502,
            code="TTS_EMPTY_OUTPUT",
            message="Không thể sinh dữ liệu âm thanh từ transcript",
        )
    return bytes(buffer)


async def synthesize_tts_mp3(text: str, voice: str = DEFAULT_TTS_VOICE) -> bytes:
    """Generate MP3 audio bytes from English script via edge-tts, using distinct voices for dialogues."""
    turns = parse_dialogue_turns(text)
    if not turns:
        raise APIException(
            status_code=400,
            code="MISSING_TRANSCRIPT",
            message="Vui lòng nhập nội dung transcript trước khi sinh audio TTS",
        )

    distinct_speakers = list(dict.fromkeys(sp for sp, _ in turns))
    if len(distinct_speakers) <= 1:
        clean_script = " ".join(utter for _, utter in turns)
        return await _synthesize_single_edge_tts(clean_script, voice or DEFAULT_TTS_VOICE)

    voice_map = assign_speaker_voices(distinct_speakers, primary_voice=voice or DEFAULT_TTS_VOICE)
    segments: List[bytes] = []
    for sp, utter in turns:
        seg_bytes = await _synthesize_single_edge_tts(utter, voice_map[sp])
        segments.append(seg_bytes)
    return _concat_mp3_segments_with_silence(segments, silence_ms=320)


class CATBankService:
    def __init__(self, pool_repo: Optional[AdaptiveQuestionPoolRepository] = None):
        self.pool_repo = pool_repo or AdaptiveQuestionPoolRepository()

    def list_questions(
        self,
        db: Session,
        skill_area: Optional[str] = None,
        question_type: Optional[str] = None,
        calibrated: Optional[bool] = None,
        is_cat_eligible: Optional[bool] = None,
        has_audio: Optional[bool] = None,
        b_min: Optional[float] = None,
        b_max: Optional[float] = None,
        search: Optional[str] = None,
        sort_by: str = "created_at",
        sort_dir: str = "desc",
        page: int = 1,
        page_size: int = 20,
    ) -> Tuple[List[Dict[str, Any]], int]:
        rows, total = self.pool_repo.list_questions(
            db,
            skill_area=skill_area,
            question_type=question_type,
            calibrated=calibrated,
            is_cat_eligible=is_cat_eligible,
            has_audio=has_audio,
            b_min=b_min,
            b_max=b_max,
            search=search,
            sort_by=sort_by,
            sort_dir=sort_dir,
            page=page,
            page_size=page_size,
        )
        return [serialize_question_irt(r) for r in rows], total

    def create_question(
        self,
        db: Session,
        current_user: User,
        payload: Dict[str, Any],
    ) -> Dict[str, Any]:
        skill = str(payload.get("skill_area") or "").strip().lower()
        qtype = str(payload.get("question_type") or "").strip().lower()
        diff = str(payload.get("difficulty_level") or DifficultyLevel.MEDIUM.value).strip().lower()

        if skill not in ALLOWED_CAT_SKILLS:
            raise APIException(
                status_code=400,
                code="INVALID_SKILL_AREA",
                message="Kỹ năng hỗ trợ: reading, listening, grammar hoặc vocabulary",
            )
        if qtype not in ALLOWED_CAT_QUESTION_TYPES:
            raise APIException(
                status_code=400,
                code="UNSUPPORTED_QUESTION_TYPE",
                message=f"Dạng câu hỏi '{qtype}' chưa hỗ trợ chấm tự động cho CAT",
            )

        options = normalize_cat_options(payload.get("options"), qtype)
        init_a, init_b, init_c = infer_initial_irt(diff, qtype)
        a_val = float(payload["irt_discrimination"]) if payload.get("irt_discrimination") is not None else init_a
        b_val = float(payload["irt_difficulty"]) if payload.get("irt_difficulty") is not None else init_b
        c_val = float(payload["irt_guessing"]) if payload.get("irt_guessing") is not None else init_c

        check_dict = {
            **payload,
            "skill_area": skill,
            "question_type": qtype,
            "options": options,
            "irt_discrimination": a_val,
            "irt_difficulty": b_val,
            "irt_guessing": c_val,
        }
        flags = validate_cat_item_dict(check_dict)
        blocking = [f for f in flags if f in HARD_ERROR_FLAGS]
        if blocking:
            raise APIException(
                status_code=400,
                code="INVALID_CAT_QUESTION",
                message=f"Câu hỏi không hợp lệ: {', '.join(blocking)}",
            )

        meta: Dict[str, Any] = dict(payload.get("extra_metadata") or {})
        if payload.get("passage_title"):
            meta["passage_title"] = str(payload["passage_title"]).strip()
        if payload.get("instructions"):
            meta["instructions"] = str(payload["instructions"]).strip()
        if payload.get("grammar_tip"):
            meta["grammar_tip"] = str(payload["grammar_tip"]).strip()
        if skill == "listening":
            transcript = payload.get("transcript") or payload.get("passage_text")
            if transcript:
                meta["transcript"] = str(transcript).strip()
        elif payload.get("passage_text"):
            meta["passage_text"] = str(payload["passage_text"]).strip()

        try:
            diff_enum = DifficultyLevel(diff)
        except ValueError:
            diff_enum = DifficultyLevel.MEDIUM

        calibrated = bool(payload.get("irt_calibrated", False))
        eligible = bool(payload.get("is_cat_eligible", True))
        now = datetime.now(timezone.utc)

        data = {
            "id": uuid4(),
            "title": str(payload["title"]).strip(),
            "question_text": str(payload["question_text"]).strip(),
            "question_type": QuestionType(qtype),
            "skill_area": SkillArea(skill),
            "difficulty_level": diff_enum,
            "options": options if options else None,
            "correct_answer": str(payload["correct_answer"]).strip(),
            "explanation": str(payload.get("explanation") or "").strip() or None,
            "audio_url": str(payload.get("audio_url") or "").strip() or None,
            "image_url": str(payload.get("image_url") or "").strip() or None,
            "points": 1.0,
            "usage_count": 0,
            "status": ContentStatus.ACTIVE,
            "extra_metadata": meta,
            "irt_discrimination": round(a_val, 4),
            "irt_difficulty": round(b_val, 4),
            "irt_guessing": round(c_val, 4),
            "irt_calibrated": calibrated,
            "irt_calibrated_at": now if calibrated else None,
            "is_cat_eligible": eligible,
            "created_by": current_user.id,
            "updated_by": current_user.id,
        }
        created = self.pool_repo.create_question(db, data)
        return serialize_question_irt(created)

    def update_question(
        self,
        db: Session,
        current_user: User,
        question_id: UUID,
        payload: Dict[str, Any],
    ) -> Dict[str, Any]:
        question = self.pool_repo.get_question_by_id(db, question_id)
        if not question:
            raise APIException(
                status_code=404,
                code="QUESTION_NOT_FOUND",
                message="Không tìm thấy câu hỏi CAT",
            )

        update_data: Dict[str, Any] = {"updated_by": current_user.id}

        skill = (
            str(payload["skill_area"]).strip().lower()
            if payload.get("skill_area")
            else (question.skill_area.value if hasattr(question.skill_area, "value") else str(question.skill_area))
        )
        if skill not in ALLOWED_CAT_SKILLS:
            raise APIException(
                status_code=400,
                code="INVALID_SKILL_AREA",
                message="Kỹ năng hỗ trợ: reading, listening, grammar hoặc vocabulary",
            )
        if "skill_area" in payload and payload["skill_area"] is not None:
            update_data["skill_area"] = SkillArea(skill)

        qtype = (
            str(payload["question_type"]).strip().lower()
            if payload.get("question_type")
            else (question.question_type.value if hasattr(question.question_type, "value") else str(question.question_type))
        )
        if qtype not in ALLOWED_CAT_QUESTION_TYPES:
            raise APIException(
                status_code=400,
                code="UNSUPPORTED_QUESTION_TYPE",
                message=f"Dạng câu hỏi '{qtype}' chưa hỗ trợ cho CAT",
            )
        if "question_type" in payload and payload["question_type"] is not None:
            update_data["question_type"] = QuestionType(qtype)

        if "title" in payload and payload["title"] is not None:
            update_data["title"] = str(payload["title"]).strip()
        if "question_text" in payload and payload["question_text"] is not None:
            update_data["question_text"] = str(payload["question_text"]).strip()
        if "options" in payload:
            norm_opts = normalize_cat_options(payload["options"], qtype)
            update_data["options"] = norm_opts if norm_opts else None
        if "correct_answer" in payload and payload["correct_answer"] is not None:
            update_data["correct_answer"] = str(payload["correct_answer"]).strip()
        if "explanation" in payload:
            update_data["explanation"] = str(payload["explanation"] or "").strip() or None
        if "audio_url" in payload:
            update_data["audio_url"] = str(payload["audio_url"] or "").strip() or None
        if "difficulty_level" in payload and payload["difficulty_level"] is not None:
            try:
                update_data["difficulty_level"] = DifficultyLevel(str(payload["difficulty_level"]).lower())
            except ValueError:
                pass

        for field in ("irt_discrimination", "irt_difficulty", "irt_guessing"):
            if field in payload and payload[field] is not None:
                update_data[field] = round(float(payload[field]), 4)
        if "is_cat_eligible" in payload and payload["is_cat_eligible"] is not None:
            update_data["is_cat_eligible"] = bool(payload["is_cat_eligible"])
        if "irt_calibrated" in payload and payload["irt_calibrated"] is not None:
            update_data["irt_calibrated"] = bool(payload["irt_calibrated"])
            if update_data["irt_calibrated"]:
                update_data["irt_calibrated_at"] = datetime.now(timezone.utc)

        meta: Dict[str, Any] = dict(question.extra_metadata or {})
        if isinstance(payload.get("extra_metadata"), dict):
            meta.update(payload["extra_metadata"])
        if "passage_title" in payload:
            meta["passage_title"] = str(payload["passage_title"] or "").strip() or None
        if "instructions" in payload:
            meta["instructions"] = str(payload["instructions"] or "").strip() or None
        if "grammar_tip" in payload:
            meta["grammar_tip"] = str(payload["grammar_tip"] or "").strip() or None
        if "transcript" in payload or "passage_text" in payload:
            text_val = payload.get("transcript") if payload.get("transcript") is not None else payload.get("passage_text")
            if skill == "listening":
                meta["transcript"] = str(text_val or "").strip() or None
            else:
                meta["passage_text"] = str(text_val or "").strip() or None
        update_data["extra_metadata"] = meta

        updated = self.pool_repo.update_question(db, question, update_data)
        return serialize_question_irt(updated)

    def delete_question(self, db: Session, current_user: User, question_id: UUID) -> None:
        question = self.pool_repo.get_question_by_id(db, question_id)
        if not question:
            raise APIException(
                status_code=404,
                code="QUESTION_NOT_FOUND",
                message="Không tìm thấy câu hỏi CAT",
            )
        self.pool_repo.soft_delete_question(db, question, user_id=current_user.id)

    def upload_question_audio(
        self,
        db: Session,
        current_user: User,
        question_id: UUID,
        file_bytes: bytes,
        filename: str,
    ) -> Dict[str, Any]:
        question = self.pool_repo.get_question_by_id(db, question_id)
        if not question:
            raise APIException(
                status_code=404,
                code="QUESTION_NOT_FOUND",
                message="Không tìm thấy câu hỏi CAT",
            )
        lower_name = (filename or "").lower()
        if not any(lower_name.endswith(ext) for ext in ALLOWED_AUDIO_EXTS):
            raise APIException(
                status_code=400,
                code="INVALID_AUDIO_FORMAT",
                message="Chỉ hỗ trợ file âm thanh MP3, WAV, M4A hoặc OGG",
            )
        if not file_bytes or len(file_bytes) > MAX_AUDIO_BYTES:
            raise APIException(
                status_code=400,
                code="INVALID_AUDIO_SIZE",
                message="Kích thước file audio không hợp lệ (tối đa 15 MB)",
            )

        public_id = f"cat_q_{str(question_id).replace('-', '')[:12]}_{uuid4().hex[:6]}"
        upload = upload_bytes_to_cloudinary(
            file_bytes=file_bytes,
            filename=public_id,
            folder_name="cat_listening_audio",
            resource_type="video",
            overwrite=True,
        )
        updated = self.pool_repo.update_question(
            db,
            question,
            {"audio_url": upload["file_url"], "updated_by": current_user.id},
        )
        return serialize_question_irt(updated)

    async def generate_tts_audio_for_question(
        self,
        db: Session,
        current_user: User,
        question_id: UUID,
        transcript_text: Optional[str] = None,
        voice: str = DEFAULT_TTS_VOICE,
    ) -> Dict[str, Any]:
        question = self.pool_repo.get_question_by_id(db, question_id)
        if not question:
            raise APIException(
                status_code=404,
                code="QUESTION_NOT_FOUND",
                message="Không tìm thấy câu hỏi CAT",
            )
        meta = dict(question.extra_metadata or {})
        script = (transcript_text or meta.get("transcript") or meta.get("passage_text") or "").strip()
        if not script:
            raise APIException(
                status_code=400,
                code="MISSING_TRANSCRIPT",
                message="Vui lòng nhập nội dung transcript trước khi sinh audio TTS",
            )

        mp3_bytes = await synthesize_tts_mp3(script, voice=voice or DEFAULT_TTS_VOICE)
        public_id = f"cat_tts_{str(question_id).replace('-', '')[:12]}_{uuid4().hex[:6]}"
        upload = upload_bytes_to_cloudinary(
            file_bytes=mp3_bytes,
            filename=public_id,
            folder_name="cat_listening_audio",
            resource_type="video",
            overwrite=True,
        )
        meta["transcript"] = script
        meta["tts_voice"] = voice or DEFAULT_TTS_VOICE
        updated = self.pool_repo.update_question(
            db,
            question,
            {
                "audio_url": upload["file_url"],
                "extra_metadata": meta,
                "updated_by": current_user.id,
            },
        )
        return serialize_question_irt(updated)
