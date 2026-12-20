"""AI Exam Ingestion Agent — trích xuất đề thi từ PDF / DOCX / TXT / ảnh sang JSON chuẩn TestBuilder."""

import base64
import io
import os
import xml.etree.ElementTree as ET
import zipfile
from typing import Any, Optional

from fastapi import UploadFile

from app.core.exceptions import APIException
from app.models.test import DifficultyLevel, QuestionType, SkillArea
from app.services.infra.gemini_client import call_gemini_multimodal_json

MAX_FILE_SIZE_BYTES = 15 * 1024 * 1024  # 15 MB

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


def _extract_docx_text(raw_bytes: bytes) -> str:
    """Trích xuất văn bản thuần từ file .docx bằng stdlib zipfile + XML parser."""
    try:
        with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
            xml_bytes = zf.read("word/document.xml")
    except Exception as exc:
        raise APIException(
            status_code=400,
            code="DOCX_PARSE_ERROR",
            message=f"Không thể đọc nội dung file DOCX: {type(exc).__name__}",
        )

    root = ET.fromstring(xml_bytes)
    ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    paragraphs: list[str] = []
    for para in root.findall(".//w:p", ns):
        texts = [node.text for node in para.findall(".//w:t", ns) if node.text]
        line = "".join(texts).strip()
        if line:
            paragraphs.append(line)
    return "\n".join(paragraphs)


def _build_extraction_prompt(
    file_name: str,
    skill_hint: Optional[str],
    auto_explanations: bool,
    extracted_text: Optional[str] = None,
) -> str:
    skill_instruction = (
        f"Ưu tiên phân loại kỹ năng chính là '{skill_hint}'."
        if skill_hint and skill_hint in VALID_SKILL_AREAS
        else "Tự động nhận diện kỹ năng từ nội dung tài liệu."
    )
    explanation_instruction = (
        "Nếu có thể, tự động sinh giải thích ngắn gọn bằng tiếng Việt vào trường metadata_json.explanation cho từng câu hỏi."
        if auto_explanations
        else "Chỉ giữ lại giải thích có sẵn trong tài liệu (nếu có)."
    )

    text_block = f"\n\nNỘI DUNG TÀI LIỆU:\n\"\"\"\n{extracted_text[:45000]}\n\"\"\"" if extracted_text else ""

    return f"""Bạn là AI Agent chuyên số hóa đề thi tiếng Anh/IELTS cho hệ thống LMS.
Hãy đọc toàn bộ tài liệu "{file_name}" và xuất RA DUY NHẤT MỘT JSON HỢP LỆ theo cấu trúc sau (không kèm markdown):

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
              "instructions": "Hướng dẫn nhóm câu hỏi",
              "question_type": "multiple_choice",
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
6. Nếu tài liệu KHÔNG có đáp án (answer key), đặt correct_answer = "" (chuỗi rỗng), tuyệt đối không bịa đáp án vô căn cứ.
7. Với câu hỏi Writing/Speaking không có lựa chọn trắc nghiệm, đặt options = [].
8. Giữ nguyên nội dung câu hỏi và đoạn văn đầy đủ, chính xác.{text_block}
"""


