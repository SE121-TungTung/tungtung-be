"""
Resumable hybrid extraction (Local RapidOCR + Native PDF text + Questions-only Gemini JSON)
and database seeding script for all 12 practice tests in:
"D:\\Work\\Lotus\\Offline\\Quyển 2 Academic - ielts_trainer_2_academic_six_practice_tests.pdf"

Why hybrid?
  - Reading pages (P026-P097) are vector-outlined (text_len=0) and Gemini blocks verbatim
    reproduction of copyrighted Cambridge passages with finishReason=RECITATION.
  - Using local RapidOCR for Reading passages and native PDF text extraction for Listening
    audioscripts avoids RECITATION completely, while short questions-only Gemini JSON calls
    structure all question groups, options, answers, and explanations cleanly.

Seeds:
  - 6 Academic Reading Tests (target 40 questions each)
  - 6 Listening Tests (target 40 questions each, with official Exam Practice audioscripts & keys)

Note: This PDF's exam pages (P001-P097) only contain Listening and Reading tests
(cover page: "LISTENING AND READING PRACTICE TESTS with Answers and Audioscripts").
Writing & Speaking prompts/charts are not included in P001-P097 (only Answer Keys/Sample
Answers appear in P106-P144).

Usage:
  python scripts/seed_ielts_trainer_2.py
  python scripts/seed_ielts_trainer_2.py --force
  python scripts/seed_ielts_trainer_2.py --only "Reading Test 1" --force
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import re
import sys
import time
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Optional
from uuid import uuid4

import numpy as np
import pymupdf

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.core.database import SessionLocal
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
from app.models.user import User, UserRole
from app.services.infra.gemini_client import call_gemini_json

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("seed_ielts_trainer_2")

PDF_PATH = Path(
    r"D:\Work\Lotus\Offline\Quyển 2 Academic - ielts_trainer_2_academic_six_practice_tests.pdf"
)
AUDIO_DIR = Path(
    r"C:\Users\Admin\Downloads\IELTS_Trainer.2_Academic&General_Audio_IELTSMatters.com\IELTS-Trainer-2-Audio"
)
CACHE_DIR = ROOT_DIR / "scripts" / "data" / "ielts_trainer_2"
CACHE_DIR.mkdir(parents=True, exist_ok=True)
AUDIO_CACHE_FILE = CACHE_DIR / "audio_urls.json"

LISTENING_AUDIO_TRACKS: dict[int, dict[int, int]] = {
    1: {1: 5, 2: 7, 3: 9, 4: 10},
    2: {1: 12, 2: 14, 3: 16, 4: 17},
    3: {1: 18, 2: 19, 3: 20, 4: 21},
    4: {1: 22, 2: 23, 3: 24, 4: 25},
    5: {1: 26, 2: 27, 3: 28, 4: 29},
    6: {1: 30, 2: 31, 3: 32, 4: 33},
}

# 1-indexed exact page map for IELTS Trainer 2 Academic (167 pages)
LISTENING_MAP: dict[int, dict[str, Any]] = {
    1: {"pages": [2, 3, 4, 5], "keys": list(range(98, 101)), "scripts": list(range(146, 151))},
    2: {"pages": [6, 7, 8, 9], "keys": list(range(111, 116)), "scripts": list(range(151, 155))},
    3: {"pages": [10, 11, 12, 13], "keys": list(range(124, 126)), "scripts": list(range(155, 158))},
    4: {"pages": [14, 15, 16, 17], "keys": list(range(129, 131)), "scripts": list(range(158, 161))},
    5: {"pages": [18, 19, 20, 21], "keys": list(range(135, 137)), "scripts": list(range(161, 164))},
    6: {"pages": [22, 23, 24, 25], "keys": list(range(140, 142)), "scripts": list(range(164, 167))},
}

READING_MAP: dict[int, dict[str, Any]] = {
    1: {"pages": list(range(26, 38)), "keys": list(range(101, 107))},
    2: {"pages": list(range(38, 50)), "keys": list(range(115, 120))},
    3: {"pages": list(range(50, 62)), "keys": list(range(126, 129))},
    4: {"pages": list(range(62, 74)), "keys": list(range(130, 135))},
    5: {"pages": list(range(74, 86)), "keys": list(range(136, 140))},
    6: {"pages": list(range(86, 98)), "keys": list(range(141, 146))},
}

VALID_QUESTION_TYPES = {qt.value for qt in QuestionType}
QUESTION_TYPE_ALIASES: dict[str, str] = {
    "mcq": QuestionType.MULTIPLE_CHOICE.value,
    "multiple_choice_multiple": QuestionType.MULTIPLE_CHOICE.value,
    "multiple_choice_single": QuestionType.MULTIPLE_CHOICE.value,
    "tfng": QuestionType.TRUE_FALSE_NOT_GIVEN.value,
    "true_false": QuestionType.TRUE_FALSE_NOT_GIVEN.value,
    "ynng": QuestionType.YES_NO_NOT_GIVEN.value,
    "yes_no": QuestionType.YES_NO_NOT_GIVEN.value,
    "table_completion": QuestionType.NOTE_COMPLETION.value,
    "form_completion": QuestionType.NOTE_COMPLETION.value,
    "flow_chart_completion": QuestionType.NOTE_COMPLETION.value,
    "flowchart_completion": QuestionType.NOTE_COMPLETION.value,
    "notes_completion": QuestionType.NOTE_COMPLETION.value,
    "matching_sentence_endings": QuestionType.MATCHING_FEATURES.value,
    "matching": QuestionType.MATCHING_FEATURES.value,
    "map_labeling": QuestionType.DIAGRAM_LABELING.value,
    "plan_labeling": QuestionType.DIAGRAM_LABELING.value,
    "plan_map_diagram_labeling": QuestionType.DIAGRAM_LABELING.value,
    "diagram_labelling": QuestionType.DIAGRAM_LABELING.value,
    "short_answer_questions": QuestionType.SHORT_ANSWER.value,
}


# ---------------------------------------------------------------------------
# Local RapidOCR Worker (for Reading pages P026-P097)
# ---------------------------------------------------------------------------

_WORKER_OCR = None


def _init_ocr_worker() -> None:
    global _WORKER_OCR
    from rapidocr_onnxruntime import RapidOCR

    _WORKER_OCR = RapidOCR(
        use_cls=False,
        intra_op_num_threads=2,
        inter_op_num_threads=1,
    )


def _ocr_single_page_worker(args: tuple[str, int, str, int]) -> tuple[int, int]:
    """Run RapidOCR on a single 1-indexed PDF page and cache text to disk."""
    global _WORKER_OCR
    pdf_path_str, pno, cache_file_str, dpi = args
    cache_file = Path(cache_file_str)
    if cache_file.exists() and cache_file.stat().st_size > 20:
        return pno, len(cache_file.read_text(encoding="utf-8"))

    if _WORKER_OCR is None:
        _init_ocr_worker()

    doc = pymupdf.open(pdf_path_str)
    try:
        pix = doc[pno - 1].get_pixmap(dpi=dpi, colorspace=pymupdf.csRGB, alpha=False)
        img = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, 3)
        res, _ = _WORKER_OCR(img)
        lines = [clean_ocr_line(r[1]) for r in (res or []) if r and len(r) >= 2]
        lines = [ln for ln in lines if ln]
        text = "\n".join(lines)
        cache_file.write_text(text, encoding="utf-8")
        return pno, len(text)
    finally:
        doc.close()


def clean_ocr_line(line: str) -> str:
    s = (line or "").strip()
    if not s:
        return ""
    # Strip known watermarks / running headers / isolated page numbers
    if re.search(r"(fb\.co[mn]|t[l1]h?e?ieltsfocus|zalo\s*0\d{7,}|cambridge\s+university\s+press|ucles\s+2019|ielts\s+trainer\s+2)", s, re.I):
        return ""
    if re.match(r"^exam\s*practice\s*test\s*\d*$", s, re.I):
        return ""
    if re.match(r"^test\s*\d+$", s, re.I):
        return ""
    if re.match(r"^\d{1,3}$", s):
        return ""
    return s


def ocr_reading_pages(page_nums: list[int], dpi: int = 125, max_workers: int = 4) -> dict[int, str]:
    """OCR all requested Reading pages with per-page disk caching."""
    todo: list[tuple[str, int, str, int]] = []
    texts: dict[int, str] = {}
    for pno in page_nums:
        cf = CACHE_DIR / f"ocr_p{pno:03d}.txt"
        if cf.exists() and cf.stat().st_size > 20:
            texts[pno] = cf.read_text(encoding="utf-8")
        else:
            todo.append((str(PDF_PATH), pno, str(cf), dpi))

    if not todo:
        logger.info("All %d Reading pages loaded from OCR cache.", len(page_nums))
        return texts

    logger.info("Running local RapidOCR on %d uncached Reading pages (dpi=%d, workers=%d)...", len(todo), dpi, max_workers)
    done_cnt = 0
    try:
        with ProcessPoolExecutor(max_workers=max_workers, initializer=_init_ocr_worker) as pool:
            futures = {pool.submit(_ocr_single_page_worker, item): item[1] for item in todo}
            for fut in as_completed(futures):
                pno, char_len = fut.result()
                done_cnt += 1
                cf = CACHE_DIR / f"ocr_p{pno:03d}.txt"
                texts[pno] = cf.read_text(encoding="utf-8") if cf.exists() else ""
                if done_cnt % 6 == 0 or done_cnt == len(todo):
                    logger.info("OCR progress: %d/%d pages (last P%03d: %d chars)", done_cnt, len(todo), pno, char_len)
    except Exception as exc:
        logger.warning("Multiprocessing OCR failed (%s); falling back to single-process loop...", exc)
        for item in todo:
            pno = item[1]
            if pno in texts:
                continue
            _, char_len = _ocr_single_page_worker(item)
            cf = CACHE_DIR / f"ocr_p{pno:03d}.txt"
            texts[pno] = cf.read_text(encoding="utf-8") if cf.exists() else ""
            done_cnt += 1
            logger.info("OCR fallback progress: %d/%d (P%03d: %d chars)", done_cnt, len(todo), pno, char_len)

    return texts


# ---------------------------------------------------------------------------
# Python Splitters: Reading Passages & Listening Audioscripts
# ---------------------------------------------------------------------------

def _split_reading_test_into_passages(page_nums: list[int], ocr_texts: dict[int, str]) -> dict[int, dict[str, str]]:
    """
    Every 12-page Reading Test in IELTS Trainer 2 Academic follows a uniform 2+2 layout:
      - Passage 1: pages [0, 1] = passage text, [2, 3] = questions
      - Passage 2: pages [4, 5] = passage text, [6, 7] = questions
      - Passage 3: pages [8, 9] = passage text, [10, 11] = questions
    """
    def _clean_page(pno: int) -> str:
        raw = ocr_texts.get(pno, "")
        lines = [clean_ocr_line(ln) for ln in raw.splitlines()]
        lines = [ln for ln in lines if ln]
        return "\n".join(lines).strip()

    layout = {
        1: ((0, 1), (2, 3)),
        2: ((4, 5), (6, 7)),
        3: ((8, 9), (10, 11)),
    }
    out: dict[int, dict[str, str]] = {}
    for pnum, (txt_idxs, q_idxs) in layout.items():
        p_pages = [page_nums[i] for i in txt_idxs if i < len(page_nums)]
        q_pages = [page_nums[i] for i in q_idxs if i < len(page_nums)]
        passage_text = "\n\n".join(t for t in (_clean_page(p) for p in p_pages) if t)
        questions_text = "\n\n".join(t for t in (_clean_page(p) for p in q_pages) if t)
        passage_text = re.sub(r"-\n([a-z])", r"\1", passage_text)
        # Drop leading READING PASSAGE header if present on the first line
        passage_text = re.sub(r"^READING\s*PASSAGE\s*[-–]?\s*\d+\s*\n+", "", passage_text, flags=re.I).strip()
        out[pnum] = {
            "passage_text": passage_text,
            "questions_text": questions_text,
            "page_span": f"{p_pages[0]}-{q_pages[-1]}",
        }
    return out


_LIGATURE_FIXES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\boff\s+ers\b"), "offers"),
    (re.compile(r"\boff\s+er\b"), "offer"),
    (re.compile(r"\boff\s+ered\b"), "offered"),
    (re.compile(r"\boff\s+ering\b"), "offering"),
    (re.compile(r"\boff\s+ice\b"), "office"),
    (re.compile(r"\boff\s+ices\b"), "offices"),
    (re.compile(r"\boff\s+icial\b"), "official"),
    (re.compile(r"\bdiff\s+erent\b"), "different"),
    (re.compile(r"\bdiff\s+erence\b"), "difference"),
    (re.compile(r"\bdiff\s+icult\b"), "difficult"),
    (re.compile(r"\bdiff\s+iculty\b"), "difficulty"),
    (re.compile(r"\beff\s+ect\b"), "effect"),
    (re.compile(r"\beff\s+ects\b"), "effects"),
    (re.compile(r"\beff\s+ective\b"), "effective"),
    (re.compile(r"\beff\s+ort\b"), "effort"),
    (re.compile(r"\beff\s+orts\b"), "efforts"),
    (re.compile(r"\baff\s+ect\b"), "affect"),
    (re.compile(r"\baff\s+ects\b"), "affects"),
    (re.compile(r"\baff\s+ected\b"), "affected"),
    (re.compile(r"\baff\s+ord\b"), "afford"),
    (re.compile(r"\bsuff\s+er\b"), "suffer"),
    (re.compile(r"\bsuff\s+ered\b"), "suffered"),
    (re.compile(r"\bsuff\s+ering\b"), "suffering"),
    (re.compile(r"\bStaff\s+ord\b"), "Stafford"),
    (re.compile(r"\bstaff\s+ing\b"), "staffing"),
    (re.compile(r"\bcoff\s+ee\b"), "coffee"),
    (re.compile(r"\btraff\s+ic\b"), "traffic"),
    (re.compile(r"\bfl\s+ow\b"), "flow"),
    (re.compile(r"\bfl\s+oor\b"), "floor"),
    (re.compile(r"\bfl\s+ight\b"), "flight"),
    (re.compile(r"\bfi\s+nd\b"), "find"),
    (re.compile(r"\bfi\s+rst\b"), "first"),
    (re.compile(r"\bfi\s+lm\b"), "film"),
    (re.compile(r"\bfi\s+sh\b"), "fish"),
    (re.compile(r"\b(\w+)\s+:\s"), r"\1: "),
]

_SPEAKER_TURN_RE = re.compile(r"^[A-Z][A-Za-z0-9\s.'-]{0,24}:\s+")
_NARRATOR_CUE_RE = re.compile(
    r"^(?:You will hear|Now listen|Listen carefully|Before you hear|That is the end)\b",
    re.I,
)


def _extract_letter_options_from_instructions(instructions: str | None) -> Optional[list[dict[str, str]]]:
    """Synthesize [{'key': 'A', 'text': 'A'}, ...] when diagram/map instructions specify a letter range."""
    if not instructions:
        return None
    if not re.search(r"\b(?:letter|label|plan|map|diagram|box)\b", instructions, re.I):
        return None
    m = re.search(r"\b([A-Z])\s*(?:[-–—]|to)\s*([A-Z])\b", instructions)
    if not m:
        return None
    start_ord = ord(m.group(1))
    end_ord = ord(m.group(2))
    if not (ord("A") <= start_ord < end_ord <= ord("Z")):
        return None
    if end_ord - start_ord + 1 > 15:
        return None
    return [{"key": chr(c), "text": chr(c)} for c in range(start_ord, end_ord + 1)]


def reflow_transcript(raw_text: str) -> str:
    """
    Reflow fragmented PDF line-wrapped Listening transcripts into clean, natural
    speaker turns and monologue paragraphs (removing floating Q1..Q40 markers and
    fixing PDF ligature gaps like 'off ers' -> 'offers').
    """
    if not raw_text or not raw_text.strip():
        return ""

    # 1. Clean individual lines
    cleaned_lines: list[str] = []
    for raw_ln in raw_text.splitlines():
        s = raw_ln.strip()
        if not s:
            continue
        if re.search(r"(ielts\s+trainer\s+2.*audioscripts|©\s*cambridge|ucles\s+2019)", s, re.I):
            continue
        if re.match(r"^Q\d{1,2}$", s):
            continue
        if re.match(r"^Q\d{1,2}\s*[/–-]\s*Q?\d{1,2}$", s):
            continue
        if re.match(r"^\d{1,2}$", s):
            continue
        if re.match(r"^(?:Audioscripts|Test\s+\d+|KEY)$", s, re.I):
            continue
        for pat, repl in _LIGATURE_FIXES:
            s = pat.sub(repl, s)
        cleaned_lines.append(s)

    if not cleaned_lines:
        return ""

    # 2. Group into coherent blocks (speaker turn / narrator instruction / continuation)
    blocks: list[str] = []
    for line in cleaned_lines:
        is_speaker = bool(_SPEAKER_TURN_RE.match(line))
        is_narrator = bool(_NARRATOR_CUE_RE.match(line))

        if not blocks:
            blocks.append(line)
            continue

        if is_speaker or is_narrator:
            blocks.append(line)
            continue

        prev = blocks[-1]
        # Join wrapped hyphenated word cleanly
        if prev.endswith("-") and len(prev) >= 2 and prev[-2].isalpha() and line[0].islower():
            blocks[-1] = prev[:-1] + line
        else:
            blocks[-1] = f"{prev} {line}"

    # 3. Break overly long monologue blocks (e.g. Part 2 / Part 4) into readable 3-sentence paragraphs
    final_paragraphs: list[str] = []
    for blk in blocks:
        blk = re.sub(r"[ \t]{2,}", " ", blk).strip()
        if len(blk) <= 520:
            final_paragraphs.append(blk)
            continue
        sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+(?=[A-Z‘'\"])", blk) if s.strip()]
        if len(sentences) <= 3:
            final_paragraphs.append(blk)
            continue
        chunk: list[str] = []
        chunk_len = 0
        for sent in sentences:
            chunk.append(sent)
            chunk_len += len(sent)
            if len(chunk) >= 3 and chunk_len >= 260:
                final_paragraphs.append(" ".join(chunk))
                chunk = []
                chunk_len = 0
        if chunk:
            final_paragraphs.append(" ".join(chunk))

    return "\n\n".join(final_paragraphs).strip()


def _clean_script_text(raw: str) -> str:
    return reflow_transcript(raw)


def extract_listening_audioscripts(pdf_doc: pymupdf.Document, test_num: int) -> dict[int, str]:
    """Extract Exam Practice audioscripts for Listening Parts 1-4 directly from PDF text layer."""
    pages = LISTENING_MAP[test_num]["scripts"]
    raw = "\n".join(pdf_doc[pno - 1].get_text("text") for pno in pages)
    cleaned = _clean_script_text(raw)

    # Split by LISTENING PART N
    part_pat = re.compile(r"(?:^|\n)\s*LISTENING\s+PART\s+([1-4])\b", re.I)
    matches = list(part_pat.finditer(cleaned))
    scripts: dict[int, str] = {}
    for i, m in enumerate(matches):
        pnum = int(m.group(1))
        end_pos = matches[i + 1].start() if i + 1 < len(matches) else len(cleaned)
        seg = cleaned[m.end() : end_pos].strip()

        # For Tests 1 & 2, multiple segments exist per part (Training vs Exam Practice).
        # Always prefer the segment containing "Exam Practice" or the longer/later segment.
        if re.match(r"^Training\b", seg, re.I) and pnum in scripts:
            continue
        if pnum in scripts and re.search(r"\bExam\s+Practice\b", seg, re.I):
            seg = re.sub(r"^Exam\s+Practice\s*", "", seg, flags=re.I).strip()
            scripts[pnum] = seg
        elif pnum not in scripts or not re.match(r"^Training\b", seg, re.I):
            seg_ep = re.sub(r"^Exam\s+Practice\s*", "", seg, flags=re.I).strip()
            if pnum not in scripts or len(seg_ep) > len(scripts[pnum]):
                scripts[pnum] = seg_ep

    return scripts


def extract_pages_text(pdf_doc: pymupdf.Document, page_nums_1idx: list[int]) -> str:
    chunks: list[str] = []
    for pno in page_nums_1idx:
        if 1 <= pno <= len(pdf_doc):
            txt = pdf_doc[pno - 1].get_text("text").strip()
            if txt:
                chunks.append(f"=== PDF PAGE {pno} ===\n{txt}")
    return "\n\n".join(chunks)


def try_extract_and_upload_diagram_image(
    pdf_doc: pymupdf.Document,
    page_nums_1idx: list[int],
    cache_tag: str,
) -> Optional[str]:
    """Extract the largest raster image (width>=250, height>=150) from Listening pages and upload to Cloudinary."""
    meta_file = CACHE_DIR / f"img_{cache_tag}.json"
    if meta_file.exists():
        try:
            saved = json.loads(meta_file.read_text(encoding="utf-8"))
            if saved.get("url"):
                return saved["url"]
        except Exception:
            pass

    best_bytes: Optional[bytes] = None
    best_ext = "png"
    best_area = 0
    for pno in page_nums_1idx:
        page = pdf_doc[pno - 1]
        for img_info in page.get_images(full=True):
            xref = img_info[0]
            try:
                base_img = pdf_doc.extract_image(xref)
                w = int(base_img.get("width", 0))
                h = int(base_img.get("height", 0))
                if w >= 250 and h >= 150 and w * h > best_area:
                    best_area = w * h
                    best_bytes = base_img["image"]
                    best_ext = base_img.get("ext", "png")
            except Exception:
                continue

    if not best_bytes:
        return None

    try:
        import cloudinary
        import cloudinary.uploader
        from app.core.config import settings

        if not (settings.CLOUDINARY_CLOUD_NAME and settings.CLOUDINARY_API_KEY and settings.CLOUDINARY_API_SECRET):
            return None
        cloudinary.config(
            cloud_name=settings.CLOUDINARY_CLOUD_NAME,
            api_key=settings.CLOUDINARY_API_KEY,
            api_secret=settings.CLOUDINARY_API_SECRET,
            secure=True,
        )
        res = cloudinary.uploader.upload(
            best_bytes,
            public_id=f"ielts_trainer_2/{cache_tag}_{uuid4().hex[:8]}.{best_ext}",
            resource_type="image",
            folder="ielts_trainer_2",
        )
        url = res.get("secure_url")
        if url:
            meta_file.write_text(json.dumps({"url": url}), encoding="utf-8")
            logger.info("Uploaded diagram image for %s -> %s", cache_tag, url)
            return url
    except Exception as exc:
        logger.warning("Skipping Cloudinary upload for %s: %s", cache_tag, exc)
    return None


# ---------------------------------------------------------------------------
# Normalizers
# ---------------------------------------------------------------------------

def normalize_question_type(raw_type: Any, fallback_text: str = "") -> QuestionType:
    s = str(raw_type or "").strip().lower().replace("-", "_").replace(" ", "_")
    if s in VALID_QUESTION_TYPES:
        return QuestionType(s)
    if s in QUESTION_TYPE_ALIASES:
        return QuestionType(QUESTION_TYPE_ALIASES[s])
    low = f"{s} {fallback_text.lower()}"
    if "true" in low and "false" in low:
        return QuestionType.TRUE_FALSE_NOT_GIVEN
    if "yes" in low and "no" in low and "not given" in low:
        return QuestionType.YES_NO_NOT_GIVEN
    if "heading" in low:
        return QuestionType.MATCHING_HEADINGS
    if "paragraph contains" in low or "which section contains" in low:
        return QuestionType.MATCHING_INFORMATION
    if "summary" in low:
        return QuestionType.SUMMARY_COMPLETION
    if "sentence" in low and "complet" in low:
        return QuestionType.SENTENCE_COMPLETION
    if "diagram" in low or "map" in low or "label" in low:
        return QuestionType.DIAGRAM_LABELING
    if "choose" in low or "multiple" in low or "letter" in low:
        return QuestionType.MULTIPLE_CHOICE
    if "short" in low and "answer" in low:
        return QuestionType.SHORT_ANSWER
    return QuestionType.NOTE_COMPLETION


def normalize_options(raw_options: Any) -> Optional[list[dict[str, str]]]:
    if not raw_options:
        return None
    if isinstance(raw_options, dict):
        result = [
            {"key": str(k).strip(), "text": str(v).strip()}
            for k, v in raw_options.items()
            if str(v).strip()
        ]
        return result or None
    if isinstance(raw_options, list):
        result: list[dict[str, str]] = []
        for idx, item in enumerate(raw_options):
            if isinstance(item, dict):
                key = str(
                    item.get("key")
                    or item.get("label")
                    or item.get("id")
                    or chr(65 + idx)
                ).strip()
                text = str(
                    item.get("text")
                    or item.get("value")
                    or item.get("content")
                    or ""
                ).strip()
                if text:
                    result.append({"key": key, "text": text})
            elif isinstance(item, str) and item.strip():
                m = re.match(r"^([A-Za-z]|[ivxIVX]+)[\.\)\:]\s*(.+)$", item.strip())
                if m:
                    result.append({"key": m.group(1), "text": m.group(2).strip()})
                else:
                    result.append({"key": chr(65 + idx), "text": item.strip()})
        return result or None
    return None


# ---------------------------------------------------------------------------
# Questions-Only Gemini JSON Prompts (No Verbatim Passage/Script Copying!)
# ---------------------------------------------------------------------------

def build_reading_questions_prompt(
    test_num: int,
    passage_num: int,
    passage_preview: str,
    questions_ocr_text: str,
    key_text: str,
) -> str:
    expected_range = {1: "1-13", 2: "14-26", 3: "27-40"}[passage_num]
    return f"""Structure the **questions ONLY** (do NOT include the reading passage text) for an IELTS Academic Reading test.
