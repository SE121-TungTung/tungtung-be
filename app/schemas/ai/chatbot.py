from pydantic import BaseModel, Field
from typing import Any, Dict, Optional, List
from datetime import datetime
from uuid import UUID
import json
import re


_BLOCKED_EXAM_ROUTE_MARKERS = (
    "/take/",
    "/adaptive-quiz/",
    "/placement-test/take",
)
_TAG_RE = re.compile(r"<[^>]*>")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_WS_RE = re.compile(r"\s+")


class PageContext(BaseModel):
    route: str = Field(..., max_length=240)
    page_name: str = Field(..., max_length=160)
    entity_type: Optional[str] = Field(None, max_length=64)
    entity_id: Optional[str] = Field(None, max_length=100)
    active_tab: Optional[str] = Field(None, max_length=80)
    summary: Optional[str] = Field(None, max_length=600)
    metrics: Optional[Dict[str, str]] = None
    highlights: Optional[List[str]] = None


def _clean_ctx_str(value: Any, max_len: int) -> str:
    if value is None:
        return ""
    text = str(value)
    text = _CONTROL_RE.sub(" ", text)
    text = _TAG_RE.sub(" ", text)
    text = text.replace("<", " ").replace(">", " ")
    text = _WS_RE.sub(" ", text).strip()
    if len(text) > max_len:
        return text[: max_len - 1].rstrip() + "…"
    return text


def sanitize_page_context(
    ctx: Optional[PageContext],
    max_chars: int = 1500,
) -> Optional[Dict[str, Any]]:
    """Sanitize, block exam routes, and cap total serialized size <= 1500 chars."""
    if ctx is None:
        return None
    route = _clean_ctx_str(ctx.route, 160)
    low_route = route.lower()
    if not route or any(marker in low_route for marker in _BLOCKED_EXAM_ROUTE_MARKERS):
        return None
    page_name = _clean_ctx_str(ctx.page_name, 120)
    if not page_name:
        return None

    cleaned: Dict[str, Any] = {
        "route": route,
        "page_name": page_name,
    }
    for key, raw, limit in (
        ("entity_type", ctx.entity_type, 50),
        ("entity_id", ctx.entity_id, 80),
        ("active_tab", ctx.active_tab, 60),
        ("summary", ctx.summary, 500),
    ):
        val = _clean_ctx_str(raw, limit)
        if val:
            cleaned[key] = val

    if isinstance(ctx.metrics, dict):
        metrics: Dict[str, str] = {}
        for k, v in ctx.metrics.items():
            if len(metrics) >= 8:
                break
            ck = _clean_ctx_str(k, 40)
            cv = _clean_ctx_str(v, 80)
            if ck and cv:
                metrics[ck] = cv
        if metrics:
            cleaned["metrics"] = metrics

    if isinstance(ctx.highlights, list):
        highlights: List[str] = []
        for item in ctx.highlights:
            if len(highlights) >= 6:
                break
            ci = _clean_ctx_str(item, 140)
            if ci:
                highlights.append(ci)
        if highlights:
            cleaned["highlights"] = highlights

    serialized = json.dumps(cleaned, ensure_ascii=False)
    while len(serialized) > max_chars and cleaned.get("highlights"):
        cleaned["highlights"].pop()
        if not cleaned["highlights"]:
            cleaned.pop("highlights", None)
        serialized = json.dumps(cleaned, ensure_ascii=False)

    while len(serialized) > max_chars and cleaned.get("metrics"):
        last_key = list(cleaned["metrics"].keys())[-1]
        cleaned["metrics"].pop(last_key, None)
        if not cleaned["metrics"]:
            cleaned.pop("metrics", None)
        serialized = json.dumps(cleaned, ensure_ascii=False)

    if len(serialized) > max_chars and "summary" in cleaned:
        overflow = len(serialized) - max_chars
        keep = max(0, len(cleaned["summary"]) - overflow - 4)
        if keep > 0:
            cleaned["summary"] = cleaned["summary"][:keep].rstrip() + "…"
        else:
            cleaned.pop("summary", None)

    return cleaned


class ChatbotDocumentAudienceUpdate(BaseModel):
    audience: List[str] = Field(
        ...,
        description="Danh sách đối tượng được phép truy xuất: public, student, teacher, staff, admin",
    )
    audience_reviewed: bool = Field(True, description="Đánh dấu đã rà soát quyền truy cập")


class ChatbotDocumentBulkAudienceUpdate(BaseModel):
    document_ids: List[str] = Field(..., description="Danh sách ID tài liệu cần cập nhật")
    audience: List[str] = Field(..., description="Danh sách đối tượng được phép truy xuất")
    audience_reviewed: bool = Field(True, description="Đánh dấu đã rà soát quyền truy cập")


class ChatbotDocumentResponse(BaseModel):
    id: UUID
    doc_id: Optional[str] = None
    filename: str
    category: str
    audience: List[str] = ["student", "teacher", "staff", "admin"]
    audience_reviewed: bool = False
    status: str = "completed"
    error_message: Optional[str] = None
    file_size: Optional[int] = None
    mime_type: Optional[str] = None
    has_preview: bool = False
    uploaded_by_name: str = ""
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


class ChatbotDocumentPreviewResponse(BaseModel):
    id: Optional[UUID] = None
    filename: str
    category: Optional[str] = None
    status: Optional[str] = None
    mime_type: Optional[str] = None
    file_size: Optional[int] = None
    content_preview: Optional[str] = None
    has_preview: bool = False
    truncated: bool = False
    page_count: Optional[int] = None
    extracted_chars: int = 0
    is_scanned_pdf: bool = False
    warning_message: Optional[str] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
