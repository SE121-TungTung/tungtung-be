"""
Bank-Only Ingest Script for:
"C:\\Users\\Admin\\Downloads\\[IZONE] IELTS FORECAST WRITING QUÝ 2_2026.pdf"

What it does:
  - Parses 30 Academic Writing Task 1 prompts (PDF pages 3-32) and crops each chart/diagram/
    table cleanly to PNG (200 DPI) without PDF header/footer branding.
  - Fixes verified source-PDF typo on Page 22 (ĐỀ 20): PDF duplicated ĐỀ 19's rainwater text
    over a 5-stage carbonated drinks production process diagram.
  - Parses 30 Academic Writing Task 2 prompts (PDF pages 33-43), including full Vietnamese
    expert analysis, detailed outlines, and Band 8.0+ sample essays for ĐỀ 01-03.
  - Uploads cropped Task 1 PNGs to Cloudinary (cached in JSON so re-runs skip re-upload).
  - Inserts 60 canonical QuestionBank rows (is_cat_eligible=False) with structured JSONB tags
    and varied difficulty_level (NO static tests created).

Usage:
  python scripts/seeds/seed_writing_q2_2026.py --dry-run
  python scripts/seeds/seed_writing_q2_2026.py
  python scripts/seeds/seed_writing_q2_2026.py --force
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import asdict, dataclass
from decimal import Decimal
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from uuid import UUID

import pymupdf

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

DEFAULT_PDF_PATH = r"C:\Users\Admin\Downloads\[IZONE] IELTS FORECAST WRITING QUÝ 2_2026.pdf"
DATA_DIR = ROOT_DIR / "scripts" / "data"
CHARTS_DIR = DATA_DIR / "writing_q2_2026_charts"
SNAPSHOT_PATH = DATA_DIR / "writing_q2_2026.json"
IMAGE_CACHE_PATH = DATA_DIR / "writing_q2_2026_image_urls.json"

BATCH_TAG = "writing_q2_2026"
TAG_SOURCE = "izone_writing_q2_2026"
META_SOURCE = "[IZONE] IELTS FORECAST WRITING QUÝ 2/2026"

TASK1_FOOTER = (
    "\n\nSummarise the information by selecting and reporting the main features, "
    "and make comparisons where relevant. Write at least 150 words."
)
TASK2_FOOTER = (
    "\n\nGive reasons for your answer and include any relevant examples from your "
    "own knowledge or experience. Write at least 250 words."
)

# Verified source-PDF prompt typo on Page 22 (ĐỀ 20 shows carbonated drinks production diagram)
TASK1_PROMPT_OVERRIDES = {
    20: "The diagram below shows how carbonated drinks are produced.",
}


@dataclass
class WritingTask1Item:
    de_number: int
    page_number: int  # 1-indexed PDF page
    prompt_core: str
    question_text: str
    chart_type: str
    topic: str
    difficulty_level: str
    image_filename: str
    image_path: str
    image_bytes: int
    original_pdf_prompt_typo: bool = False
    image_url: Optional[str] = None


@dataclass
class WritingTask2Item:
    de_number: int
    prompt_core: str
    question_text: str
    essay_type: str
    topic: str
    difficulty_level: str
    explanation: Optional[str] = None


def normalize_text(text: str) -> str:
    replacements = {
        "\u2018": "'",
        "\u2019": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u2013": "-",
        "\u2014": "-",
        "\u2010": "-",
        "\u00a0": " ",
        "\uf0b7": "-",
        "\r": "",
    }
    for src, dst in replacements.items():
        text = text.replace(src, dst)
    # Fix hyphenated line breaks like "non-\nprinted" or "non- printed"
    text = re.sub(r"([A-Za-z])-\s*\n\s*([A-Za-z])", r"\1-\2", text)
    text = re.sub(r"\b(non|well|self|long|short|high|low|part|full|multi|over|under)-\s+([a-z])", r"\1-\2", text, flags=re.IGNORECASE)
    # Fix missing space after apostrophe typo "1970'and"
    text = re.sub(r"(\d{4})'([a-zA-Z])", r"\1 \2", text)
    text = re.sub(r"\s+", " ", text).strip()
    # Fix missing space after comma before letter ("Nowadays,young")
    text = re.sub(r",([A-Za-z])", r", \1", text)
    return text


def classify_task1(prompt: str) -> Tuple[str, str, str]:
    """Return (chart_type, topic, difficulty_level)."""
    p = prompt.lower()

    # Chart type
    if any(k in p for k in ["diagram", "stages in the recycling", "how rainwater", "carbonated drinks"]):
        chart_type = "process"
    elif any(k in p for k in ["maps below", "map below", "plans below", "plan below"]):
        chart_type = "map"
    elif (
        ("first graph" in p and "second" in p)
        or ("first chart" in p and "second chart" in p)
        or ("chart and table" in p)
        or ("graph and chart" in p)
        or ("while the second line" in p)
        or ("graphs below show" in p and "salary" in p)
    ):
        chart_type = "mixed"
    elif "table below" in p or "tables show" in p:
        chart_type = "table"
    elif "pie chart" in p:
        chart_type = "pie_chart"
    elif "bar chart" in p:
        chart_type = "bar_chart"
    elif "line graph" in p or "graph below" in p:
        chart_type = "line_graph"
    else:
        chart_type = "charts"

    # Topic
    if any(k in p for k in ["film", "ticket", "theater"]):
        topic = "Media & Culture"
    elif any(k in p for k in ["pineapple", "citrus", "banana"]):
        topic = "Agriculture & Food"
    elif any(k in p for k in ["train", "car ownership", "automobile"]):
        topic = "Transport"
    elif any(k in p for k in ["migrant", "residents from five"]):
        topic = "Demographics & Migration"
    elif any(k in p for k in ["employment", "steel industry", "salary", "graduate"]):
        topic = "Employment & Economy"
    elif any(k in p for k in ["student room", "beachfront", "zoo"]):
        topic = "Architecture & Urban"
    elif any(k in p for k in ["library", "university", "female students", "school"]):
        topic = "Education"
    elif any(k in p for k in ["waste", "recycling", "aluminum", "rainwater"]):
        topic = "Environment & Resources"
    elif "energy" in p:
        topic = "Energy"
    elif any(k in p for k in ["household", "leisure"]):
        topic = "Lifestyle & Society"
    elif any(k in p for k in ["temperature", "rainfall"]):
        topic = "Weather & Climate"
    elif any(k in p for k in ["operating system", "computer"]):
        topic = "Technology"
    elif "carbonated drinks" in p:
        topic = "Manufacturing & Process"
    else:
        topic = "General"

    # Difficulty calibration (diverse, exam-realistic)
    if chart_type in ("process", "map", "mixed"):
        diff = "hard"
    elif chart_type == "bar_chart" and ("two common" in p or "2009 survey" in p):
        diff = "easy"
    elif chart_type in ("line_graph", "bar_chart") and "1971 to 2007" in p:
        diff = "easy"
    else:
        diff = "medium"

    return chart_type, topic, diff


def classify_task2(prompt: str) -> Tuple[str, str, str]:
    """Return (essay_type, topic, difficulty_level)."""
    p = prompt.lower()

    if "causes" in p and ("measures" in p or "solve" in p):
        essay_type = "causes_solutions"
    elif "why" in p and "what could be done" in p:
        essay_type = "causes_solutions"
    elif "why" in p and ("positive or negative" in p):
        essay_type = "two_part"
    elif "in what ways" in p and "what can be done" in p:
        essay_type = "two_part"
    elif "what can the arts tell us" in p:
        essay_type = "direct_question"
    elif "advantages outweigh the disadvantages" in p or "disadvantages outweigh the advantages" in p:
        essay_type = "advantages_disadvantages"
    elif "discuss both views" in p or "consider both arguments" in p:
        essay_type = "discussion"
    elif "positive or negative development" in p or "positive or negative trend" in p:
        essay_type = "positive_negative"
    elif any(k in p for k in ["agree or disagree", "support or oppose"]):
        essay_type = "opinion"
    else:
        essay_type = "opinion"

    # Topic
    if any(k in p for k in ["freshwater", "fresh water", "environment", "local resources", "global organization"]):
        topic = "Environment"
    elif any(k in p for k in ["horizontal city", "vertical city", "large cities", "old buildings", "public parks"]):
        topic = "Urbanization & Society"
    elif any(k in p for k in ["business and cultural contact", "western-style", "imported food", "supermarket"]):
        topic = "Globalization & Culture"
    elif any(k in p for k in ["internet", "robots", "mobile phones", "communication technology", "space exploration"]):
        topic = "Technology & Science"
    elif any(k in p for k in ["schools", "students", "study in a group", "education and health"]):
        topic = "Education"
    elif any(k in p for k in ["computer games", "sports", "television", "media and sports stars"]):
        topic = "Lifestyle & Youth"
    elif any(k in p for k in ["news reports", "newspapers"]):
        topic = "Media"
    elif any(k in p for k in ["fashion", "cosmetic surgery"]):
        topic = "Consumerism & Culture"
    elif any(k in p for k in ["museums", "arts", "artists"]):
        topic = "Arts & Culture"
    else:
        topic = "Society"

    # Difficulty calibration (diverse & realistic across EASY/MEDIUM/HARD/VERY_HARD)
    if any(k in p for k in ["space exploration", "global organization", "arts tell us", "horizontal city"]):
        diff = "very_hard"
    elif any(
        k in p
        for k in [
            "cultural contact",
            "local resources",
            "robots",
            "fresh water",
            "freshwater",
            "media to focus more on problems",
            "supermarket",
            "promote their products",
        ]
    ):
        diff = "hard"
    elif any(
        k in p
        for k in [
            "computer games",
            "study in a group",
            "television",
            "old buildings",
            "cosmetic surgery",
        ]
    ):
        diff = "easy"
    else:
        diff = "medium"

    return essay_type, topic, diff


def _detect_task1_clip_rect(page: pymupdf.Page, prompt_y1: float) -> pymupdf.Rect:
    """Find clean visual bounding box below the prompt, excluding header/footer."""
    # 1. Try large outer border rectangles first (covers 22/30 pages, including stacked pairs)
    big_rects: List[pymupdf.Rect] = []
    for d in page.get_drawings():
        r = d["rect"]
        if r.width > 350 and r.height > 150 and r.y0 > max(130, prompt_y1 - 2) and r.y1 < 765:
            big_rects.append(r)

    if big_rects:
        union = pymupdf.Rect(big_rects[0])
        for r in big_rects[1:]:
            union |= r
        # Add small breathing margin inside page bounds
        pad = 6
        return pymupdf.Rect(
            max(16, union.x0 - pad),
            max(prompt_y1 + 2, union.y0 - pad),
            min(page.rect.width - 16, union.x1 + pad),
            min(766, union.y1 + pad),
        )

    # 2. Fallback: union of drawings, images, and non-footer/non-header text blocks below prompt
    fallback_rects: List[pymupdf.Rect] = []
    for d in page.get_drawings():
        r = d["rect"]
        if r.y0 >= prompt_y1 + 2 and r.y1 < 758 and r.width > 1 and r.height > 1:
            fallback_rects.append(r)

    for info in page.get_image_info(xrefs=True):
        r = pymupdf.Rect(info["bbox"])
        if r.y0 >= prompt_y1 + 2 and r.y1 < 758 and r.width > 10 and r.height > 10:
            fallback_rects.append(r)

    for b in page.get_text("blocks"):
        if b[6] == 0:  # text block
            r = pymupdf.Rect(b[:4])
            if r.y0 >= prompt_y1 + 2 and r.y1 < 758 and b[4].strip():
                fallback_rects.append(r)

    if not fallback_rects:
        raise RuntimeError(f"Could not detect chart area on PDF page {page.number + 1}")

    union = pymupdf.Rect(fallback_rects[0])
    for r in fallback_rects[1:]:
        union |= r

    pad = 12
    return pymupdf.Rect(
        max(16, union.x0 - pad),
        max(prompt_y1 + 2, union.y0 - pad),
        min(page.rect.width - 16, union.x1 + pad),
        min(766, union.y1 + pad),
    )


def parse_task1(doc: pymupdf.Document) -> List[WritingTask1Item]:
    CHARTS_DIR.mkdir(parents=True, exist_ok=True)
    items: List[WritingTask1Item] = []

    for p_idx in range(2, 32):  # PDF pages 3..32
        page = doc[p_idx]
        blocks = sorted(
            [b for b in page.get_text("blocks") if b[6] == 0 and b[4].strip()],
            key=lambda b: (round(b[1], 1), round(b[0], 1)),
        )

        de_number: Optional[int] = None
        prompt_parts: List[str] = []
        prompt_y1 = 160.0

        # Find top edge of outer chart frame (if present) so we grab EVERY prompt line cleanly above it
        big_rect_y0: Optional[float] = None
        for d in page.get_drawings():
            r = d["rect"]
            if r.width > 350 and r.height > 150 and r.y0 > 130 and r.y1 < 765:
                if big_rect_y0 is None or r.y0 < big_rect_y0:
                    big_rect_y0 = r.y0

        prompt_y_limit = (big_rect_y0 - 2) if big_rect_y0 is not None else 190.0

        for b in blocks:
            x0, y0, x1, y1, txt = b[0], b[1], b[2], b[3], b[4].strip()
            # Skip header banner & footer page number
            if y0 < 60 or y0 > 770:
                continue
            if re.fullmatch(r"TASK\s*1", txt, flags=re.IGNORECASE):
                continue
            de_match = re.fullmatch(r"ĐỀ\s*(\d{1,2})\s*:?", txt, flags=re.IGNORECASE)
            if de_match:
                de_number = int(de_match.group(1))
                continue
            if de_number is not None and y0 < prompt_y_limit:
                # Skip chart subtitles accidentally positioned right above chart box
                if txt.lower() in ("leisuare activities", "leisure activities", "school room at university"):
                    continue
                # Stop once the IELTS prompt sentence(s) have already ended with '.'
                if prompt_parts and prompt_parts[-1].rstrip().endswith("."):
                    if not re.match(r"^(The second|This|It|Write|Summarise)", txt):
                        continue
                prompt_parts.append(txt)
                prompt_y1 = max(prompt_y1, y1)

        # Handle cases where prompt blocks sit slightly above ĐỀ label in y order
        if de_number is None:
            raise ValueError(f"Could not find 'ĐỀ XX:' label on PDF page {p_idx + 1}")

        # Re-scan to catch prompt text reliably for P03 (ĐỀ 01) where prompt sits below TASK 1 & ĐỀ 01
        if not prompt_parts:
            for b in blocks:
                _, y0, _, y1, txt = b[0], b[1], b[2], b[3], b[4].strip()
                if 60 <= y0 < 240 and not re.fullmatch(r"(TASK\s*1|ĐỀ\s*\d{1,2}\s*:?)", txt, flags=re.IGNORECASE):
                    prompt_parts.append(txt)
                    prompt_y1 = max(prompt_y1, y1)

        prompt_core = normalize_text(" ".join(prompt_parts))
        typo_fixed = False
        if de_number in TASK1_PROMPT_OVERRIDES:
            prompt_core = TASK1_PROMPT_OVERRIDES[de_number]
            typo_fixed = True

        # Determine clip rect strictly below the prompt text
        clip_rect = _detect_task1_clip_rect(page, prompt_y1)
        pix = page.get_pixmap(clip=clip_rect, dpi=200, alpha=False)
        img_filename = f"task1_de_{de_number:02d}.png"
        img_path = CHARTS_DIR / img_filename
        png_bytes = pix.tobytes("png")
        img_path.write_bytes(png_bytes)

        chart_type, topic, diff = classify_task1(prompt_core)
        items.append(
            WritingTask1Item(
                de_number=de_number,
                page_number=p_idx + 1,
                prompt_core=prompt_core,
                question_text=prompt_core + TASK1_FOOTER,
                chart_type=chart_type,
                topic=topic,
                difficulty_level=diff,
                image_filename=img_filename,
                image_path=str(img_path),
                image_bytes=len(png_bytes),
                original_pdf_prompt_typo=typo_fixed,
            )
        )

    items.sort(key=lambda x: x.de_number)
    return items


def _clean_task2_section_lines(raw_text: str) -> str:
    """Clean bullet characters and excessive whitespace while preserving markdown structure."""
    text = raw_text.replace("\u2018", "'").replace("\u2019", "'").replace("\u201c", '"').replace("\u201d", '"')
    text = text.replace("\u2013", "-").replace("\u2014", "-").replace("\u00a0", " ")
    text = text.replace("\t", " ")
    lines = []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("•"):
            lines.append("- " + re.sub(r"\s+", " ", s.lstrip("•").strip()))
        elif s.startswith("‐") or s.startswith("-"):
            lines.append("  - " + re.sub(r"\s+", " ", s.lstrip("‐-").strip()))
        else:
            lines.append(re.sub(r"\s+", " ", s))
    return "\n".join(lines)


def _format_sample_essay(paragraphs: List[str], word_count_line: Optional[str] = None) -> str:
    joined = "\n\n".join(re.sub(r"\s+", " ", p).strip() for p in paragraphs if p.strip())
    if word_count_line:
        joined += f"\n\n*{word_count_line.strip()}*"
    return joined


def _parse_task2_first_three(doc: pymupdf.Document) -> Dict[int, Tuple[str, str]]:
    """
    Explicitly handle PDF pages 33-38 (ĐỀ 01, 02, 03) where analyses, outlines,
    and Band 8.0+ sample essays span across page breaks (including P36 where ĐỀ 03's
    prompt sits above the end of ĐỀ 02's essay).
    """
    def page_blocks(p_idx: int) -> List[Tuple[float, float, float, float, str]]:
        return sorted(
            [(b[0], b[1], b[2], b[3], b[4].strip()) for b in doc[p_idx].get_text("blocks") if b[6] == 0 and b[4].strip() and 60 <= b[1] <= 765],
            key=lambda b: (round(b[1], 1), round(b[0], 1)),
        )

    def extract_text_between(p_idxs: List[int]) -> str:
        parts = []
        for pi in p_idxs:
            parts.append("\n".join(b[4] for b in page_blocks(pi)))
        return "\n".join(parts)

    # ĐỀ 01 (P33-P34)
    p33 = page_blocks(32)
    p34 = page_blocks(33)
    de1_prompt = normalize_text(
        " ".join(
            b[4] for b in p33
            if not re.fullmatch(r"(TASK\s*2|ĐỀ\s*01\s*:?)", b[4], flags=re.IGNORECASE)
            and b[1] < 210
        )
    )
    de1_analysis_plan = "\n".join(b[4] for b in p33 if b[1] >= 210)
    de1_essay_raw = "\n".join(b[4] for b in p34)
    de1_exp = (
        _clean_task2_section_lines(de1_analysis_plan)
        .replace("1. Phân Tích Đề Bài & Chuyên Gia Nhận Định:", "### Phân tích đề bài & Nhận định")
        .replace("2. Detailed Plan:", "\n### Dàn ý chi tiết (Detailed Plan)")
        + "\n\n### Bài mẫu tham khảo (Band 8.0+)\n\n"
        + _clean_task2_section_lines(de1_essay_raw.replace("3. Sample Essay (Band 8.0+):", ""))
    )

    # ĐỀ 02 (P35 + essay continuation on P36 BEFORE "ĐỀ 03:")
    p35 = page_blocks(34)
    p36 = page_blocks(35)
    de2_prompt = normalize_text(
        " ".join(
            b[4] for b in p35
            if not re.fullmatch(r"ĐỀ\s*02\s*:?", b[4], flags=re.IGNORECASE)
            and b[1] < 180
        )
    )
    de2_body_p35 = "\n".join(b[4] for b in p35 if b[1] >= 180)
    de2_cont = []
    de3_prompt_parts = []
    de3_analysis_p36 = []
    p36_stage = "de2_cont"  # de2_cont -> de3_prompt -> de3_analysis
    for b in sorted(p36, key=lambda x: x[1]):
        txt = b[4]
        if re.fullmatch(r"ĐỀ\s*03\s*:?", txt, flags=re.IGNORECASE):
            p36_stage = "de3_prompt"
            continue
        if txt.startswith("1. Phân Tích"):
            p36_stage = "de3_analysis"
        if p36_stage == "de2_cont":
            de2_cont.append(txt)
        elif p36_stage == "de3_prompt":
            de3_prompt_parts.append(txt)
        else:
            de3_analysis_p36.append(txt)

    de2_exp = (
        _clean_task2_section_lines(de2_body_p35)
        .replace("1. Phân Tích Đề Bài & Chuyên Gia Nhận Định:", "### Phân tích đề bài & Nhận định")
        .replace("2. Detailed Plan:", "\n### Dàn ý chi tiết (Detailed Plan)")
        .replace("3. Sample Essay (Band 8.0+):", "\n### Bài mẫu tham khảo (Band 8.0+)")
        + " "
        + _clean_task2_section_lines("\n".join(de2_cont))
    )

    # ĐỀ 03 (P36 middle + analysis + P37 + P38 top before ĐỀ 04)
    de3_prompt = normalize_text(" ".join(de3_prompt_parts))

    p37 = page_blocks(36)
    p38 = page_blocks(37)
    de3_p38_top = []
    for b in p38:
        if re.fullmatch(r"ĐỀ\s*04\s*:?", b[4], flags=re.IGNORECASE):
            break
        de3_p38_top.append(b[4])

    de3_raw = "\n".join(de3_analysis_p36) + "\n" + "\n".join(b[4] for b in p37) + "\n" + "\n".join(de3_p38_top)
    de3_exp = (
        _clean_task2_section_lines(de3_raw)
        .replace("1. Phân Tích Đề Bài & Chuyên Gia Nhận Định:", "### Phân tích đề bài & Nhận định")
        .replace("2. Detailed Plan :", "\n### Dàn ý chi tiết (Detailed Plan)")
        .replace("2. Detailed Plan:", "\n### Dàn ý chi tiết (Detailed Plan)")
        .replace("3. Sample Essay (Band 8.0+):", "\n### Bài mẫu tham khảo (Band 8.0+)")
    )

    return {
        1: (de1_prompt, de1_exp.strip()),
        2: (de2_prompt, de2_exp.strip()),
        3: (de3_prompt, de3_exp.strip()),
    }


def parse_task2(doc: pymupdf.Document) -> List[WritingTask2Item]:
    first_three = _parse_task2_first_three(doc)
    raw_prompts: Dict[int, Tuple[str, Optional[str]]] = {
        k: (v[0], v[1]) for k, v in first_three.items()
    }

    # Parse ĐỀ 04..30 from PDF pages 38..43 (0-indexed 37..42)
    for p_idx in range(37, 43):
        blocks = sorted(
            [
                (b[0], b[1], b[2], b[3], b[4].strip())
                for b in doc[p_idx].get_text("blocks")
                if b[6] == 0 and b[4].strip() and 60 <= b[1] <= 765
            ],
            key=lambda b: (round(b[1], 1), round(b[0], 1)),
        )
        current_de: Optional[int] = None
        buf: List[str] = []

        def flush_de() -> None:
            nonlocal current_de, buf
            if current_de is not None and buf:
                raw_prompts[current_de] = (normalize_text(" ".join(buf)), None)
            current_de = None
            buf = []

        for _, y0, _, _, txt in blocks:
            de_match = re.fullmatch(r"ĐỀ\s*(\d{1,2})\s*:?", txt, flags=re.IGNORECASE)
            if de_match:
                flush_de()
                current_de = int(de_match.group(1))
                continue
            if current_de is not None:
                buf.append(txt)
        flush_de()

    items: List[WritingTask2Item] = []
    for de_num in sorted(raw_prompts.keys()):
        prompt_core, explanation = raw_prompts[de_num]
        essay_type, topic, diff = classify_task2(prompt_core)
        items.append(
            WritingTask2Item(
                de_number=de_num,
                prompt_core=prompt_core,
                question_text=prompt_core + TASK2_FOOTER,
                essay_type=essay_type,
                topic=topic,
                difficulty_level=diff,
                explanation=explanation,
            )
        )
    return items


def validate_all(t1: List[WritingTask1Item], t2: List[WritingTask2Item]) -> None:
    if len(t1) != 30 or [x.de_number for x in t1] != list(range(1, 31)):
        raise AssertionError(f"Task 1 expected ĐỀ 1..30 (30 items), got {[x.de_number for x in t1]}")
    for item in t1:
        if len(item.prompt_core) < 30:
            raise AssertionError(f"Task 1 ĐỀ {item.de_number} prompt too short: {item.prompt_core!r}")
        if not item.prompt_core.endswith("."):
            raise AssertionError(f"Task 1 ĐỀ {item.de_number} prompt missing trailing '.': {item.prompt_core!r}")
        if item.image_bytes < 5000:
            raise AssertionError(f"Task 1 ĐỀ {item.de_number} PNG too small ({item.image_bytes} bytes)")

    if len(t2) != 30 or [x.de_number for x in t2] != list(range(1, 31)):
        raise AssertionError(f"Task 2 expected ĐỀ 1..30 (30 items), got {[x.de_number for x in t2]}")
    for item in t2:
        if len(item.prompt_core) < 40:
            raise AssertionError(f"Task 2 ĐỀ {item.de_number} prompt too short: {item.prompt_core!r}")
        if not (item.prompt_core.endswith("?") or item.prompt_core.endswith(".")):
            raise AssertionError(f"Task 2 ĐỀ {item.de_number} prompt missing terminal punctuation: {item.prompt_core!r}")
        if item.de_number in (1, 2, 3):
            if not item.explanation or "Bài mẫu tham khảo" not in item.explanation:
                raise AssertionError(f"Task 2 ĐỀ {item.de_number} missing Band 8.0+ sample essay explanation")


def upload_task1_images(t1_items: List[WritingTask1Item]) -> None:
    from app.services.infra.cloudinary import upload_bytes_to_cloudinary

    cache: Dict[str, str] = {}
    if IMAGE_CACHE_PATH.exists():
        cache = json.loads(IMAGE_CACHE_PATH.read_text(encoding="utf-8"))

    uploaded_count = 0
    for item in t1_items:
        key = item.image_filename
        if key in cache and cache[key].startswith("https://"):
            item.image_url = cache[key]
            continue
        png_bytes = Path(item.image_path).read_bytes()
        public_stem = Path(item.image_filename).stem
        res = upload_bytes_to_cloudinary(
            png_bytes,
            filename=public_stem,
            folder_name="ielts_writing_q2_2026",
            resource_type="image",
            overwrite=True,
        )
        item.image_url = res["file_url"]
        cache[key] = item.image_url
        uploaded_count += 1
        IMAGE_CACHE_PATH.write_text(json.dumps(cache, indent=2), encoding="utf-8")

    print(f"[*] Cloudinary images ready: {uploaded_count} uploaded, {len(t1_items) - uploaded_count} reused from cache.")


def _resolve_admin_id(db) -> UUID:
    from app.models.user import User, UserRole

    admin = db.query(User).filter(User.email == "admin@tungtung.edu.vn").first()
    if admin:
        return admin.id
    admin = db.query(User).filter(User.role.in_([UserRole.CENTER_ADMIN, UserRole.SYSTEM_ADMIN])).first()
    if admin:
        return admin.id
    fallback = db.query(User).first()
    if not fallback:
        raise RuntimeError("No user found in users table.")
    return fallback.id


def seed_to_db(t1_items: List[WritingTask1Item], t2_items: List[WritingTask2Item], force: bool) -> None:
    from app.core.database import SessionLocal
    from app.models.test import (
        ContentStatus,
        DifficultyLevel,
        QuestionBank,
        QuestionType,
        SkillArea,
        TestQuestion,
        TestResponse,
    )

    diff_map = {
        "very_easy": DifficultyLevel.VERY_EASY,
        "easy": DifficultyLevel.EASY,
        "medium": DifficultyLevel.MEDIUM,
        "hard": DifficultyLevel.HARD,
        "very_hard": DifficultyLevel.VERY_HARD,
    }

    db = SessionLocal()
    try:
        existing = (
            db.query(QuestionBank)
            .filter(QuestionBank.extra_metadata["batch_tag"].astext == BATCH_TAG)
            .all()
        )
        if existing and not force:
            print(f"[INFO] Found {len(existing)} existing Writing Q2/2026 questions. Run with --force to replace safely.")
            return

        if existing and force:
            deleted = 0
            skipped = 0
            for qb in existing:
                used = (
                    db.query(TestQuestion).filter(TestQuestion.question_id == qb.id).count()
                    + db.query(TestResponse).filter(TestResponse.question_id == qb.id).count()
                )
                if used > 0:
                    skipped += 1
                    continue
                db.delete(qb)
                deleted += 1
            db.flush()
            print(f"[FORCE] Removed {deleted} unreferenced old Writing Q2/2026 questions (skipped {skipped} referenced).")

        existing_keys = {
            (qb.extra_metadata or {}).get("canonical_key")
            for qb in db.query(QuestionBank)
            .filter(QuestionBank.extra_metadata["batch_tag"].astext == BATCH_TAG)
            .all()
        }

        admin_id = _resolve_admin_id(db)
        inserted = 0

        for item in t1_items:
            ck = f"w1:{item.de_number:02d}"
            if ck in existing_keys:
                continue
            title_suffix = item.prompt_core[:90].rstrip()
            qb = QuestionBank(
                title=f"Writing Task 1 (Q2/2026 #{item.de_number:02d}) - {item.chart_type.replace('_', ' ').title()}: {title_suffix}"[:255],
                question_text=item.question_text,
                question_type=QuestionType.WRITING_TASK_1,
                skill_area=SkillArea.WRITING,
                difficulty_level=diff_map[item.difficulty_level],
                image_url=item.image_url,
                points=Decimal("3.00"),
                tags={
                    "topic": item.topic,
                    "chart_type": item.chart_type,
                    "part": "task_1",
                    "source": TAG_SOURCE,
                },
                status=ContentStatus.ACTIVE,
                is_cat_eligible=False,
                extra_metadata={
                    "batch_tag": BATCH_TAG,
                    "source": META_SOURCE,
                    "de_number": item.de_number,
                    "canonical_key": ck,
                    "original_pdf_prompt_typo": item.original_pdf_prompt_typo,
                    "has_sample_essay": False,
                },
                created_by=admin_id,
            )
            db.add(qb)
            inserted += 1

        for item in t2_items:
            ck = f"w2:{item.de_number:02d}"
            if ck in existing_keys:
                continue
            title_suffix = item.prompt_core[:90].rstrip()
            qb = QuestionBank(
                title=f"Writing Task 2 (Q2/2026 #{item.de_number:02d}) - {item.essay_type.replace('_', ' ').title()}: {title_suffix}"[:255],
                question_text=item.question_text,
                question_type=QuestionType.WRITING_TASK_2,
                skill_area=SkillArea.WRITING,
                difficulty_level=diff_map[item.difficulty_level],
                explanation=item.explanation,
                points=Decimal("6.00"),
                tags={
                    "topic": item.topic,
                    "essay_type": item.essay_type,
                    "part": "task_2",
                    "source": TAG_SOURCE,
                },
                status=ContentStatus.ACTIVE,
                is_cat_eligible=False,
                extra_metadata={
                    "batch_tag": BATCH_TAG,
                    "source": META_SOURCE,
                    "de_number": item.de_number,
                    "canonical_key": ck,
                    "has_sample_essay": bool(item.explanation),
                },
                created_by=admin_id,
            )
            db.add(qb)
            inserted += 1

        db.commit()
        print(f"[SUCCESS] Inserted {inserted} canonical Writing Q2/2026 questions into question_bank (0 static tests created).")
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def save_snapshot(t1: List[WritingTask1Item], t2: List[WritingTask2Item]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "source_pdf": META_SOURCE,
        "summary": {
            "task_1_count": len(t1),
            "task_2_count": len(t2),
            "task_2_with_sample_essay": sum(1 for x in t2 if x.explanation),
        },
        "task_1": [asdict(x) for x in t1],
        "task_2": [asdict(x) for x in t2],
    }
    SNAPSHOT_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def load_snapshot(path: Path) -> Tuple[List[WritingTask1Item], List[WritingTask2Item]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    t1 = [WritingTask1Item(**x) for x in raw["task_1"]]
    t2 = [WritingTask2Item(**x) for x in raw["task_2"]]
    validate_all(t1, t2)
    return t1, t2


def main() -> None:
    parser = argparse.ArgumentParser(description="Ingest Writing Q2/2026 PDF into QuestionBank.")
    parser.add_argument("--pdf", default=DEFAULT_PDF_PATH)
    parser.add_argument(
        "--from-snapshot",
        default=None,
        help="Load parsed questions and pre-uploaded Cloudinary URLs from JSON snapshot (ideal for VPS).",
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()

    if args.from_snapshot:
        snap_path = Path(args.from_snapshot)
        print(f"[*] Loading snapshot: {snap_path}")
        t1_items, t2_items = load_snapshot(snap_path)
    else:
        pdf_path = Path(args.pdf)
        if not pdf_path.exists():
            raise FileNotFoundError(f"PDF not found: {pdf_path}")

        doc = pymupdf.open(str(pdf_path))
        try:
            t1_items = parse_task1(doc)
            t2_items = parse_task2(doc)
        finally:
            doc.close()

        validate_all(t1_items, t2_items)
        save_snapshot(t1_items, t2_items)

    from collections import Counter
    print("\n================ WRITING Q2/2026 SUMMARY ================")
    print(f"Task 1: {len(t1_items)} items | charts={dict(Counter(x.chart_type for x in t1_items))}")
    print(f"Task 1 difficulty: {dict(Counter(x.difficulty_level for x in t1_items))}")
    print(f"Task 2: {len(t2_items)} items | types={dict(Counter(x.essay_type for x in t2_items))}")
    print(f"Task 2 difficulty: {dict(Counter(x.difficulty_level for x in t2_items))}")
    print(f"Task 2 with Band 8.0+ sample essays: {sum(1 for x in t2_items if x.explanation)}")
    print(f"Snapshot: {SNAPSHOT_PATH}")
    print("=========================================================\n")

    if args.dry_run:
        print("[DRY-RUN] Validation passed. Inspect PNGs in:", CHARTS_DIR)
        return

    if args.from_snapshot:
        missing_urls = [x.de_number for x in t1_items if not (x.image_url or "").startswith("https://")]
        if missing_urls:
            raise RuntimeError(f"Snapshot missing Cloudinary image_url for Task 1 DE: {missing_urls}")
    else:
        upload_task1_images(t1_items)
        save_snapshot(t1_items, t2_items)
    seed_to_db(t1_items, t2_items, force=args.force)


if __name__ == "__main__":
    main()