Test: IELTS Trainer 2 Academic — Reading Test {test_num}, Passage {passage_num} (expected Questions {expected_range}).

PASSAGE OPENING (for title & topic ONLY):
{passage_preview[:350]}

OCR TEXT OF THE QUESTIONS:
---
{questions_ocr_text[:16000]}
---

OFFICIAL ANSWER KEY & NOTES (ignore any "Training" section; ONLY use **Exam Practice** key for Reading Passage {passage_num}):
---
{key_text[:24000]}
---

Return STRICT JSON matching this exact schema (NO `passage_text` field):
{{
  "part_name": "Passage {passage_num}: <Passage Title>",
  "passage_title": "<Passage Title>",
  "topic": "<1-3 word topic>",
  "question_groups": [
    {{
      "name": "Questions X-Y",
      "question_type": "<one of: multiple_choice, true_false_not_given, yes_no_not_given, matching_headings, matching_information, matching_features, sentence_completion, summary_completion, note_completion, short_answer, diagram_labeling>",
      "instructions": "<Concise instructions including word limits>",
      "questions": [
        {{
          "question_number": {1 if passage_num == 1 else (14 if passage_num == 2 else 27)},
          "question_text": "<Question/statement/prompt text. Use [_______] for fill-in-the-blank items.>",
          "options": [{{"key": "A", "text": "..."}}] OR null,
          "correct_answer": "<Exact official answer from Exam Practice key>",
          "explanation": "<1 short sentence explaining the answer in Vietnamese or English>"
        }}
      ]
    }}
  ]
}}

