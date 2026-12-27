from pydantic import BaseModel, Field
from typing import List, Optional, Any, Dict
from uuid import UUID

from app.schemas.schedule.ga_schedule import GAClassPreference, GAClassUnavailability

class AIAnalyzeRequest(BaseModel):
    """Request gửi lên từ client để AI phân tích ràng buộc tự nhiên."""
    natural_language_text: str = Field(..., description="Câu yêu cầu bằng ngôn ngữ tự nhiên của admin")
    current_class_preferences: Optional[List[GAClassPreference]] = Field(
        default=None,
        description="Các ưu tiên buổi học hiện đang áp dụng trong form",
    )
    current_class_unavailabilities: Optional[List[GAClassUnavailability]] = Field(
        default=None,
        description="Các khung giờ cần tránh hiện đang áp dụng trong form",
    )

class AIAnalyzeResponse(BaseModel):
    """Response trả về kết quả AI đã phân tích."""
    # List of UUID pairs: [[class1, class2], [class3, class4]]
    paired_class_ids: Optional[List[List[UUID]]] = Field(
        default=[], 
        description="Các cặp ID lớp học được ghép với nhau (cùng buổi)"
    )
    class_preferences: Optional[List[GAClassPreference]] = Field(
        default=[],
        description="Ca học ưu tiên của lớp (sáng/chiều/tối)"
    )
    class_unavailabilities: Optional[List[GAClassUnavailability]] = Field(
        default=[],
        description="Các ràng buộc không học được của lớp học (ngày bận do học viên hoặc giáo viên)"
    )
    remove_class_preferences: Optional[List[UUID]] = Field(
        default=[],
        description="Danh sách class_id cần gỡ bỏ ưu tiên buổi học hiện có",
    )
    remove_class_unavailabilities: Optional[List[GAClassUnavailability]] = Field(
        default=[],
        description="Danh sách (class_id, day, slots) cần gỡ khỏi khung giờ tránh hiện có (slots rỗng = gỡ cả ngày)",
    )
    penalties_override: Optional[Dict[str, float]] = Field(
        default=None,
        description="Điểm phạt cho các soft constraints, ví dụ: {'w_consec': 10, 'w_compact': 8}"
    )
    scheduling_mode: Optional[str] = Field(
        default=None,
        description="Gợi ý chế độ lưới: fixed_slot hoặc flexible"
    )
    w_stab: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Gợi ý trọng số ổn định lịch cũ P_stab"
    )
    w_load: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Gợi ý trọng số cân bằng tải giáo viên P_load"
    )
    # Lời giải thích của AI cho admin đọc
    ai_explanation: Optional[str] = Field(
        default=None, 
        description="Lời giải thích của AI về việc map các ràng buộc"
    )
    # Cảnh báo nếu AI phát hiện tên học viên/lớp không có trong context
    warnings: Optional[List[str]] = Field(
        default=[], 
        description="Cảnh báo nếu không tìm thấy dữ liệu khớp với text"
    )
    # Raw JSON output for debugging
    raw_response: Optional[Dict[str, Any]] = None
