"""AI services for Listening audio transcription and Writing/Speaking sample answers."""

from __future__ import annotations

import base64
import logging
import mimetypes
import os
from typing import Any, Optional

import httpx

from app.core.exceptions import APIException
from app.services.infra.gemini_client import call_gemini_multimodal_json

logger = logging.getLogger(__name__)

MAX_AUDIO_BYTES = 20 * 1024 * 1024  # 20 MB
MAX_IMAGE_BYTES = 5 * 1024 * 1024   # 5 MB

ALLOWED_AUDIO_MIME = {
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".m4a": "audio/mp4",
    ".webm": "audio/webm",
    ".ogg": "audio/ogg",
}


async def transcribe_listening_audio(
    *,
    audio_bytes: Optional[bytes] = None,
    filename: Optional[str] = None,
    content_type: Optional[str] = None,
    audio_url: Optional[str] = None,
) -> dict[str, Any]:
    """Transcribe a Listening audio file or URL verbatim using Gemini multimodal."""
    resolved_bytes = audio_bytes
    mime_type = content_type

    if not resolved_bytes and audio_url:
        cleaned_url = audio_url.strip()
        if not (cleaned_url.startswith("http://") or cleaned_url.startswith("https://")):
            raise APIException(
                status_code=400,
                code="INVALID_AUDIO_URL",
                message="URL âm thanh phải bắt đầu bằng http:// hoặc https://.",
            )
        try:
            async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
                resp = await client.get(cleaned_url)
                resp.raise_for_status()
                resolved_bytes = resp.content
                if not mime_type:
                    mime_type = (resp.headers.get("content-type") or "").split(";")[0].strip()
                if not filename:
                    filename = cleaned_url.split("?")[0].rsplit("/", 1)[-1]
        except Exception as exc:
            raise APIException(
                status_code=400,
                code="AUDIO_DOWNLOAD_FAILED",
                message=f"Không thể tải file âm thanh từ URL: {exc}",
            )

    if not resolved_bytes:
        raise APIException(
            status_code=400,
            code="EMPTY_AUDIO",
            message="Vui lòng tải lên file audio hoặc cung cấp audio_url hợp lệ.",
        )

    if len(resolved_bytes) > MAX_AUDIO_BYTES:
        raise APIException(
            status_code=400,
            code="AUDIO_TOO_LARGE",
            message="File audio vượt quá giới hạn 20MB.",
        )

    if not mime_type or not mime_type.startswith("audio/"):
        ext = os.path.splitext(filename or "")[1].lower()
        mime_type = ALLOWED_AUDIO_MIME.get(ext) or mimetypes.guess_type(filename or "")[0] or "audio/mpeg"

    b64 = base64.b64encode(resolved_bytes).decode("ascii")
    prompt = (
        "Hãy chép lại NGUYÊN VĂN (verbatim) toàn bộ nội dung hội thoại/bài nói trong file audio này "
        "cho đề thi IELTS Listening. Không tóm tắt, không lược bỏ, đánh nhãn người nói (ví dụ: Speaker 1:, Man:, Woman:). "
        "CHỈ trả về JSON hợp lệ theo cấu trúc:\n"
        '{\n'
        '  "transcript": "Toàn bộ nội dung đã chép nguyên văn, xuống dòng giữa các lượt nói",\n'
        '  "speakers": ["Speaker 1", "Speaker 2"],\n'
        '  "language": "en",\n'
        '  "duration_hint": "ước lượng độ dài nếu nghe rõ, hoặc chuỗi rỗng"\n'
        '}'
    )

    try:
        raw = await call_gemini_multimodal_json(
            prompt=prompt,
            inline_parts=[{"inlineData": {"mimeType": mime_type, "data": b64}}],
            temperature=0.05,
            timeout=120.0,
            max_output_tokens=8192,
        )
    except APIException:
        raise
    except Exception as exc:
        logger.exception("Audio transcription failed")
        raise APIException(
            status_code=502,
            code="TRANSCRIBE_FAILED",
            message=f"Không thể tạo transcript từ audio: {exc}",
        )

    if not isinstance(raw, dict) or not str(raw.get("transcript") or "").strip():
        raise APIException(
            status_code=502,
            code="TRANSCRIBE_FAILED",
            message="AI không trả về được nội dung transcript hợp lệ.",
        )

    speakers = raw.get("speakers")
    clean_speakers = [str(s).strip() for s in speakers if str(s).strip()] if isinstance(speakers, list) else []
    return {
        "transcript": str(raw["transcript"]).strip(),
        "speakers": clean_speakers,
        "duration_hint": str(raw.get("duration_hint") or "").strip() or None,
    }


