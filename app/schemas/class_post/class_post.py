from pydantic import BaseModel, Field, ConfigDict
from typing import Optional, List, Any
from datetime import datetime
from uuid import UUID

from app.models.class_post import ClassPostType, MaterialCategory
from app.schemas.class_post.class_post_reaction import ReactionsSummary


# ─── Sub-schemas ─────────────────────────────────────────────────────────────

class AttachmentSchema(BaseModel):
    """Metadata tệp đính kèm Cloudinary."""
    file_name: str
    file_url:  str
    file_size: int
    mime_type: str


class ClassPostAuthorResponse(BaseModel):
    id:         UUID
    full_name:  str
    role:       str
    avatar_url: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)


# ─── Request Schemas ──────────────────────────────────────────────────────────

class ClassPostUpdate(BaseModel):
    """Schema cập nhật bài viết (tất cả field Optional — PATCH semantics)."""
    title:             Optional[str]              = Field(None, min_length=1, max_length=255)
    content:           Optional[str]              = None
    material_category: Optional[MaterialCategory] = None
    is_comment_locked: Optional[bool]             = None
    # Lưu ý: is_edited KHÔNG cho phép client tự set — Service quản lý


class ClassPostPinRequest(BaseModel):
    """Body cho PATCH /pin endpoint."""
    pin:                bool  = Field(..., description="True = ghim bài, False = bỏ ghim")
    force_unpin_oldest: bool  = Field(
        default=False,
        description="Nếu True và đang đạt giới hạn 3 bài ghim, tự động bỏ ghim bài cũ nhất "
                    "(dùng khi FE user đã xác nhận qua PinLimitModal)",
    )


# ─── Response Schemas ────────────────────────────────────────────────────────

class ClassPostResponse(BaseModel):
    """Response schema cho bài viết lớp học — map 1-1 với ClassPost ORM model."""
    id:                UUID
    class_id:          UUID
    author_id:         UUID
    author:            Optional[ClassPostAuthorResponse] = None

    # Core content
    title:             str
    content:           Optional[str]              = None
    post_type:         ClassPostType
    material_category: Optional[MaterialCategory] = None
    attachments:       List[AttachmentSchema]     = []

    # Shared practice resource (post_type = practice_share)
    shared_resource_type: Optional[str]           = None
    shared_resource_id:   Optional[UUID]          = None
    shared_resource_meta: Optional[dict[str, Any]] = None
    due_date:             Optional[datetime]      = None

    # Lifecycle fields
    is_pinned:         bool
    pinned_at:         Optional[datetime]         = None
    is_comment_locked: bool
    is_edited:         bool

    # Phase 2: Comments & Reactions
    comment_count:     int                       = 0
    reactions_summary: Optional[ReactionsSummary] = None

    # Phase 3: View tracking
    view_count:        int                       = 0

    # Audit fields
    created_at:        datetime
    updated_at:        datetime

    model_config = ConfigDict(from_attributes=True)


class StudentCompletionItem(BaseModel):
    student_id:   UUID
    student_name: str
    completed:    bool
    score:        Optional[float]    = None
    completed_at: Optional[datetime] = None


class PostCompletionResponse(BaseModel):
    post_id:              UUID
    shared_resource_type: str
    total_students:       int
    completed_count:      int
    completion_rate:      float
    students:             List[StudentCompletionItem] = []