def _normalize_extracted_test(raw: Any, fallback_title: str, skill_hint: Optional[str]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise APIException(
            status_code=502,
            code="AI_INVALID_STRUCTURE",
            message="AI trả về cấu trúc đề thi không hợp lệ. Vui lòng thử lại.",
        )

    warnings: list[str] = []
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

    global_q_num = 1
    for s_idx, sec in enumerate(raw_sections):
        if not isinstance(sec, dict):
            continue
        skill = str(sec.get("skill_area") or default_skill).strip().lower()
        if skill not in VALID_SKILL_AREAS:
            skill = default_skill

        raw_parts = sec.get("parts") if isinstance(sec.get("parts"), list) else []
        norm_parts: list[dict[str, Any]] = []

        for p_idx, part in enumerate(raw_parts):
            if not isinstance(part, dict):
                continue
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

            for g_idx, grp in enumerate(raw_groups):
                if not isinstance(grp, dict):
                    continue
                g_type = str(grp.get("question_type") or QuestionType.MULTIPLE_CHOICE.value).strip().lower()
                if g_type not in VALID_QUESTION_TYPES:
                    g_type = QuestionType.MULTIPLE_CHOICE.value

                raw_questions = grp.get("questions") if isinstance(grp.get("questions"), list) else []
                norm_questions: list[dict[str, Any]] = []

                for q_idx, q in enumerate(raw_questions):
                    if not isinstance(q, dict):
                        continue
                    q_type = str(q.get("question_type") or g_type).strip().lower()
                    if q_type not in VALID_QUESTION_TYPES:
                        q_type = g_type

                    diff = str(q.get("difficulty_level") or DifficultyLevel.MEDIUM.value).strip().lower()
                    if diff not in VALID_DIFFICULTY_LEVELS:
                        diff = DifficultyLevel.MEDIUM.value

                    q_text = str(q.get("question_text") or "").strip()
                    if not q_text:
                        continue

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

                    is_subjective = q_type in (
                        QuestionType.WRITING_TASK_1.value,
                        QuestionType.WRITING_TASK_2.value,
                        QuestionType.SPEAKING_PART_1.value,
                        QuestionType.SPEAKING_PART_2.value,
                        QuestionType.SPEAKING_PART_3.value,
                    )
                    if not correct_str and not is_subjective:
                        missing_answers += 1

                    points_raw = q.get("points", 1)
                    try:
                        points_val = max(0.5, float(points_raw))
                    except (TypeError, ValueError):
                        points_val = 1.0

                    explanation = str(q.get("explanation") or "").strip()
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
                        }
                    )
                    global_q_num += 1
                    total_questions += 1

                if norm_questions:
                    norm_groups.append(
                        {
                            "name": str(grp.get("name") or f"Group {g_idx + 1}").strip(),
                            "instructions": str(grp.get("instructions") or "").strip(),
                            "question_type": g_type,
                            "order_index": g_idx,
                            "questions": norm_questions,
                        }
                    )

            if norm_groups or passage:
                norm_parts.append(
                    {
                        "name": str(part.get("name") or f"Part {p_idx + 1}").strip(),
                        "instructions": str(part.get("instructions") or "").strip(),
                        "order_index": p_idx,
                        "passage": passage,
                        "question_groups": norm_groups,
                    }
                )

        if norm_parts:
            time_raw = sec.get("time_limit_minutes")
            try:
                sec_time = int(time_raw) if time_raw is not None else None
            except (TypeError, ValueError):
                sec_time = None

            normalized_sections.append(
                {
                    "name": str(sec.get("name") or f"Section {s_idx + 1}").strip(),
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
            f"Có {missing_answers} câu hỏi chưa có đáp án trong tài liệu. Vui lòng rà soát và bổ sung trước khi xuất bản."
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
        },
        "warnings": warnings,
    }


async def extract_test_from_file(
    file: UploadFile,
    skill_hint: Optional[str] = None,
    auto_explanations: bool = True,
) -> dict[str, Any]:
    """Pipeline AI Agent trích xuất file đề thi thành cấu trúc bản nháp TestBuilder."""
    file_name = (file.filename or "exam-import").strip()
    ext = os.path.splitext(file_name)[1].lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise APIException(
            status_code=400,
            code="UNSUPPORTED_FILE_TYPE",
            message=f"Định dạng '{ext}' chưa được hỗ trợ. Chỉ chấp nhận: PDF, DOCX, TXT, MD, PNG, JPG, WEBP.",
        )

    raw_bytes = await file.read()
    if not raw_bytes:
        raise APIException(
            status_code=400,
            code="EMPTY_FILE",
            message="File tải lên rỗng.",
        )
    if len(raw_bytes) > MAX_FILE_SIZE_BYTES:
        raise APIException(
            status_code=400,
            code="FILE_TOO_LARGE",
            message="Kích thước file vượt quá giới hạn 15MB.",
        )

    normalized_skill = skill_hint.strip().lower() if skill_hint else None
    if normalized_skill and normalized_skill not in VALID_SKILL_AREAS:
        normalized_skill = None

    extracted_text: Optional[str] = None
    inline_parts: Optional[list[dict[str, Any]]] = None

    if ext == ".docx":
        extracted_text = _extract_docx_text(raw_bytes)
        if not extracted_text.strip():
            raise APIException(
                status_code=422,
                code="EMPTY_DOCX_CONTENT",
                message="Không tìm thấy văn bản trong file DOCX.",
            )
    elif ext in (".txt", ".md"):
        extracted_text = raw_bytes.decode("utf-8", errors="replace")
        if not extracted_text.strip():
            raise APIException(
                status_code=422,
                code="EMPTY_TEXT_CONTENT",
                message="File văn bản không có nội dung.",
            )
    else:
        mime_type = ALLOWED_EXTENSIONS[ext]
        b64_data = base64.b64encode(raw_bytes).decode("ascii")
        inline_parts = [{"inlineData": {"mimeType": mime_type, "data": b64_data}}]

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
    )

    fallback_title = os.path.splitext(file_name)[0].replace("_", " ").replace("-", " ").strip()
    return _normalize_extracted_test(ai_json, fallback_title=fallback_title or "Đề thi nhập từ file", skill_hint=normalized_skill)