RULES:
1. Extract EVERY question in Questions {expected_range} (13 or 14 questions).
2. Do NOT output the full reading passage text. Keep explanations to 1 short sentence (paraphrase, do NOT copy long quotes).
3. For `matching_headings`, put all headings (i, ii, iii, ...) in `options`.
4. For `matching_features` / `matching_information`, put all letter options (A, B, C, ...) in `options`.
5. For `multiple_choice`, put all letter options in `options`. For "Choose TWO letters", create 2 separate question items with 1 letter answer each.
6. For `true_false_not_given`, `yes_no_not_given`, `short_answer`, and completion types without a word box, set `options` to `null`.
"""


def build_listening_questions_prompt(
    test_num: int,
    half_num: int,
    page_text: str,
    key_text: str,
) -> str:
    part_a, part_b = (1, 2) if half_num == 1 else (3, 4)
    q_range = "1-20" if half_num == 1 else "21-40"
    return f"""Structure the **questions ONLY** (do NOT include any audioscript/transcript) for an IELTS Listening test.
Test: IELTS Trainer 2 Academic — Listening Test {test_num}, Parts {part_a} and {part_b} (Questions {q_range}).

QUESTION PAGE TEXT:
---
{page_text[:14000]}
---

OFFICIAL ANSWER KEY & NOTES (ignore any "Training" section; ONLY use **Exam Practice** key for Listening Parts {part_a} and {part_b}):
---
{key_text[:20000]}
---

