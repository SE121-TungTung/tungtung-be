"""AI Exam Ingestion Agent — trích xuất đề thi từ PDF / DOCX / TXT / ảnh sang JSON chuẩn TestBuilder.

Phase 2 upgrades:
- Preserves DOCX <w:tbl> tables as Markdown tables for Table/Note Completion.
- Multi-page PDF page-batching (> 6 pages with extractable text) to prevent JSON truncation.
- Uploads extracted images to Cloudinary (exam_imports) with graceful Base64 fallback.
- Attaches per-question ai_review_meta (confidence, answer_source, review_flags, suggested_answer).
- Async job store (Redis TTL 1800s + in-memory fallback) for true step-by-step progress polling.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import mimetypes
import os
import re
import uuid
import xml.etree.ElementTree as ET
import zipfile
from typing import Any, Callable, Optional

from fastapi import UploadFile
from PIL import Image

from app.core.exceptions import APIException
from app.core.redis import redis_manager
from app.models.test import DifficultyLevel, QuestionType, SkillArea
from app.services.infra.gemini_client import call_gemini_multimodal_json

logger = logging.getLogger(__name__)

MAX_FILE_SIZE_BYTES = 15 * 1024 * 1024  # 15 MB
MAX_EXTRACTED_IMAGES = 12
MIN_IMAGE_BYTES = 4 * 1024  # skip tiny icons/bullets
MIN_IMAGE_DIM = 64
IMPORT_JOB_TTL_SECONDS = 1800
_PDF_BATCH_SIZE = 5

ALLOWED_EXTENSIONS = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}

VALID_SKILL_AREAS = {s.value for s in SkillArea}
VALID_QUESTION_TYPES = {q.value for q in QuestionType}
VALID_DIFFICULTY_LEVELS = {d.value for d in DifficultyLevel}

_SUBJECTIVE_TYPES = {
    QuestionType.WRITING_TASK_1.value,
    QuestionType.WRITING_TASK_2.value,
    QuestionType.SPEAKING_PART_1.value,
    QuestionType.SPEAKING_PART_2.value,
    QuestionType.SPEAKING_PART_3.value,
}
_VISUAL_REQUIRED_TYPES = {
    QuestionType.WRITING_TASK_1.value,
    QuestionType.DIAGRAM_LABELING.value,
}
_MATCHING_BANK_TYPES = {
    QuestionType.MATCHING_HEADINGS.value,
    QuestionType.MATCHING_INFORMATION.value,
    QuestionType.MATCHING_FEATURES.value,
}

# In-memory fallback when Redis isn't initialized (local dev / unit tests)
_LOCAL_IMPORT_JOBS: dict[str, dict[str, Any]] = {}


def _job_redis_key(job_id: str) -> str:
    return f"exam_import_job:{job_id}"


def _prune_local_jobs() -> None:
    if len(_LOCAL_IMPORT_JOBS) > 100:
        for old_key in list(_LOCAL_IMPORT_JOBS.keys())[: len(_LOCAL_IMPORT_JOBS) - 100]:
            _LOCAL_IMPORT_JOBS.pop(old_key, None)


async def _save_import_job(snapshot: dict[str, Any]) -> None:
    job_id = str(snapshot["job_id"])
    _LOCAL_IMPORT_JOBS[job_id] = snapshot
    _prune_local_jobs()
    client = redis_manager.redis_client
    if client is not None:
        try:
            await client.setex(
                _job_redis_key(job_id),
                IMPORT_JOB_TTL_SECONDS,
                json.dumps(snapshot, ensure_ascii=False),
            )
        except Exception as exc:
            logger.warning("Failed to persist import job %s to Redis: %s", job_id, exc)


async def get_import_job(job_id: str) -> Optional[dict[str, Any]]:
    client = redis_manager.redis_client
    if client is not None:
        try:
            raw = await client.get(_job_redis_key(job_id))
            if raw:
                return json.loads(raw)
        except Exception as exc:
            logger.warning("Failed to read import job %s from Redis: %s", job_id, exc)
    return _LOCAL_IMPORT_JOBS.get(job_id)


async def create_import_job(
    *,
    owner_id: str,
    file_name: str,
    skill_hint: Optional[str],
    auto_explanations: bool,
    auto_suggest_answers: bool,
) -> dict[str, Any]:
    job_id = str(uuid.uuid4())
    snapshot: dict[str, Any] = {
        "job_id": job_id,
        "owner_id": str(owner_id),
        "file_name": file_name,
        "skill_hint": skill_hint,
        "auto_explanations": auto_explanations,
        "auto_suggest_answers": auto_suggest_answers,
        "status": "queued",
        "stage": "queued",
        "stage_label": "Đang khởi tạo tiến trình phân tích",
        "progress_percent": 5,
        "pages_total": 1,
        "pages_processed": 0,
        "images_extracted": 0,
        "questions_detected": 0,
        "error": None,
        "result": None,
    }
    await _save_import_job(snapshot)
    return snapshot


# ============================================================
# DOCUMENT & IMAGE EXTRACTION HELPERS
# ============================================================

def _extract_docx_text(raw_bytes: bytes) -> str:
    """Trích xuất văn bản và bảng (<w:tbl> -> Markdown table) từ file .docx theo đúng thứ tự tài liệu."""
    try:
        with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
            xml_bytes = zf.read("word/document.xml")
    except Exception as exc:
        raise APIException(
            status_code=400,
            code="DOCX_PARSE_ERROR",
            message=f"Không thể đọc nội dung file DOCX: {type(exc).__name__}",
        )

    w_ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    root = ET.fromstring(xml_bytes)
    body = root.find(f"{w_ns}body")
    if body is None:
        return ""

    blocks: list[str] = []

    def _para_text(para_el: ET.Element) -> str:
        texts = [node.text for node in para_el.findall(".//w:t", ns) if node.text]
        return "".join(texts).strip()

    for child in body:
        if child.tag == f"{w_ns}p":
            line = _para_text(child)
            if line:
                blocks.append(line)
        elif child.tag == f"{w_ns}tbl":
            table_rows: list[list[str]] = []
            for tr in child.findall(f"{w_ns}tr"):
                row_cells: list[str] = []
                for tc in tr.findall(f"{w_ns}tc"):
                    cell_lines = [_para_text(p) for p in tc.findall(f"{w_ns}p") if _para_text(p)]
                    cell_text = " ".join(cell_lines).replace("|", "/")
                    row_cells.append(cell_text)
                if any(c.strip() for c in row_cells):
                    table_rows.append(row_cells)
            if table_rows:
                col_count = max(len(r) for r in table_rows)
                padded = [r + [""] * (col_count - len(r)) for r in table_rows]
                header = "| " + " | ".join(c or f"Col {i + 1}" for i, c in enumerate(padded[0])) + " |"
                sep = "| " + " | ".join("---" for _ in range(col_count)) + " |"
                body_lines = ["| " + " | ".join(r) + " |" for r in padded[1:]]
                blocks.append("\n".join([header, sep, *body_lines]))

    return "\n\n".join(blocks)


def _inspect_pdf_pages(raw_bytes: bytes) -> tuple[int, list[str]]:
    """Inspect PDF page count and extract plain text per page via PyMuPDF."""
    try:
        import pymupdf  # PyMuPDF

        doc = pymupdf.open(stream=raw_bytes, filetype="pdf")
    except Exception:
        return 1, []
    try:
        page_texts = [doc[i].get_text("text") or "" for i in range(len(doc))]
        return max(1, len(doc)), page_texts
    finally:
        doc.close()


def _encode_image_asset(
    raw_img: bytes,
    name: str,
    mime_type: str,
    source: str,
    idx: int,
    page_number: Optional[int] = None,
    label: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    if len(raw_img) < MIN_IMAGE_BYTES:
        return None
    try:
        with Image.open(io.BytesIO(raw_img)) as im:
            width, height = im.size
            if width < MIN_IMAGE_DIM or height < MIN_IMAGE_DIM:
                return None
    except Exception:
        return None

    b64 = base64.b64encode(raw_img).decode("ascii")
    return {
        "id": f"img-{idx}",
        "name": name,
        "label": label or name,
        "mime_type": mime_type,
        "width": width,
        "height": height,
        "source": source,
        "page_number": page_number,
        "data_url": f"data:{mime_type};base64,{b64}",
        "_raw_bytes": raw_img,
    }


def _extract_docx_images(raw_bytes: bytes) -> list[dict[str, Any]]:
    """Trích xuất ảnh nhúng từ word/media/* trong file .docx."""
    assets: list[dict[str, Any]] = []
    try:
        with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
            media_names = sorted(
                n for n in zf.namelist() if n.startswith("word/media/") and not n.endswith("/")
            )
            for media_name in media_names:
                if len(assets) >= MAX_EXTRACTED_IMAGES:
                    break
                ext = os.path.splitext(media_name)[1].lower()
                if ext not in (".png", ".jpg", ".jpeg", ".webp", ".gif"):
                    continue
                img_bytes = zf.read(media_name)
                mime_type = (
                    mimetypes.guess_type(media_name)[0]
                    or ("image/jpeg" if ext in (".jpg", ".jpeg") else "image/png")
                )
                asset = _encode_image_asset(
                    raw_img=img_bytes,
                    name=os.path.basename(media_name),
                    mime_type=mime_type,
                    source="docx_embedded",
                    idx=len(assets) + 1,
                )
                if asset:
                    assets.append(asset)
    except Exception:
        return []
    return assets


def _extract_pdf_images(raw_bytes: bytes) -> list[dict[str, Any]]:
    """Trích xuất ảnh nhúng từ file PDF bằng PyMuPDF (fitz)."""
    assets: list[dict[str, Any]] = []
    try:
        import pymupdf  # PyMuPDF

        doc = pymupdf.open(stream=raw_bytes, filetype="pdf")
    except Exception:
        return []

    seen_xrefs: set[int] = set()
    try:
        for page_idx in range(len(doc)):
            if len(assets) >= MAX_EXTRACTED_IMAGES:
                break
            page = doc[page_idx]
            for img_info in page.get_images(full=True):
                if len(assets) >= MAX_EXTRACTED_IMAGES:
                    break
                xref = img_info[0]
                if xref in seen_xrefs:
                    continue
                seen_xrefs.add(xref)
                try:
                    extracted = doc.extract_image(xref)
                    img_bytes = extracted.get("image")
                    ext = (extracted.get("ext") or "png").lower()
                    if not img_bytes:
                        continue
                    mime_type = "image/jpeg" if ext in ("jpg", "jpeg") else f"image/{ext}"
                    asset = _encode_image_asset(
                        raw_img=img_bytes,
                        name=f"page-{page_idx + 1}-img-{len(assets) + 1}.{ext}",
                        mime_type=mime_type,
                        source="pdf_embedded",
                        idx=len(assets) + 1,
                        page_number=page_idx + 1,
                        label=f"Trang {page_idx + 1} · Hình {len(assets) + 1}",
                    )
                    if asset:
                        assets.append(asset)
                except Exception:
                    continue
    finally:
        doc.close()
    return assets


def _extract_image_regions(
    raw_bytes: bytes,
    file_name: str,
    mime_type: str,
    visual_regions: Any,
) -> list[dict[str, Any]]:
    """Cắt các vùng biểu đồ/sơ đồ từ ảnh chụp đề thi theo bounding box (0–1000)."""
    assets: list[dict[str, Any]] = []
    try:
        with Image.open(io.BytesIO(raw_bytes)) as full_img:
            width, height = full_img.size
            if isinstance(visual_regions, list):
                for region in visual_regions:
                    if len(assets) >= MAX_EXTRACTED_IMAGES:
                        break
                    if not isinstance(region, dict):
                        continue
                    box = region.get("box_2d")
                    if not isinstance(box, list) or len(box) != 4:
                        continue
                    try:
                        y1, x1, y2, x2 = [float(v) for v in box]
                    except (TypeError, ValueError):
                        continue
                    left = max(0, min(width - 1, int(x1 / 1000 * width)))
                    top = max(0, min(height - 1, int(y1 / 1000 * height)))
                    right = max(left + 1, min(width, int(x2 / 1000 * width)))
                    bottom = max(top + 1, min(height, int(y2 / 1000 * height)))
                    if (right - left) < MIN_IMAGE_DIM or (bottom - top) < MIN_IMAGE_DIM:
                        continue
                    cropped = full_img.crop((left, top, right, bottom))
                    buf = io.BytesIO()
                    cropped.save(buf, format="PNG")
                    label = str(region.get("label") or f"Hình cắt {len(assets) + 1}").strip()
                    asset = _encode_image_asset(
                        raw_img=buf.getvalue(),
                        name=f"crop-{len(assets) + 1}.png",
                        mime_type="image/png",
                        source="image_crop",
                        idx=len(assets) + 1,
                        label=label,
                    )
                    if asset:
                        assets.append(asset)
    except Exception:
        pass

    if not assets:
        fallback = _encode_image_asset(
            raw_img=raw_bytes,
            name=file_name,
            mime_type=mime_type,
            source="uploaded_image",
            idx=1,
            label=f"Ảnh gốc: {file_name}",
        )
        if fallback:
            assets.append(fallback)

    return assets


async def _persist_extracted_images(assets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Upload extracted images to Cloudinary (exam_imports) to avoid bloated Base64 JSON payloads.
    Falls back cleanly to Base64 data_url if Cloudinary is unavailable or unconfigured.
    """
    persisted: list[dict[str, Any]] = []
    for raw_asset in assets:
        asset = {k: v for k, v in raw_asset.items() if k != "_raw_bytes"}
        raw_bytes = raw_asset.get("_raw_bytes")
        if raw_bytes:
            try:
                import cloudinary.uploader

                def _upload_sync(payload_bytes: bytes, pub_name: str) -> dict[str, Any]:
                    return cloudinary.uploader.upload(
                        io.BytesIO(payload_bytes),
                        folder="exam_imports",
                        resource_type="image",
                        public_id=f"{uuid.uuid4().hex[:12]}_{os.path.splitext(pub_name)[0][:32]}",
                    )

                upload_res = await asyncio.to_thread(_upload_sync, raw_bytes, asset["name"])
                secure_url = upload_res.get("secure_url") if isinstance(upload_res, dict) else None
                if secure_url:
                    asset["url"] = secure_url
                    asset.pop("data_url", None)
            except Exception as exc:
                logger.info("Cloudinary upload skipped for extracted image %s (using data_url fallback): %s", asset.get("name"), exc)
        persisted.append(asset)
    return persisted


# ============================================================
# PROMPT & NORMALIZATION WITH CONFIDENCE + REVIEW FLAGS
# ============================================================

def _build_extraction_prompt(
    file_name: str,
    skill_hint: Optional[str],
    auto_explanations: bool,
    extracted_text: Optional[str] = None,
    batch_note: Optional[str] = None,
) -> str:
    skill_instruction = (
        f"Ưu tiên phân loại kỹ năng chính là '{skill_hint}'."
        if skill_hint and skill_hint in VALID_SKILL_AREAS
        else "Tự động nhận diện kỹ năng từ nội dung tài liệu."
    )
    explanation_instruction = (
        "Nếu có thể, tự động sinh giải thích ngắn gọn bằng tiếng Việt vào trường explanation cho từng câu hỏi."
        if auto_explanations
        else "Chỉ giữ lại giải thích có sẵn trong tài liệu (nếu có)."
    )
    batch_block = f"\nLƯU Ý PHÂN ĐOẠN: {batch_note}\n" if batch_note else ""
    text_block = f"\n\nNỘI DUNG TÀI LIỆU:\n\"\"\"\n{extracted_text[:45000]}\n\"\"\"" if extracted_text else ""

    return f"""Bạn là AI Agent chuyên số hóa đề thi tiếng Anh/IELTS cho hệ thống LMS.
Hãy đọc toàn bộ tài liệu "{file_name}" và xuất RA DUY NHẤT MỘT JSON HỢP LỆ theo cấu trúc sau (không kèm markdown):
{batch_block}
{{
  "title": "Tên đề thi",
  "description": "Mô tả ngắn",
  "instructions": "Hướng dẫn làm bài",
  "time_limit_minutes": 60,
  "sections": [
    {{
      "name": "Reading Section",
      "skill_area": "reading",
      "order_index": 0,
      "time_limit_minutes": 60,
      "instructions": "Hướng dẫn phần thi",
      "parts": [
        {{
          "name": "Passage 1",
          "order_index": 0,
          "instructions": "",
          "passage": {{
            "title": "Tiêu đề bài đọc (nếu có)",
            "content": "Nội dung bài đọc/nghe/đề bài đầy đủ (nếu có)"
          }},
          "question_groups": [
            {{
              "name": "Questions 1-5",
              "order_index": 0,
              "instructions": "Hướng dẫn nhóm câu hỏi (nếu là Table Completion, giữ nguyên bảng Markdown với chỗ trống {{{{1}}}})",
              "question_type": "multiple_choice",
              "group_metadata": {{
                "template": "Chỉ điền khi là summary_completion hoặc note_completion có ô trống dạng {{{{1}}}}, {{{{2}}}}",
                "headings": [{{"key": "i", "text": "Tiêu đề đoạn"}}],
                "options": [{{"key": "A", "text": "Đặc điểm / Đoạn văn"}}],
                "allow_multiple": false
              }},
              "questions": [
                {{
                  "question_number": 1,
                  "question_type": "multiple_choice",
                  "question_text": "Nội dung câu hỏi",
                  "options": [
                    {{"key": "A", "text": "Lựa chọn A"}},
                    {{"key": "B", "text": "Lựa chọn B"}}
                  ],
                  "correct_answer": "A",
                  "answer_source": "from_document",
                  "confidence": 0.92,
                  "type_uncertain": false,
                  "points": 1,
                  "difficulty_level": "medium",
                  "explanation": "Giải thích ngắn (nếu có)"
                }}
              ]
            }}
          ]
        }}
      ]
    }}
  ]
}}

QUY TẮC BẮT BUỘC:
1. {skill_instruction}
2. {explanation_instruction}
3. skill_area CHỈ được dùng các giá trị: {sorted(VALID_SKILL_AREAS)}.
4. question_type CHỈ được dùng các giá trị: {sorted(VALID_QUESTION_TYPES)}.
5. difficulty_level CHỈ được dùng các giá trị: {sorted(VALID_DIFFICULTY_LEVELS)}.
6. Nếu tài liệu KHÔNG có đáp án (answer key), đặt correct_answer = "" và answer_source = "missing", tuyệt đối không bịa đáp án.
7. Với Writing/Speaking không có lựa chọn trắc nghiệm, đặt options = [].
8. Với Matching Headings điền danh sách vào group_metadata.headings; Matching Information/Features điền vào group_metadata.options; MCQ "Choose TWO" đặt group_metadata.allow_multiple = true.
9. Với Writing: MỖI task là MỘT part riêng (Part 1 = Task 1, Part 2 = Task 2), mỗi part CHỈ có 1 câu writing_task_1 hoặc writing_task_2, đề bài đặt vào question_text. Với Speaking: Part 1, Part 2, Part 3 là 3 part riêng. Với Listening: nếu tài liệu có transcript/tapescript thì đặt vào passage.content của part tương ứng.
10. Với mỗi câu hỏi, tự đánh giá confidence (0.0 đến 1.0) phản ánh độ chắc chắn khi trích xuất loại câu hỏi & đáp án; đặt type_uncertain = true nếu không chắc loại câu hỏi (VD phân vân TFNG vs YNNG).
11. Nếu là ảnh chụp đề thi có chứa biểu đồ/sơ đồ/bản đồ/hình minh họa, thêm trường "visual_regions": [{{"label": "Mô tả ngắn hình", "box_2d": [ymin, xmin, ymax, xmax]}}] với tọa độ chuẩn hóa 0-1000.{text_block}
"""


def _sanitize_group_metadata(raw_meta: Any, g_type: str) -> Optional[dict[str, Any]]:
    if not isinstance(raw_meta, dict):
        return None
    cleaned: dict[str, Any] = {}
    tpl = raw_meta.get("template")
    if isinstance(tpl, str) and tpl.strip():
        cleaned["template"] = tpl.strip()
    if raw_meta.get("allow_multiple") is True:
        cleaned["allow_multiple"] = True
    for list_key in ("headings", "options"):
        raw_items = raw_meta.get(list_key)
        if isinstance(raw_items, list):
            norm_items: list[dict[str, str]] = []
            for idx, item in enumerate(raw_items):
                if isinstance(item, dict):
                    k = str(item.get("key") or chr(65 + idx)).strip()
                    t = str(item.get("text") or "").strip()
                    if t:
                        norm_items.append({"key": k, "text": t})
            if norm_items:
                cleaned[list_key] = norm_items
    if g_type == QuestionType.MATCHING_HEADINGS.value and "options" in cleaned and "headings" not in cleaned:
        cleaned["headings"] = cleaned.pop("options")
    return cleaned if cleaned else None


_WRITING_TASK1_KEYWORDS = (
    "chart",
    "table",
    "graph",
    "map",
    "diagram",
    "process",
    "bar chart",
    "line graph",
    "pie chart",
    "biểu đồ",
    "bảng số liệu",
    "sơ đồ",
)


def _split_writing_parts_if_combined(raw_parts: list[Any]) -> list[Any]:
    """Ensure Writing sections use 1 Part = 1 Task even if AI merged Task 1 & Task 2 together."""
    result: list[Any] = []
    task_counter = 1

    for part in raw_parts:
        if not isinstance(part, dict):
            continue
        raw_groups = part.get("question_groups") if isinstance(part.get("question_groups"), list) else []
        all_qs: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for grp in raw_groups:
            if not isinstance(grp, dict):
                continue
            for q in grp.get("questions") or []:
                if isinstance(q, dict) and str(q.get("question_text") or "").strip():
                    all_qs.append((grp, q))

        passage_obj = part.get("passage") if isinstance(part.get("passage"), dict) else {}
        passage_content = str(passage_obj.get("content") or "").strip()
        has_both_labels = bool(
            re.search(r"\btask\s*1\b", passage_content, re.I)
            and re.search(r"\btask\s*2\b", passage_content, re.I)
        )

        # Case A: multiple writing questions inside one part
        if len(all_qs) > 1:
            for idx, (grp, q) in enumerate(all_qs):
                q_text = str(q.get("question_text") or "").strip()
                raw_t = str(q.get("question_type") or grp.get("question_type") or "").strip().lower()
                lower_q = q_text.lower()
                if raw_t not in (QuestionType.WRITING_TASK_1.value, QuestionType.WRITING_TASK_2.value):
                    if idx == 0 and any(kw in lower_q for kw in _WRITING_TASK1_KEYWORDS):
                        raw_t = QuestionType.WRITING_TASK_1.value
                    elif idx == 0 and "150 words" in lower_q:
                        raw_t = QuestionType.WRITING_TASK_1.value
                    else:
                        raw_t = QuestionType.WRITING_TASK_2.value
                task_label = f"Task {task_counter}"
                q_copy = dict(q)
                q_copy["question_type"] = raw_t
                result.append(
                    {
                        "name": task_label,
                        "instructions": str(part.get("instructions") or "").strip(),
                        "passage": {"title": f"Writing {task_label}", "content": q_text},
                        "question_groups": [
                            {
                                "name": task_label,
                                "instructions": str(grp.get("instructions") or "").strip(),
                                "question_type": raw_t,
                                "questions": [q_copy],
                            }
                        ],
                    }
                )
                task_counter += 1
            continue

        # Case B: single passage containing both "TASK 1:" and "TASK 2:"
        if has_both_labels and len(all_qs) <= 1:
            m2 = re.search(r"\n+\s*(?=\btask\s*2\b[:.\s-])", passage_content, re.I)
            if m2:
                t1_text = passage_content[: m2.start()].strip()
                t2_text = passage_content[m2.start() :].strip()
                for idx, (t_type, t_text) in enumerate(
                    [
                        (QuestionType.WRITING_TASK_1.value, t1_text),
                        (QuestionType.WRITING_TASK_2.value, t2_text),
                    ]
                ):
                    task_label = f"Task {task_counter}"
                    base_q = dict(all_qs[0][1]) if all_qs else {}
                    base_q["question_type"] = t_type
                    base_q["question_text"] = t_text
                    base_q["question_number"] = idx + 1
                    result.append(
                        {
                            "name": task_label,
                            "instructions": str(part.get("instructions") or "").strip(),
                            "passage": {"title": f"Writing {task_label}", "content": t_text},
                            "question_groups": [
                                {
                                    "name": task_label,
                                    "instructions": "",
                                    "question_type": t_type,
                                    "questions": [base_q],
                                }
                            ],
                        }
                    )
                    task_counter += 1
                continue

        result.append(part)
        task_counter += 1

    return result


def _normalize_extracted_test(
    raw: Any,
    fallback_title: str,
    skill_hint: Optional[str],
    pages_total: int = 1,
    has_extracted_images: bool = False,
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise APIException(
            status_code=502,
            code="AI_INVALID_STRUCTURE",
            message="AI trả về cấu trúc đề thi không hợp lệ. Vui lòng thử lại.",
        )

    warnings: list[str] = []
    review_details: list[dict[str, Any]] = []
    raw_sections = raw.get("sections")
    if not isinstance(raw_sections, list) or not raw_sections:
        raise APIException(
            status_code=422,
            code="NO_QUESTIONS_DETECTED",
            message="Không tìm thấy phần thi hoặc câu hỏi hợp lệ trong tài liệu.",
        )

    default_skill = skill_hint if skill_hint in VALID_SKILL_AREAS else SkillArea.READING.value
    normalized_sections: list[dict[str, Any]] = []
    total_questions = 0
    missing_answers = 0
    missing_visuals = 0
    low_confidence_count = 0
    uncertain_type_count = 0
    needs_review_count = 0
    numbering_gaps = 0

    global_q_num = 1
    for s_idx, sec in enumerate(raw_sections):
        if not isinstance(sec, dict):
            continue
        skill = str(sec.get("skill_area") or default_skill).strip().lower()
        if skill not in VALID_SKILL_AREAS:
            skill = default_skill
        sec_name = str(sec.get("name") or f"Section {s_idx + 1}").strip()
        # Reset numbering gap detection per section
        prev_raw_qnum: Optional[int] = None

        raw_parts = sec.get("parts") if isinstance(sec.get("parts"), list) else []
        if skill == SkillArea.WRITING.value:
            raw_parts = _split_writing_parts_if_combined(raw_parts)
        norm_parts: list[dict[str, Any]] = []

        for p_idx, part in enumerate(raw_parts):
            if not isinstance(part, dict):
                continue
            part_name = str(part.get("name") or f"Part {p_idx + 1}").strip()
            passage_raw = part.get("passage")
            passage: Optional[dict[str, Any]] = None
            if isinstance(passage_raw, dict):
                p_content = str(passage_raw.get("content") or "").strip()
                p_title = str(passage_raw.get("title") or "").strip()
                if p_content or p_title:
                    passage = {
                        "title": p_title or f"Passage {p_idx + 1}",
                        "content": p_content,
                    }

            raw_groups = part.get("question_groups") if isinstance(part.get("question_groups"), list) else []
            norm_groups: list[dict[str, Any]] = []
            part_has_task1 = False

            for g_idx, grp in enumerate(raw_groups):
                if not isinstance(grp, dict):
                    continue
                grp_name = str(grp.get("name") or f"Group {g_idx + 1}").strip()
                raw_g_type = str(grp.get("question_type") or "").strip().lower()
                g_type_coerced = False
                if raw_g_type in VALID_QUESTION_TYPES:
                    g_type = raw_g_type
                else:
                    g_type = QuestionType.MULTIPLE_CHOICE.value
                    g_type_coerced = bool(raw_g_type)

                group_metadata = _sanitize_group_metadata(grp.get("group_metadata"), g_type)

                raw_questions = grp.get("questions") if isinstance(grp.get("questions"), list) else []
                norm_questions: list[dict[str, Any]] = []

                for q_idx, q in enumerate(raw_questions):
                    if not isinstance(q, dict):
                        continue
                    raw_q_type = str(q.get("question_type") or g_type).strip().lower()
                    q_type_coerced = g_type_coerced
                    if raw_q_type in VALID_QUESTION_TYPES:
                        q_type = raw_q_type
                    else:
                        q_type = g_type
                        q_type_coerced = True

                    if q_type == QuestionType.WRITING_TASK_1.value:
                        part_has_task1 = True

                    diff = str(q.get("difficulty_level") or DifficultyLevel.MEDIUM.value).strip().lower()
                    if diff not in VALID_DIFFICULTY_LEVELS:
                        diff = DifficultyLevel.MEDIUM.value

                    q_text = str(q.get("question_text") or "").strip()
                    if not q_text:
                        continue
                    q_excerpt = q_text[:140] + ("…" if len(q_text) > 140 else "")

                    raw_opts = q.get("options") if isinstance(q.get("options"), list) else []
                    norm_opts: list[dict[str, str]] = []
                    for opt_idx, opt in enumerate(raw_opts):
                        if isinstance(opt, dict):
                            opt_key = str(opt.get("key") or chr(65 + opt_idx)).strip()
                            opt_text = str(opt.get("text") or "").strip()
                            if opt_text:
                                norm_opts.append({"key": opt_key, "text": opt_text})
                        elif isinstance(opt, str) and opt.strip():
                            norm_opts.append({"key": chr(65 + opt_idx), "text": opt.strip()})

                    correct_answer = q.get("correct_answer")
                    if correct_answer is None:
                        correct_str = ""
                    elif isinstance(correct_answer, (list, dict)):
                        correct_str = str(correct_answer)
                    else:
                        correct_str = str(correct_answer).strip()

                    is_subjective = q_type in _SUBJECTIVE_TYPES
                    review_flags: list[str] = []
                    flag_details: list[str] = []
                    loc_label = f"{sec_name} › {part_name} › {grp_name} › Câu {global_q_num}"

                    # Raw numbering gap detection (scoped to current section)
                    raw_num = q.get("question_number")
                    try:
                        parsed_raw_num = int(raw_num) if raw_num is not None else None
                    except (TypeError, ValueError):
                        parsed_raw_num = None
                    if parsed_raw_num is not None and prev_raw_qnum is not None and parsed_raw_num > prev_raw_qnum + 1:
                        gap_start = prev_raw_qnum + 1
                        gap_end = parsed_raw_num - 1
                        missing_span = f"câu {gap_start}" if gap_start == gap_end else f"câu {gap_start}–{gap_end}"
                        msg = f"Trong tài liệu gốc, sau câu {prev_raw_qnum} là câu {parsed_raw_num} — có thể thiếu {missing_span}"
                        review_flags.append("NUMBERING_GAP")
                        flag_details.append(msg)
                        review_details.append({
                            "code": "NUMBERING_GAP",
                            "severity": "warning",
                            "section_index": s_idx,
                            "part_index": p_idx,
                            "group_index": g_idx,
                            "question_number": global_q_num,
                            "location_label": loc_label,
                            "message": msg,
                            "evidence": f"Trước đó: câu {prev_raw_qnum} · Kế tiếp: câu {parsed_raw_num} — \"{q_excerpt}\"",
                        })
                        numbering_gaps += 1
                    if parsed_raw_num is not None:
                        prev_raw_qnum = parsed_raw_num

                    # Confidence & type uncertainty
                    try:
                        conf = float(q.get("confidence", 0.85 if not q_type_coerced else 0.5))
                        conf = max(0.0, min(1.0, conf))
                    except (TypeError, ValueError):
                        conf = 0.7

                    type_uncertain = bool(q.get("type_uncertain")) or q_type_coerced
                    if type_uncertain:
                        orig_type = raw_q_type or raw_g_type or "không xác định"
                        msg = f"AI trả về dạng '{orig_type}' — đã tạm đặt là '{q_type}'"
                        review_flags.append("TYPE_UNCERTAIN")
                        flag_details.append(msg)
                        review_details.append({
                            "code": "TYPE_UNCERTAIN",
                            "severity": "warning",
                            "section_index": s_idx,
                            "part_index": p_idx,
                            "group_index": g_idx,
                            "question_number": global_q_num,
                            "location_label": loc_label,
                            "message": msg,
                            "evidence": q_excerpt,
                        })
                        conf = min(conf, 0.55)
                        uncertain_type_count += 1

                    # Missing answer / options / visual flags
                    if is_subjective:
                        answer_source = "subjective"
                    elif not correct_str:
                        answer_source = "missing"
                        msg = f"Câu {global_q_num} chưa có đáp án trong tài liệu"
                        review_flags.append("MISSING_ANSWER")
                        flag_details.append(msg)
                        review_details.append({
                            "code": "MISSING_ANSWER",
                            "severity": "error",
                            "section_index": s_idx,
                            "part_index": p_idx,
                            "group_index": g_idx,
                            "question_number": global_q_num,
                            "location_label": loc_label,
                            "message": msg,
                            "evidence": q_excerpt,
                        })
                        missing_answers += 1
                    else:
                        answer_source = str(q.get("answer_source") or "from_document").strip().lower()
                        if answer_source not in ("from_document", "ai_inferred", "missing"):
                            answer_source = "from_document"

                    if q_type in _VISUAL_REQUIRED_TYPES:
                        msg = f"Câu {global_q_num} ({q_type}) cần kiểm tra gắn hình ảnh/biểu đồ minh họa"
                        review_flags.append("MISSING_VISUAL")
                        flag_details.append(msg)
                        review_details.append({
                            "code": "MISSING_VISUAL",
                            "severity": "warning",
                            "section_index": s_idx,
                            "part_index": p_idx,
                            "group_index": g_idx,
                            "question_number": global_q_num,
                            "location_label": loc_label,
                            "message": msg,
                            "evidence": q_excerpt,
                        })
                        missing_visuals += 1

                    if q_type == QuestionType.MULTIPLE_CHOICE.value and len(norm_opts) < 2:
                        msg = f"Câu {global_q_num} (MCQ) chỉ có {len(norm_opts)} lựa chọn (cần ít nhất 2)"
                        review_flags.append("MISSING_OPTIONS")
                        flag_details.append(msg)
                        review_details.append({
                            "code": "MISSING_OPTIONS",
                            "severity": "error",
                            "section_index": s_idx,
                            "part_index": p_idx,
                            "group_index": g_idx,
                            "question_number": global_q_num,
                            "location_label": loc_label,
                            "message": msg,
                            "evidence": q_excerpt,
                        })
                    elif q_type in _MATCHING_BANK_TYPES:
                        bank = (group_metadata or {}).get("headings" if q_type == QuestionType.MATCHING_HEADINGS.value else "options")
                        if not bank:
                            msg = f"Câu {global_q_num} ({q_type}) thiếu danh sách lựa chọn chung của nhóm"
                            review_flags.append("MISSING_OPTIONS")
                            flag_details.append(msg)
                            review_details.append({
                                "code": "MISSING_OPTIONS",
                                "severity": "error",
                                "section_index": s_idx,
                                "part_index": p_idx,
                                "group_index": g_idx,
                                "question_number": global_q_num,
                                "location_label": loc_label,
                                "message": msg,
                                "evidence": q_excerpt,
                            })

                    if conf < 0.70:
                        msg = f"Độ tin cậy trích xuất thấp ({int(round(conf * 100))}%)"
                        review_flags.append("LOW_CONFIDENCE")
                        flag_details.append(msg)
                        review_details.append({
                            "code": "LOW_CONFIDENCE",
                            "severity": "info",
                            "section_index": s_idx,
                            "part_index": p_idx,
                            "group_index": g_idx,
                            "question_number": global_q_num,
                            "location_label": loc_label,
                            "message": msg,
                            "evidence": q_excerpt,
                        })
                        low_confidence_count += 1

                    if review_flags:
                        needs_review_count += 1

                    points_raw = q.get("points", 1)
                    try:
                        points_val = max(0.5, float(points_raw))
                    except (TypeError, ValueError):
                        points_val = 1.0

                    explanation = str(q.get("explanation") or "").strip()
                    ai_review_meta = {
                        "confidence": round(conf, 2),
                        "answer_source": answer_source,
                        "review_flags": review_flags,
                        "flag_details": flag_details,
                        "suggested_answer": None,
                        "evidence_quote": None,
                        "reasoning": None,
                    }

                    norm_questions.append(
                        {
                            "question_number": global_q_num,
                            "question_type": q_type,
                            "question_text": q_text,
                            "options": norm_opts if norm_opts else None,
                            "correct_answer": correct_str,
                            "points": points_val,
                            "difficulty_level": diff,
                            "order_index": q_idx,
                            "metadata_json": {"explanation": explanation} if explanation else None,
                            "ai_review_meta": ai_review_meta,
                        }
                    )
                    global_q_num += 1
                    total_questions += 1

                if norm_questions:
                    grp_dict: dict[str, Any] = {
                        "name": grp_name,
                        "instructions": str(grp.get("instructions") or "").strip(),
                        "question_type": g_type,
                        "order_index": g_idx,
                        "questions": norm_questions,
                    }
                    if group_metadata:
                        grp_dict["group_metadata"] = group_metadata
                    norm_groups.append(grp_dict)

            if norm_groups or passage:
                norm_parts.append(
                    {
                        "name": part_name,
                        "instructions": str(part.get("instructions") or "").strip(),
                        "order_index": p_idx,
                        "passage": passage,
                        "question_groups": norm_groups,
                    }
                )
                # Part-level review details
                part_loc = f"{sec_name} › {part_name}"
                if skill == SkillArea.LISTENING.value:
                    review_details.append({
                        "code": "MISSING_AUDIO",
                        "severity": "warning",
                        "section_index": s_idx,
                        "part_index": p_idx,
                        "group_index": None,
                        "question_number": None,
                        "location_label": part_loc,
                        "message": "File đề không chứa audio — vui lòng bổ sung file nghe cho Part này",
                        "evidence": None,
                    })
                    if not (passage and passage.get("content", "").strip()):
                        review_details.append({
                            "code": "MISSING_TRANSCRIPT",
                            "severity": "info",
                            "section_index": s_idx,
                            "part_index": p_idx,
                            "group_index": None,
                            "question_number": None,
                            "location_label": part_loc,
                            "message": "Chưa có transcript cho Listening — có thể dán transcript hoặc tạo tự động từ audio",
                            "evidence": None,
                        })
                if skill == SkillArea.WRITING.value and part_has_task1 and not has_extracted_images:
                    review_details.append({
                        "code": "MISSING_TASK1_VISUAL",
                        "severity": "warning",
                        "section_index": s_idx,
                        "part_index": p_idx,
                        "group_index": None,
                        "question_number": None,
                        "location_label": part_loc,
                        "message": "Writing Task 1 chưa có hình ảnh biểu đồ/bảng số liệu trích xuất",
                        "evidence": (passage or {}).get("content", "")[:140] or None,
                    })

        if norm_parts:
            time_raw = sec.get("time_limit_minutes")
            try:
                sec_time = int(time_raw) if time_raw is not None else None
            except (TypeError, ValueError):
                sec_time = None

            normalized_sections.append(
                {
                    "name": sec_name,
                    "skill_area": skill,
                    "order_index": s_idx,
                    "time_limit_minutes": sec_time,
                    "instructions": str(sec.get("instructions") or "").strip(),
                    "parts": norm_parts,
                }
            )

    if total_questions == 0:
        raise APIException(
            status_code=422,
            code="NO_QUESTIONS_DETECTED",
            message="Không trích xuất được câu hỏi nào từ file. Hãy kiểm tra chất lượng tài liệu.",
        )

    if missing_answers > 0:
        warnings.append(
            f"Có {missing_answers} câu hỏi chưa có đáp án trong tài liệu. Vui lòng rà soát hoặc áp dụng gợi ý AI trước khi xuất bản."
        )
    if missing_visuals > 0:
        warnings.append(
            f"Có {missing_visuals} câu hỏi (Writing Task 1 / Diagram Labeling) cần kiểm tra gắn hình ảnh minh họa."
        )
    if uncertain_type_count > 0:
        warnings.append(
            f"Có {uncertain_type_count} câu hỏi AI chưa chắc chắn về dạng bài — vui lòng kiểm tra lại trước khi lưu."
        )
    if numbering_gaps > 0:
        warnings.append(
            f"Phát hiện {numbering_gaps} vị trí nhảy số thứ tự câu hỏi trong tài liệu gốc."
        )

    time_limit_raw = raw.get("time_limit_minutes", 60)
    try:
        time_limit = max(5, int(time_limit_raw))
    except (TypeError, ValueError):
        time_limit = 60

    return {
        "title": str(raw.get("title") or fallback_title).strip()[:255],
        "description": str(raw.get("description") or "").strip(),
        "instructions": str(raw.get("instructions") or "").strip(),
        "time_limit_minutes": time_limit,
        "sections": normalized_sections,
        "summary": {
            "sections_count": len(normalized_sections),
            "questions_count": total_questions,
            "missing_answers_count": missing_answers,
            "missing_visuals_count": missing_visuals,
            "low_confidence_count": low_confidence_count,
            "uncertain_type_count": uncertain_type_count,
            "needs_review_count": needs_review_count,
            "review_details_count": len(review_details),
            "ai_suggested_count": 0,
            "pages_total": pages_total,
        },
        "warnings": warnings,
        "review_details": review_details,
    }


async def _run_ingestion_pipeline_bytes(
    *,
    raw_bytes: bytes,
    file_name: str,
    skill_hint: Optional[str],
    auto_explanations: bool,
    auto_suggest_answers: bool = False,
    progress_cb: Optional[Callable[[dict[str, Any]], Any]] = None,
) -> dict[str, Any]:
    ext = os.path.splitext(file_name)[1].lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise APIException(
            status_code=400,
            code="UNSUPPORTED_FILE_TYPE",
            message=f"Định dạng '{ext}' chưa được hỗ trợ. Chỉ chấp nhận: PDF, DOCX, TXT, MD, PNG, JPG, WEBP.",
        )
    if not raw_bytes:
        raise APIException(status_code=400, code="EMPTY_FILE", message="File tải lên rỗng.")
    if len(raw_bytes) > MAX_FILE_SIZE_BYTES:
        raise APIException(status_code=400, code="FILE_TOO_LARGE", message="Kích thước file vượt quá giới hạn 15MB.")

    normalized_skill = skill_hint.strip().lower() if skill_hint else None
    if normalized_skill and normalized_skill not in VALID_SKILL_AREAS:
        normalized_skill = None

    async def _emit(update: dict[str, Any]) -> None:
        if progress_cb is not None:
            res = progress_cb(update)
            if asyncio.iscoroutine(res):
                await res

    # STAGE 1: Read file & extract embedded images
    await _emit({
        "status": "running",
        "stage": "extracting_media",
        "stage_label": "Đọc file & tách hình ảnh",
        "progress_percent": 18,
    })

    extracted_text: Optional[str] = None
    inline_parts: Optional[list[dict[str, Any]]] = None
    raw_images: list[dict[str, Any]] = []
    pages_total = 1
    pdf_page_texts: list[str] = []

    if ext == ".docx":
        extracted_text = await asyncio.to_thread(_extract_docx_text, raw_bytes)
        if not extracted_text.strip():
            raise APIException(status_code=422, code="EMPTY_DOCX_CONTENT", message="Không tìm thấy văn bản trong file DOCX.")
        raw_images = await asyncio.to_thread(_extract_docx_images, raw_bytes)
    elif ext in (".txt", ".md"):
        extracted_text = raw_bytes.decode("utf-8", errors="replace")
        if not extracted_text.strip():
            raise APIException(status_code=422, code="EMPTY_TEXT_CONTENT", message="File văn bản không có nội dung.")
    else:
        mime_type = ALLOWED_EXTENSIONS[ext]
        b64_data = base64.b64encode(raw_bytes).decode("ascii")
        inline_parts = [{"inlineData": {"mimeType": mime_type, "data": b64_data}}]
        if ext == ".pdf":
            pages_total, pdf_page_texts = await asyncio.to_thread(_inspect_pdf_pages, raw_bytes)
            raw_images = await asyncio.to_thread(_extract_pdf_images, raw_bytes)

    persisted_images = await _persist_extracted_images(raw_images)

    # STAGE 2: Parse structure (with page batching for text-rich PDFs > 6 pages)
    await _emit({
        "stage": "parsing_structure",
        "stage_label": "Phân tích cấu trúc 16 dạng câu hỏi",
        "progress_percent": 40,
        "pages_total": pages_total,
        "pages_processed": 0,
        "images_extracted": len(persisted_images),
    })

    use_pdf_batching = (
        ext == ".pdf"
        and pages_total > 6
        and sum(len(t.strip()) for t in pdf_page_texts) >= 400
    )

    ai_json: dict[str, Any]
    if use_pdf_batching:
        merged_sections: list[dict[str, Any]] = []
        meta_title = ""
        meta_desc = ""
        meta_instr = ""
        meta_time = 60
        total_detected = 0

        for start in range(0, pages_total, _PDF_BATCH_SIZE):
            end = min(pages_total, start + _PDF_BATCH_SIZE)
            chunk_text = "\n\n".join(
                f"--- TRANG {p_idx + 1} ---\n{pdf_page_texts[p_idx]}"
                for p_idx in range(start, end)
            )
            prompt = _build_extraction_prompt(
                file_name=file_name,
                skill_hint=normalized_skill,
                auto_explanations=auto_explanations,
                extracted_text=chunk_text,
                batch_note=f"Đây là trang {start + 1}–{end} trên tổng {pages_total} trang của đề thi. Chỉ trích xuất các phần/câu hỏi xuất hiện trong đoạn này.",
            )
            chunk_json = await call_gemini_multimodal_json(
                prompt=prompt,
                temperature=0.15,
                timeout=90.0,
                max_output_tokens=8192,
            )
            if isinstance(chunk_json, dict):
                if start == 0:
                    meta_title = str(chunk_json.get("title") or "")
                    meta_desc = str(chunk_json.get("description") or "")
                    meta_instr = str(chunk_json.get("instructions") or "")
                    meta_time = chunk_json.get("time_limit_minutes", 60)
                chunk_secs = chunk_json.get("sections") or []
                if isinstance(chunk_secs, list):
                    merged_sections.extend(chunk_secs)
                    for sc in chunk_secs:
                        if isinstance(sc, dict):
                            for pt in sc.get("parts") or []:
                                if isinstance(pt, dict):
                                    for gr in pt.get("question_groups") or []:
                                        if isinstance(gr, dict):
                                            total_detected += len(gr.get("questions") or [])

            pct = 40 + int((end / pages_total) * 35)
            await _emit({
                "progress_percent": pct,
                "pages_processed": end,
                "questions_detected": total_detected,
                "stage_label": f"Phân tích cấu trúc 16 dạng (trang {end}/{pages_total})",
            })

        ai_json = {
            "title": meta_title,
            "description": meta_desc,
            "instructions": meta_instr,
            "time_limit_minutes": meta_time,
            "sections": merged_sections,
        }
    else:
        prompt = _build_extraction_prompt(
            file_name=file_name,
            skill_hint=normalized_skill,
            auto_explanations=auto_explanations,
            extracted_text=extracted_text,
        )
        ai_json = await call_gemini_multimodal_json(
            prompt=prompt,
            inline_parts=inline_parts,
            temperature=0.15,
            timeout=90.0,
            max_output_tokens=8192,
        )
        if ext in (".png", ".jpg", ".jpeg", ".webp"):
            regions = ai_json.get("visual_regions") if isinstance(ai_json, dict) else None
            cropped_raw = await asyncio.to_thread(
                _extract_image_regions,
                raw_bytes,
                file_name,
                ALLOWED_EXTENSIONS[ext],
                regions,
            )
            persisted_images = await _persist_extracted_images(cropped_raw)

    fallback_title = os.path.splitext(file_name)[0].replace("_", " ").replace("-", " ").strip()
    normalized = _normalize_extracted_test(
        ai_json,
        fallback_title=fallback_title or "Đề thi nhập từ file",
        skill_hint=normalized_skill,
        pages_total=pages_total,
        has_extracted_images=bool(persisted_images),
    )
    normalized["extracted_images"] = persisted_images
    normalized["summary"]["images_count"] = len(persisted_images)

    # STAGE 3: Auto-suggest answers for missing objective questions (bounded to max 3 groups)
    ai_suggested_count = 0
    if auto_suggest_answers and normalized["summary"]["missing_answers_count"] > 0:
        await _emit({
            "stage": "inferring_answers",
            "stage_label": "Gợi ý đáp án & rà soát độ tin cậy",
            "progress_percent": 82,
            "pages_processed": pages_total,
            "questions_detected": normalized["summary"]["questions_count"],
            "images_extracted": len(persisted_images),
        })

        groups_processed = 0
        for sec in normalized["sections"]:
            for part in sec.get("parts") or []:
                passage_title = (part.get("passage") or {}).get("title")
                passage_content = (part.get("passage") or {}).get("content")
                for grp in part.get("question_groups") or []:
                    if groups_processed >= 3:
                        break
                    missing_qs = [
                        q for q in (grp.get("questions") or [])
                        if q.get("question_type") not in _SUBJECTIVE_TYPES and not q.get("correct_answer")
                    ]
                    if not missing_qs:
                        continue
                    try:
                        suggestions = await suggest_answers_for_questions(
                            questions=[
                                {
                                    "question_id": str(q["question_number"]),
                                    "question_type": q["question_type"],
                                    "question_text": q["question_text"],
                                    "options": q.get("options") or [],
                                }
                                for q in missing_qs
                            ],
                            passage_title=passage_title,
                            passage_content=passage_content,
                            group_instructions=grp.get("instructions"),
                            group_options=(grp.get("group_metadata") or {}).get("headings")
                            or (grp.get("group_metadata") or {}).get("options"),
                        )
                        sg_map = {str(s["question_id"]): s for s in suggestions if s.get("correct_answer")}
                        for q in missing_qs:
                            sg = sg_map.get(str(q["question_number"]))
                            if sg:
                                meta = q.setdefault("ai_review_meta", {})
                                meta["suggested_answer"] = sg["correct_answer"]
                                meta["confidence"] = sg["confidence"]
                                meta["evidence_quote"] = sg.get("evidence_quote") or None
                                meta["reasoning"] = sg.get("reasoning") or None
                                meta["answer_source"] = "ai_inferred"
                                ai_suggested_count += 1
                                ev_quote = sg.get("evidence_quote") or sg.get("reasoning") or ""
                                for rd in normalized.get("review_details") or []:
                                    if (
                                        rd.get("code") == "MISSING_ANSWER"
                                        and rd.get("question_number") == q["question_number"]
                                    ):
                                        rd["evidence"] = (
                                            f"AI gợi ý: {sg['correct_answer']} "
                                            f"(độ tin cậy {sg['confidence']:.2f})"
                                            + (f" — trích: {ev_quote}" if ev_quote else "")
                                        )
                    except Exception as exc:
                        logger.warning("Auto-suggest answers skipped for group %s: %s", grp.get("name"), exc)
                    groups_processed += 1

    normalized["summary"]["ai_suggested_count"] = ai_suggested_count
    return normalized


async def run_import_job(
    *,
    job_id: str,
    raw_bytes: bytes,
    file_name: str,
    skill_hint: Optional[str],
    auto_explanations: bool,
    auto_suggest_answers: bool,
) -> None:
    """Execute ingestion job asynchronously and keep job snapshot updated in Redis / memory."""
    snapshot = await get_import_job(job_id) or {"job_id": job_id, "file_name": file_name}

    async def _update(patch: dict[str, Any]) -> None:
        snapshot.update(patch)
        await _save_import_job(snapshot)

    try:
        result = await _run_ingestion_pipeline_bytes(
            raw_bytes=raw_bytes,
            file_name=file_name,
            skill_hint=skill_hint,
            auto_explanations=auto_explanations,
            auto_suggest_answers=auto_suggest_answers,
            progress_cb=_update,
        )
        await _update({
            "status": "completed",
            "stage": "completed",
            "stage_label": "Hoàn tất phân tích đề thi",
            "progress_percent": 100,
            "questions_detected": result["summary"]["questions_count"],
            "images_extracted": result["summary"]["images_count"],
            "error": None,
            "result": result,
        })
    except APIException as exc:
        await _update({
            "status": "failed",
            "stage": "failed",
            "stage_label": "Phân tích thất bại",
            "error": exc.message,
        })
    except Exception as exc:
        logger.exception("Async exam ingestion job %s failed", job_id)
        await _update({
            "status": "failed",
            "stage": "failed",
            "stage_label": "Phân tích thất bại",
            "error": f"Lỗi khi phân tích file: {str(exc)}",
        })


async def extract_test_from_file(
    file: UploadFile,
    skill_hint: Optional[str] = None,
    auto_explanations: bool = True,
) -> dict[str, Any]:
    """Pipeline đồng bộ giữ tương thích ngược cho POST /tests/ai/import-from-file."""
    file_name = (file.filename or "exam-import").strip()
    raw_bytes = await file.read()
    return await _run_ingestion_pipeline_bytes(
        raw_bytes=raw_bytes,
        file_name=file_name,
        skill_hint=skill_hint,
        auto_explanations=auto_explanations,
        auto_suggest_answers=False,
    )


async def suggest_answers_for_questions(
    questions: list[dict[str, Any]],
    passage_title: Optional[str] = None,
    passage_content: Optional[str] = None,
    group_instructions: Optional[str] = None,
    group_options: Optional[list[dict[str, Any]]] = None,
) -> list[dict[str, Any]]:
    """Suy luận đáp án đúng bằng AI kèm độ tin cậy và dẫn chứng cho 1 hoặc nhiều câu hỏi."""
    if not questions:
        return []

    q_payload = [
        {
            "question_id": str(q.get("question_id") or idx),
            "question_number": idx + 1,
            "question_type": q.get("question_type"),
            "question_text": q.get("question_text"),
            "options": q.get("options") or [],
        }
        for idx, q in enumerate(questions)
    ]

    opts_block = (
        f"\nDANH SÁCH LỰA CHỌN CHUNG CỦA NHÓM:\n{json.dumps(group_options, ensure_ascii=False)}"
        if group_options
        else ""
    )
    passage_block = (
        f"\nBÀI ĐỌC / TRANSCRIPT ({passage_title or 'Không tiêu đề'}):\n\"\"\"\n{(passage_content or '')[:30000]}\n\"\"\""
        if passage_content and passage_content.strip()
        else "\n(Không có bài đọc/transcript — suy luận dựa trên ngữ cảnh và kiến thức tiếng Anh chuẩn.)"
    )

    prompt = f"""Bạn là giám khảo IELTS giàu kinh nghiệm. Hãy suy luận đáp án đúng nhất cho từng câu hỏi dưới đây.
CHỈ TRẢ VỀ DUY NHẤT MỘT JSON HỢP LỆ theo format:
{{
  "suggestions": [
    {{
      "question_id": "id câu hỏi gốc",
      "correct_answer": "đáp án đúng chuẩn (VD: TRUE / FALSE / NOT GIVEN, hoặc A, hoặc i, hoặc từ điền ngắn)",
      "confidence": 0.92,
      "evidence_quote": "trích nguyên văn câu liên quan từ bài đọc nếu có, nếu không để chuỗi rỗng",
      "reasoning": "lý do ngắn gọn bằng tiếng Việt (1-2 câu)"
    }}
  ]
}}

HƯỚNG DẪN NHÓM: {group_instructions or "Không có"}
{opts_block}
{passage_block}

DANH SÁCH CÂU HỎI:
{json.dumps(q_payload, ensure_ascii=False)}

QUY TẮC:
1. Trả đủ question_id khớp chính xác đầu vào.
2. confidence là số thực từ 0.0 đến 1.0 (chỉ >= 0.85 khi dẫn chứng hoàn toàn rõ ràng).
3. Với TFNG dùng đúng 'TRUE' / 'FALSE' / 'NOT GIVEN'. Với YNNG dùng 'YES' / 'NO' / 'NOT GIVEN'.
4. Với Multiple Choice / Matching trả key (VD: 'A', 'B', 'i', 'ii'). Nếu chọn nhiều phân tách bằng dấu phẩy (VD: 'A, C').
"""

    raw = await call_gemini_multimodal_json(
        prompt=prompt,
        temperature=0.1,
        timeout=60.0,
        max_output_tokens=4096,
    )

    raw_suggestions = raw.get("suggestions") if isinstance(raw, dict) else []
    if not isinstance(raw_suggestions, list):
        return []

    results: list[dict[str, Any]] = []
    for item in raw_suggestions:
        if not isinstance(item, dict):
            continue
        qid = str(item.get("question_id") or "").strip()
        if not qid:
            continue
        try:
            conf = float(item.get("confidence", 0.5))
            conf = max(0.0, min(1.0, conf))
        except (TypeError, ValueError):
            conf = 0.5
        results.append(
            {
                "question_id": qid,
                "correct_answer": str(item.get("correct_answer") or "").strip(),
                "confidence": round(conf, 2),
                "evidence_quote": str(item.get("evidence_quote") or "").strip(),
                "reasoning": str(item.get("reasoning") or "").strip(),
            }
        )
    return results