async def generate_sample_answer(
    *,
    question_type: str,
    question_text: str,
    prompt_text: Optional[str] = None,
    image_url: Optional[str] = None,
    target_band: float = 8.0,
) -> dict[str, Any]:
    """Generate a band-calibrated IELTS Writing or Speaking model answer with outline & vocabulary."""
    q_type = (question_type or "").strip().lower()
    clamped_band = max(5.0, min(9.0, float(target_band or 8.0)))
    inline_parts: Optional[list[dict[str, Any]]] = None

    if q_type == "writing_task_1" and image_url and image_url.strip().startswith(("http://", "https://")):
        try:
            async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
                img_resp = await client.get(image_url.strip())
                if img_resp.status_code == 200 and 0 < len(img_resp.content) <= MAX_IMAGE_BYTES:
                    img_mime = (img_resp.headers.get("content-type") or "image/png").split(";")[0].strip()
                    if img_mime.startswith("image/"):
                        inline_parts = [
                            {
                                "inlineData": {
                                    "mimeType": img_mime,
                                    "data": base64.b64encode(img_resp.content).decode("ascii"),
                                }
                            }
                        ]
        except Exception as exc:
            logger.info("Skipping chart image fetch for sample answer: %s", exc)

    if q_type == "writing_task_1":
        task_req = "Viết bài mẫu IELTS Writing Task 1 (ít nhất 150 từ, có overview rõ ràng, dẫn số liệu chính xác nếu có hình ảnh)."
    elif q_type == "writing_task_2":
        task_req = "Viết bài mẫu IELTS Writing Task 2 (ít nhất 250 từ, bố cục 4 đoạn rõ ràng, lập luận thuyết phục)."
    elif q_type == "speaking_part_2":
        task_req = "Viết bài nói mẫu IELTS Speaking Part 2 tự nhiên (khoảng 180-240 từ, tương đương 2 phút nói)."
    else:
        task_req = "Viết câu trả lời mẫu IELTS Speaking Part 1/3 tự nhiên, mạch lạc (khoảng 60-120 từ)."

    context_block = f"\nBỐI CẢNH / ĐỀ BÀI CHUNG:\n{prompt_text.strip()}\n" if prompt_text and prompt_text.strip() else ""
    prompt = (
        f"Bạn là giám khảo IELTS {clamped_band:.1f}. {task_req}\n"
        f"{context_block}"
        f"CÂU HỎI / ĐỀ BÀI:\n{question_text.strip()}\n\n"
        "CHỈ trả về JSON hợp lệ theo cấu trúc:\n"
        "{\n"
        '  "sample_answer": "Nội dung bài mẫu hoàn chỉnh bằng tiếng Anh (xuống dòng rõ đoạn)",\n'
        f'  "band": {clamped_band:.1f},\n'
        '  "outline": ["Ý chính 1 (tiếng Việt ngắn gọn)", "Ý chính 2", "Ý chính 3"],\n'
        '  "key_vocabulary": ["collocation/idiom 1 — nghĩa ngắn", "collocation/idiom 2 — nghĩa ngắn"]\n'
        "}"
    )

    try:
        raw = await call_gemini_multimodal_json(
            prompt=prompt,
            inline_parts=inline_parts,
            temperature=0.35,
            timeout=90.0,
            max_output_tokens=4096,
        )
    except APIException:
        raise
    except Exception as exc:
        logger.exception("Sample answer generation failed")
        raise APIException(
            status_code=502,
            code="SAMPLE_ANSWER_FAILED",
            message=f"Không thể tạo bài mẫu AI: {exc}",
        )

    sample_text = str(raw.get("sample_answer") or "").strip() if isinstance(raw, dict) else ""
    if not sample_text:
        raise APIException(
            status_code=502,
            code="SAMPLE_ANSWER_FAILED",
            message="AI không trả về được bài mẫu hợp lệ.",
        )

    outline = raw.get("outline") if isinstance(raw.get("outline"), list) else []
    vocab = raw.get("key_vocabulary") if isinstance(raw.get("key_vocabulary"), list) else []
    return {
        "sample_answer": sample_text,
        "band": float(raw.get("band") or clamped_band),
        "outline": [str(x).strip() for x in outline if str(x).strip()][:8],
        "key_vocabulary": [str(x).strip() for x in vocab if str(x).strip()][:12],
        "word_count": len(sample_text.split()),
    }