Return STRICT JSON matching this exact schema (NO `transcript` field):
{{
  "parts": [
    {{
      "part_number": {part_a},
      "part_name": "Part {part_a}: <Short descriptive title>",
      "topic": "<1-3 word topic>",
      "question_groups": [
        {{
          "name": "Questions X-Y",
          "question_type": "<one of: multiple_choice, sentence_completion, summary_completion, note_completion, short_answer, diagram_labeling, matching_features>",
          "instructions": "<Concise instructions including word limit>",
          "questions": [
            {{
              "question_number": {1 if half_num == 1 else 21},
              "question_text": "<Prompt/note/table row/question text with [_______] for each blank>",
              "options": [{{"key": "A", "text": "..."}}] OR null,
              "correct_answer": "<Exact official answer from Exam Practice key>",
              "explanation": "<1 short sentence explaining the answer>"
            }}
          ]
        }}
      ]
    }},
    {{
      "part_number": {part_b},
      "part_name": "Part {part_b}: <Short descriptive title>",
      "topic": "<1-3 word topic>",
      "question_groups": [...]
    }}
  ]
}}

RULES:
1. Extract ALL 20 questions for Questions {q_range} (10 in Part {part_a} and 10 in Part {part_b}).
2. Do NOT output any audioscript/transcript. Keep explanations to 1 short sentence.
3. Map table/form/flow-chart completion to `note_completion`, using `[_______]` for blanks.
4. For map/plan/diagram labeling, use `diagram_labeling`.
5. For "Choose TWO letters", split into 2 separate question entries with 1 letter answer each.
6. Test 6 PDF page 16 has a typo 'Questions 21-15' which means 'Questions 21-25' — follow the Official Answer Key numbering.
"""


async def call_gemini_text_with_retry(
    prompt: str,
    label: str,
    max_attempts: int = 3,
) -> dict[str, Any]:
    last_err: Optional[Exception] = None
    for attempt in range(1, max_attempts + 1):
        try:
            logger.info("[%s] Calling Gemini JSON (attempt %d/%d)...", label, attempt, max_attempts)
            result = await call_gemini_json(
                prompt=prompt,
                temperature=0.1,
                timeout=120.0,
                thinking_budget=0,
                max_output_tokens=8192,
            )
            if not isinstance(result, dict):
                raise ValueError(f"Expected dict from Gemini, got {type(result).__name__}")
            return result
        except Exception as exc:
            last_err = exc
            logger.warning("[%s] Attempt %d failed: %s", label, attempt, exc)
            if attempt < max_attempts:
                await asyncio.sleep(2.5 * attempt)
    raise RuntimeError(f"[{label}] Failed after {max_attempts} attempts: {last_err}")


async def extract_reading_passage(
    sem: asyncio.Semaphore,
    pdf_doc: pymupdf.Document,
    test_num: int,
    passage_num: int,
    split_data: dict[str, str],
    force_extract: bool = False,
) -> dict[str, Any]:
    cache_file = CACHE_DIR / f"reading_t{test_num}_p{passage_num}.json"
    if cache_file.exists() and not force_extract:
        data = json.loads(cache_file.read_text(encoding="utf-8"))
        q_count = sum(len(g.get("questions", [])) for g in data.get("question_groups", []))
        if q_count >= 10 and len(data.get("passage_text", "")) >= 300:
            logger.info("[reading_t%d_p%d] Loaded from cache (%d qs)", test_num, passage_num, q_count)
            return data

    info = READING_MAP[test_num]
    key_text = extract_pages_text(pdf_doc, info["keys"])
    passage_text = split_data["passage_text"]
    questions_text = split_data["questions_text"]

    async with sem:
        prompt = build_reading_questions_prompt(
            test_num=test_num,
            passage_num=passage_num,
            passage_preview=passage_text,
            questions_ocr_text=questions_text,
            key_text=key_text,
        )
        data = await call_gemini_text_with_retry(prompt, f"reading_t{test_num}_p{passage_num}")
        # Always attach the locally OCR'd verbatim passage text (never copied via Gemini)
        data["passage_text"] = passage_text
        data["page_span"] = split_data["page_span"]
        cache_file.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        q_count = sum(len(g.get("questions", [])) for g in data.get("question_groups", []))
        logger.info(
            "[reading_t%d_p%d] Extracted & cached (%d chars passage, %d qs)",
            test_num,
            passage_num,
            len(passage_text),
            q_count,
        )
        return data


async def extract_listening_half(
    sem: asyncio.Semaphore,
    pdf_doc: pymupdf.Document,
    test_num: int,
    half_num: int,
    scripts_by_part: dict[int, str],
    force_extract: bool = False,
) -> dict[str, Any]:
    cache_file = CACHE_DIR / f"listening_t{test_num}_h{half_num}.json"
    if cache_file.exists() and not force_extract:
        data = json.loads(cache_file.read_text(encoding="utf-8"))
        q_count = sum(
            len(g.get("questions", []))
            for p in data.get("parts", [])
            for g in p.get("question_groups", [])
        )
        if q_count >= 16 and len(data.get("parts", [])) == 2:
            logger.info("[listening_t%d_h%d] Loaded from cache (%d qs)", test_num, half_num, q_count)
            return data

    info = LISTENING_MAP[test_num]
    all_pages = info["pages"]
    half_pages = all_pages[:2] if half_num == 1 else all_pages[2:]
    page_text = extract_pages_text(pdf_doc, half_pages)
    key_text = extract_pages_text(pdf_doc, info["keys"])

    async with sem:
        prompt = build_listening_questions_prompt(test_num, half_num, page_text, key_text)
        data = await call_gemini_text_with_retry(prompt, f"listening_t{test_num}_h{half_num}")

        # Attach locally extracted Exam Practice audioscripts + optional diagram images
        for part in data.get("parts", []):
            pnum = int(part.get("part_number") or 0)
            if pnum in scripts_by_part and scripts_by_part[pnum]:
                part["transcript"] = scripts_by_part[pnum]
            for grp in part.get("question_groups", []):
                qt = normalize_question_type(grp.get("question_type"), grp.get("instructions", ""))
                if qt == QuestionType.DIAGRAM_LABELING and not grp.get("image_url"):
                    page_idx = 0 if pnum in (1, 3) else 1
                    target_pages = [half_pages[page_idx]] if page_idx < len(half_pages) else half_pages
                    url = try_extract_and_upload_diagram_image(
                        pdf_doc, target_pages, f"listening_t{test_num}_p{pnum}"
                    )
                    if url:
                        grp["image_url"] = url

        cache_file.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        q_count = sum(
            len(g.get("questions", []))
            for p in data.get("parts", [])
            for g in p.get("question_groups", [])
        )
        logger.info("[listening_t%d_h%d] Extracted & cached (%d qs)", test_num, half_num, q_count)
        return data


# ---------------------------------------------------------------------------
# Database Seeding
# ---------------------------------------------------------------------------

def _load_audio_cache() -> dict[str, dict[str, Any]]:
    if AUDIO_CACHE_FILE.exists():
        try:
            data = json.loads(AUDIO_CACHE_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def _upload_single_mp3(
    test_num: int,
    part_num: int,
    track_num: int,
    mp3_path: Path,
    max_attempts: int = 3,
) -> tuple[str, dict[str, Any]]:
    import cloudinary.uploader

    key = f"t{test_num}_p{part_num}"
    last_err: Optional[Exception] = None
    for attempt in range(1, max_attempts + 1):
        try:
            logger.info(
                "[audio %s] Uploading TRACK %02d.mp3 (%.2f MB, attempt %d/%d)...",
                key,
                track_num,
                mp3_path.stat().st_size / 1024 / 1024,
                attempt,
                max_attempts,
            )
            res = cloudinary.uploader.upload(
                str(mp3_path),
                resource_type="video",
                folder="ielts_trainer_2/audio",
                public_id=f"test_{test_num}_part_{part_num}",
                overwrite=True,
                timeout=180,
            )
            url = res.get("secure_url")
            if not url:
                raise RuntimeError(f"Cloudinary returned no secure_url for {key}")
            duration = res.get("duration")
            logger.info(
                "[audio %s] Uploaded OK (duration=%ss) -> %s",
                key,
                round(duration, 1) if duration is not None else "?",
                url,
            )
            return key, {
                "url": url,
                "duration": float(duration) if duration is not None else None,
                "track": track_num,
            }
        except Exception as exc:
            last_err = exc
            logger.warning("[audio %s] Attempt %d failed: %s", key, attempt, exc)
            if attempt < max_attempts:
                time.sleep(2.5 * attempt)
    raise RuntimeError(f"[audio {key}] Failed after {max_attempts} attempts: {last_err}")


def attach_listening_audio(audio_dir: Path, max_workers: int = 4) -> None:
    """Upload all 24 official Exam Practice MP3s to Cloudinary and attach to PostgreSQL Listening tests."""
    if not audio_dir.exists():
        raise FileNotFoundError(f"Audio directory not found: {audio_dir}")

    import cloudinary
    from app.core.config import settings

    if not (
        settings.CLOUDINARY_CLOUD_NAME
        and settings.CLOUDINARY_API_KEY
        and settings.CLOUDINARY_API_SECRET
    ):
        raise RuntimeError("Cloudinary credentials are not configured in settings.")

    cloudinary.config(
        cloud_name=settings.CLOUDINARY_CLOUD_NAME,
        api_key=settings.CLOUDINARY_API_KEY,
        api_secret=settings.CLOUDINARY_API_SECRET,
        secure=True,
    )

    audio_cache = _load_audio_cache()
    todo: list[tuple[int, int, int, Path]] = []
    for t_num, part_map in sorted(LISTENING_AUDIO_TRACKS.items()):
        for p_num, track_num in sorted(part_map.items()):
            key = f"t{t_num}_p{p_num}"
            if audio_cache.get(key, {}).get("url"):
                logger.info("[audio %s] Loaded from cache (TRACK %02d.mp3)", key, track_num)
                continue
            mp3_path = audio_dir / f"TRACK {track_num:02d}.mp3"
            if not mp3_path.exists():
                raise FileNotFoundError(f"Missing MP3 file for {key}: {mp3_path}")
            todo.append((t_num, p_num, track_num, mp3_path))

    if todo:
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = {
                pool.submit(_upload_single_mp3, t, p, tr, path): f"t{t}_p{p}"
                for t, p, tr, path in todo
            }
            for fut in as_completed(futures):
                key, meta = fut.result()
                audio_cache[key] = meta
                AUDIO_CACHE_FILE.write_text(
                    json.dumps(audio_cache, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )

    db = SessionLocal()
    try:
        print("\n=== AUDIO ATTACH SUMMARY ===")
        for t_num in sorted(LISTENING_AUDIO_TRACKS):
            title = f"IELTS Trainer 2 - Listening Test {t_num}"
            test = db.query(Test).filter(Test.title == title).first()
            if not test:
                logger.warning("Test not found in DB: %s", title)
                continue
            test.description = (
                f"Official Listening Practice Test {t_num} from IELTS Trainer 2 Academic "
                "(includes official audio recordings, audioscripts & answer keys)."
            )
            updated_parts = 0
            durations: list[str] = []
            for sec in test.sections:
                for part in sorted(sec.parts, key=lambda x: x.order_number):
                    key = f"t{t_num}_p{part.order_number}"
                    meta = audio_cache.get(key)
                    if not meta or not meta.get("url"):
                        continue
                    url = meta["url"]
                    dur = meta.get("duration")
                    part.audio_url = url
                    part.instructions = (
                        f"Listen to Part {part.order_number} carefully and answer the questions."
                    )
                    if part.passage:
                        part.passage.audio_url = url
                        if dur is not None:
                            part.passage.duration_seconds = int(round(dur))
                    updated_parts += 1
                    durations.append(
                        f"P{part.order_number}={int(round(dur))}s" if dur is not None else f"P{part.order_number}=?"
                    )
            db.commit()
            print(f"updated  | {title:40s} | parts={updated_parts}/4 | {', '.join(durations)}")
    finally:
        db.close()


def fix_seeded_ielts_trainer_2_data() -> None:
    """
    Backfill existing IELTS Trainer 2 Listening tests in PostgreSQL:
      1. Reflow fragmented PDF line-wrapped transcripts into clean speaker turns / paragraphs.
      2. Populate letter options (e.g. A..I) on diagram_labeling questions whose instructions
         specify a letter range.
    """
    db = SessionLocal()
    try:
        tests = (
            db.query(Test)
            .filter(Test.title.like("IELTS Trainer 2 - Listening Test %"))
            .order_by(Test.title.asc())
            .all()
        )
        print(f"\n=== FIX DATA SUMMARY ({len(tests)} Listening tests) ===")
        for test in tests:
            reflowed_parts = 0
            updated_diag_qs = 0
            for sec in test.sections:
                for part in sorted(sec.parts, key=lambda x: x.order_number):
                    if part.passage and part.passage.text_content:
                        raw = part.passage.text_content
                        old_lines = len(raw.splitlines())
                        new_text = reflow_transcript(raw)
                        # Guard against accidental text loss (allow small drop for Q1..Q40 markers & headers)
                        if new_text and len(new_text) >= int(len(raw) * 0.90):
                            part.passage.text_content = new_text
                            part.passage.word_count = len(new_text.split())
                            new_paras = len([x for x in new_text.split("\n\n") if x.strip()])
                            reflowed_parts += 1
                            logger.info(
                                "[%s P%d] transcript reflowed: %d lines -> %d paragraphs (%d -> %d chars)",
                                test.title,
                                part.order_number,
                                old_lines,
                                new_paras,
                                len(raw),
                                len(new_text),
                            )
                        else:
                            logger.warning(
                                "[%s P%d] SKIPPED reflow (char drop too large: %d -> %d)",
                                test.title,
                                part.order_number,
                                len(raw),
                                len(new_text),
                            )

                    for grp in part.question_groups:
                        if grp.question_type == QuestionType.DIAGRAM_LABELING:
                            inferred_opts = _extract_letter_options_from_instructions(grp.instructions)
                            if not inferred_opts:
                                continue
                            for tq in grp.test_questions:
                                qb = tq.question
                                if qb and not qb.options:
                                    qb.options = inferred_opts
                                    updated_diag_qs += 1
            db.commit()
            print(
                f"fixed    | {test.title:40s} | reflowed_parts={reflowed_parts}/4 | diag_opts_filled={updated_diag_qs}"
            )
    finally:
        db.close()


def _resolve_admin_user_id(db) -> Any:
    user = db.query(User).filter(User.email == "admin@tungtung.edu.vn").first()
    if not user:
        user = (
            db.query(User)
            .filter(User.role.in_([UserRole.CENTER_ADMIN, UserRole.SYSTEM_ADMIN]))
            .first()
        )
    if not user:
        raise RuntimeError("No admin user found in database for created_by.")
    return user.id


def seed_single_test(
    db,
    *,
    title: str,
    description: str,
    instructions: str,
    skill_area: SkillArea,
    time_limit_minutes: int,
    parts_payload: list[dict[str, Any]],
    admin_id: Any,
    force: bool = False,
) -> dict[str, Any]:
    existing = db.query(Test).filter(Test.title == title).first()
    if existing:
        if not force:
            q_cnt = db.query(TestQuestion).filter(TestQuestion.test_id == existing.id).count()
            logger.info("Skipping existing test '%s' (%d qs). Use --force to re-seed.", title, q_cnt)
            return {
                "title": title,
                "status": "skipped",
                "parts": len(existing.sections[0].parts) if existing.sections else 0,
                "groups": 0,
                "questions": q_cnt,
                "answered": q_cnt,
                "passage_chars": 0,
            }
        logger.info("Deleting existing test '%s' (id=%s) for --force re-seed.", title, existing.id)
        db.delete(existing)
        db.commit()

    test = Test(
        title=title,
        description=description,
        instructions=instructions,
        test_type=TestType.IELTS_FULL,
        status=TestStatus.PUBLISHED,
        time_limit_minutes=time_limit_minutes,
        passing_score=60,
        max_attempts=10,
        randomize_questions=False,
        show_results_immediately=True,
        ai_grading_enabled=False,
        total_points=0,
        created_by=admin_id,
    )
    db.add(test)
    db.flush()

    sec_name = "Academic Reading Section" if skill_area == SkillArea.READING else "Listening Section"
    section = TestSection(
        test_id=test.id,
        name=sec_name,
        skill_area=skill_area,
        order_number=1,
        time_limit_minutes=time_limit_minutes,
        instructions=instructions,
        created_by=admin_id,
    )
    db.add(section)
    db.flush()

    global_q_order = 0
    total_groups = 0
    answered_count = 0
    total_passage_chars = 0
    content_type = "reading_passage" if skill_area == SkillArea.READING else "listening_audio"

    audio_cache = _load_audio_cache() if skill_area == SkillArea.LISTENING else {}
    test_num_match = re.search(r"Test\s+(\d+)", title, re.I)
    test_num_val = int(test_num_match.group(1)) if test_num_match else None

    for p_idx, part_data in enumerate(parts_payload, start=1):
        part_name = str(part_data.get("part_name") or f"Part {p_idx}").strip()[:255]
        passage_title = str(part_data.get("passage_title") or part_name).strip()[:255]
        text_content = str(
            part_data.get("passage_text")
            if skill_area == SkillArea.READING
            else part_data.get("transcript")
            or ""
        ).strip()
        topic = str(part_data.get("topic") or "IELTS Trainer 2").strip()[:100]
        word_count = len(text_content.split()) if text_content else 0
        total_passage_chars += len(text_content)

        cached_audio = (
            audio_cache.get(f"t{test_num_val}_p{p_idx}", {})
            if (skill_area == SkillArea.LISTENING and test_num_val is not None)
            else {}
        )
        part_audio_url = cached_audio.get("url") or None
        part_duration = (
            int(round(cached_audio["duration"]))
            if cached_audio.get("duration") is not None
            else None
        )

        passage = ContentPassage(
            title=passage_title,
            content_type=content_type,
            text_content=text_content or None,
            audio_url=part_audio_url,
            image_url=None,
            topic=topic,
            difficulty_level=DifficultyLevel.MEDIUM,
            word_count=word_count,
            duration_seconds=part_duration,
            status=ContentStatus.ACTIVE,
            created_by=admin_id,
        )
        db.add(passage)
        db.flush()

        part_qs_total = sum(len(g.get("questions", [])) for g in part_data.get("question_groups", []))
        part = TestSectionPart(
            test_section_id=section.id,
            name=part_name,
            order_number=p_idx,
            passage_id=passage.id,
            instructions=(
                "Read the passage carefully and answer the questions."
                if skill_area == SkillArea.READING
                else (
                    f"Listen to Part {p_idx} carefully and answer the questions."
                    if part_audio_url
                    else f"Listen to Part {p_idx} carefully and answer the questions. (Attach MP3 audio before live exams.)"
                )
            ),
            audio_url=part_audio_url,
            image_url=None,
            min_questions=part_qs_total or None,
            max_questions=part_qs_total or None,
            created_by=admin_id,
        )
        db.add(part)
        db.flush()

        for g_idx, g_data in enumerate(part_data.get("question_groups", []), start=1):
            questions = g_data.get("questions") or []
            if not questions:
                continue
            total_groups += 1
            g_name = str(g_data.get("name") or f"Questions Group {g_idx}").strip()[:255]
            g_instr = str(g_data.get("instructions") or "").strip()
            q_type = normalize_question_type(g_data.get("question_type"), f"{g_name} {g_instr}")

            group = QuestionGroup(
                part_id=part.id,
                name=g_name,
                instructions=g_instr or None,
                image_url=g_data.get("image_url") or None,
                order_number=g_idx,
                question_type=q_type,
                created_by=admin_id,
            )
            db.add(group)
            db.flush()

            for local_q_idx, q_data in enumerate(questions, start=1):
                global_q_order += 1
                q_num = q_data.get("question_number") or global_q_order
                q_text = str(q_data.get("question_text") or "").strip()
                if not q_text:
                    q_text = f"Question {q_num}"
                q_ans = str(q_data.get("correct_answer") or "").strip()
                if q_ans:
                    answered_count += 1
                q_expl = str(q_data.get("explanation") or "").strip() or None
                q_opts = normalize_options(q_data.get("options"))

                if q_type == QuestionType.DIAGRAM_LABELING and not q_opts:
                    q_opts = _extract_letter_options_from_instructions(g_instr)

                if q_type in (
                    QuestionType.TRUE_FALSE_NOT_GIVEN,
                    QuestionType.YES_NO_NOT_GIVEN,
                    QuestionType.SHORT_ANSWER,
                ):
                    q_opts = None

                qb = QuestionBank(
                    title=f"Q{q_num} - {title}"[:255],
                    question_text=q_text,
                    question_type=q_type,
                    skill_area=skill_area,
                    difficulty_level=DifficultyLevel.MEDIUM,
                    options=q_opts,
                    correct_answer=q_ans or None,
                    explanation=q_expl,
                    points=1,
                    tags=["ielts_trainer_2", skill_area.value, topic.lower()],
                    status=ContentStatus.ACTIVE,
                    extra_metadata={
                        "source": "IELTS Trainer 2 Academic (Cambridge)",
                        "original_question_number": q_num,
                    },
                    created_by=admin_id,
                )
                db.add(qb)
                db.flush()

                tq = TestQuestion(
                    test_id=test.id,
                    question_id=qb.id,
                    group_id=group.id,
                    order_number=global_q_order,
                    group_order_number=local_q_idx,
                    points=1,
                    required=True,
                    created_by=admin_id,
                )
                db.add(tq)

    test.total_points = global_q_order
    db.commit()

    return {
        "title": title,
        "status": "seeded",
        "parts": len(parts_payload),
        "groups": total_groups,
        "questions": global_q_order,
        "answered": answered_count,
        "passage_chars": total_passage_chars,
    }


async def run(args: argparse.Namespace) -> None:
    if not PDF_PATH.exists():
        raise FileNotFoundError(f"PDF not found: {PDF_PATH}")

    only_filter = (args.only or "").strip().lower()
    reading_targets = [
        t for t in range(1, 7)
        if not only_filter or only_filter in f"ielts trainer 2 - academic reading test {t}".lower()
    ]
    listening_targets = [
        t for t in range(1, 7)
        if not only_filter or only_filter in f"ielts trainer 2 - listening test {t}".lower()
    ]

    # Step 1: Local RapidOCR for Reading pages (cached per page)
    reading_splits: dict[tuple[int, int], dict[str, str]] = {}
    if reading_targets:
        needed_pages = sorted({pno for t in reading_targets for pno in READING_MAP[t]["pages"]})
        ocr_texts = ocr_reading_pages(needed_pages, dpi=125, max_workers=args.ocr_workers)
        for t in reading_targets:
            split_map = _split_reading_test_into_passages(READING_MAP[t]["pages"], ocr_texts)
            for pnum, sdata in split_map.items():
                reading_splits[(t, pnum)] = sdata
                logger.info(
                    "Split Reading T%d P%d (pages %s): passage=%d chars, questions=%d chars",
                    t,
                    pnum,
                    sdata["page_span"],
                    len(sdata["passage_text"]),
                    len(sdata["questions_text"]),
                )

    pdf_doc = pymupdf.open(str(PDF_PATH))
    logger.info("Opened PDF (%d pages): %s", len(pdf_doc), PDF_PATH)

    sem = asyncio.Semaphore(4)

    # Step 2: Structure Reading questions via Gemini text-only JSON
    reading_results: dict[int, list[dict[str, Any]]] = {}
    if reading_targets:
        tasks = [
            (
                t,
                p,
                extract_reading_passage(
                    sem, pdf_doc, t, p, reading_splits[(t, p)], force_extract=args.reextract
                ),
            )
            for t in reading_targets
            for p in (1, 2, 3)
        ]
        raw_out = await asyncio.gather(*(coro for _, _, coro in tasks), return_exceptions=True)
        for (t, p, _), res in zip(tasks, raw_out):
            if isinstance(res, Exception):
                logger.error("Failed reading_t%d_p%d: %s", t, p, res)
                raise res
            reading_results.setdefault(t, []).append(res)

    # Step 3: Structure Listening questions via Gemini + attach native Exam Practice audioscripts
    listening_results: dict[int, list[dict[str, Any]]] = {}
    if listening_targets:
        scripts_map = {t: extract_listening_audioscripts(pdf_doc, t) for t in listening_targets}
        tasks = [
            (
                t,
                h,
                extract_listening_half(
                    sem, pdf_doc, t, h, scripts_map[t], force_extract=args.reextract
                ),
            )
            for t in listening_targets
            for h in (1, 2)
        ]
        raw_out = await asyncio.gather(*(coro for _, _, coro in tasks), return_exceptions=True)
        for (t, h, _), res in zip(tasks, raw_out):
            if isinstance(res, Exception):
                logger.error("Failed listening_t%d_h%d: %s", t, h, res)
                raise res
            listening_results.setdefault(t, []).append(res)

    pdf_doc.close()

    # Step 4: Seed into PostgreSQL
    db = SessionLocal()
    summaries: list[dict[str, Any]] = []
    try:
        admin_id = _resolve_admin_user_id(db)
        logger.info("Using admin user created_by=%s", admin_id)

        for t in sorted(reading_results):
            title = f"IELTS Trainer 2 - Academic Reading Test {t}"

            def _p_key(d: dict[str, Any]) -> int:
                m = re.search(r"Passage\s+(\d+)", str(d.get("part_name", "")), re.I)
                return int(m.group(1)) if m else 99

            parts_payload = sorted(reading_results[t], key=_p_key)
            summary = seed_single_test(
                db,
                title=title,
                description=f"Official Academic Reading Practice Test {t} from IELTS Trainer 2 Academic (Cambridge University Press).",
                instructions=(
                    "You should spend about 20 minutes on each Reading Passage (60 minutes total). "
                    "Answer all questions based on the passages provided."
                ),
                skill_area=SkillArea.READING,
                time_limit_minutes=60,
                parts_payload=parts_payload,
                admin_id=admin_id,
                force=args.force,
            )
            summaries.append(summary)

        for t in sorted(listening_results):
            title = f"IELTS Trainer 2 - Listening Test {t}"
            all_parts: list[dict[str, Any]] = []
            for half_data in listening_results[t]:
                all_parts.extend(half_data.get("parts") or [])
            all_parts = sorted(all_parts, key=lambda x: int(x.get("part_number", 99)))

            summary = seed_single_test(
                db,
                title=title,
                description=(
                    f"Official Listening Practice Test {t} from IELTS Trainer 2 Academic "
                    "(includes full Exam Practice audioscripts & answer keys; attach MP3 audio files before live exams)."
                ),
                instructions=(
                    "You will hear four recordings. Answer all questions as you listen "
                    "(approximately 30 minutes listening + 10 minutes transfer time)."
                ),
                skill_area=SkillArea.LISTENING,
                time_limit_minutes=40,
                parts_payload=all_parts,
                admin_id=admin_id,
                force=args.force,
            )
            summaries.append(summary)

    finally:
        db.close()

    print("\n=== SEED SUMMARY ===")
    for s in summaries:
        print(
            f"{s['status']:8s} | {s['title']:42s} | parts={s['parts']} | groups={s['groups']:2d} "
            f"| qs={s['questions']:2d} | answered={s['answered']:2d} | text_chars={s['passage_chars']}"
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed all 12 tests from IELTS Trainer 2 Academic PDF.")
    parser.add_argument("--force", action="store_true", help="Delete and re-seed existing tests with matching titles.")
    parser.add_argument("--reextract", action="store_true", help="Ignore JSON cache and re-call Gemini.")
    parser.add_argument("--only", type=str, default=None, help="Filter by substring of test title.")
    parser.add_argument("--ocr-workers", type=int, default=4, help="Parallel RapidOCR worker processes.")
    parser.add_argument("--attach-audio", action="store_true", help="Upload 24 official MP3 tracks to Cloudinary and attach to Listening tests.")
    parser.add_argument("--fix-data", action="store_true", help="Reflow existing Listening transcripts and fill missing diagram_labeling letter options.")
    args = parser.parse_args()
    if args.fix_data:
        fix_seeded_ielts_trainer_2_data()
        return
    if args.attach_audio:
        attach_listening_audio(AUDIO_DIR)
        return
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
