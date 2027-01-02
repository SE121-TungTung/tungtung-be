"""
GA Schedule Schemas
===================
Pydantic models for GA schedule optimizer API.
"""
from pydantic import BaseModel, Field, field_validator, model_validator
from typing import Any, Dict, List, Literal, Optional
from datetime import date, time, datetime
from uuid import UUID


# ============================================================================
# REQUEST SCHEMAS
# ============================================================================

class GAClassPreference(BaseModel):
    """Buổi ưu thích cho 1 lớp khi chạy GA."""
    class_id: UUID
    preferred_time_period: str = Field(
        ..., pattern="^(morning|afternoon|evening)$",
        description="Buổi ưu thích: morning / afternoon / evening"
    )

class GAClassUnavailability(BaseModel):
    """Ràng buộc không học được của lớp học (ngày bận theo ca hoặc khung giờ)."""
    class_id: UUID
    day: str = Field(..., description="Thứ trong tuần (tiếng Anh viết thường: monday, tuesday...)")
    slots: Optional[List[int]] = Field(None, description="Các ca bận (tương thích ngược), ví dụ: [1, 2]")
    start_time: Optional[time] = Field(None, description="Giờ bắt đầu tránh (HH:MM)")
    end_time: Optional[time] = Field(None, description="Giờ kết thúc tránh (HH:MM)")

    @model_validator(mode="after")
    def validate_unavailability_range(self):
        if (self.start_time is None) != (self.end_time is None):
            raise ValueError("Cần nhập đủ cả giờ bắt đầu và giờ kết thúc")
        if self.start_time is not None and self.end_time is not None and self.start_time >= self.end_time:
            raise ValueError("Giờ bắt đầu phải nhỏ hơn giờ kết thúc")
        return self

class GAScheduleRequest(BaseModel):
    """Request body for running the GA schedule optimizer."""
    start_date: date = Field(..., description="Ngày bắt đầu khoảng TKB cần xếp")
    end_date: date = Field(..., description="Ngày kết thúc")
    class_ids: Optional[List[UUID]] = Field(None, description="Danh sách class cần xếp (null = tất cả active)")

    algorithm_type: str = Field(
        "CP_SAT",
        pattern="^(GA|CP_SAT|HYBRID|HYBRID_SEQ|HYBRID_SEL)$",
        description="Thuật toán lập lịch: GA, CP_SAT, hoặc HYBRID"
    )

    # GA Hyperparameters (with sensible defaults)
    population_size: int = Field(100, ge=10, le=500, description="Kích thước quần thể")
    generations: int = Field(500, ge=10, le=2000, description="Số thế hệ tối đa")
    crossover_rate: float = Field(0.70, ge=0.0, le=1.0, description="Tỷ lệ lai ghép")
    mutation_rate: float = Field(0.15, ge=0.0, le=1.0, description="Tỷ lệ đột biến")
    time_limit_seconds: float = Field(30.0, ge=5.0, le=600.0, description="Giới hạn thời gian (giây)")
    scheduling_mode: str = Field("fixed_slot", pattern="^(fixed_slot|flexible)$", description="Chế độ lưới thời gian")
    w_consec: Optional[float] = Field(None, ge=0.0, le=50.0, description="Trọng số P_consec")
    w_compact: Optional[float] = Field(None, ge=0.0, le=50.0, description="Trọng số P_compact")
    w_pref: Optional[float] = Field(None, ge=0.0, le=50.0, description="Trọng số P_pref")
    w_cap: Optional[float] = Field(None, ge=0.0, le=50.0, description="Trọng số P_cap")
    w_stab: float = Field(0.0, ge=0.0, le=50.0, description="Trọng số ổn định lịch cũ P_stab")
    w_load: float = Field(0.0, ge=0.0, le=50.0, description="Trọng số cân bằng tải GV P_load")

    # Reproducibility & ablation controls
    solver_seed: Optional[int] = Field(None, ge=0, description="Seed tái lập kết quả")
    num_search_workers: int = Field(4, ge=1, le=16, description="Số luồng CP-SAT")
    hint_direction: str = Field(
        "cpsat_to_population",
        pattern="^(cpsat_to_population|record_only)$",
        description="Hướng truyền nghiệm HYBRID_SEL",
    )
    enable_repair: bool = Field(True, description="Bật toán tử sửa ràng buộc cứng GA")
    enable_adaptive_mutation: bool = Field(True, description="Bật đột biến thích nghi GA")

    # Soft constraint penalties (optional override)
    penalty_consecutive_limit: float = Field(5.0, ge=0.0, description="Penalty: giáo viên dạy > N tiết liên tiếp")
    penalty_paired_classes: float = Field(10.0, ge=0.0, description="Penalty: cặp lớp không xếp cùng buổi")
    penalty_time_preference: float = Field(1.0, ge=0.0, description="Penalty: xếp sai ca học ưu tiên (sáng/chiều/tối)")
    penalty_room_utilization: float = Field(2.0, ge=0.0, description="Penalty: lớp nhỏ xếp phòng lớn (lãng phí)")
    penalty_preserve_existing: float = Field(3.0, ge=0.0, description="Penalty: thay đổi so với lịch cũ đang diễn ra")

    # Optional advanced constraints
    paired_class_ids: Optional[List[List[UUID]]] = Field(
        None,
        description="Cặp lớp cần cùng buổi, VD: [[class_id_1, class_id_2], ...]"
    )

    # Per-class time preference (overrides auto-infer from preferred_slots)
    class_preferences: Optional[List[GAClassPreference]] = Field(
        None,
        description="Buổi ưa thích cho từng lớp. Nếu không nhập, tự suy từ preferred_slots."
    )

    # Class-level day unavailabilities (e.g. from student unavailabilities extracted by AI)
    class_unavailabilities: Optional[List[GAClassUnavailability]] = Field(
        None,
        description="Ràng buộc không học được bổ sung cho từng lớp học."
    )

    @field_validator('end_date')
    @classmethod
    def validate_date_range(cls, v: date, info) -> date:
        start = info.data.get('start_date')
        if start and v < start:
            raise ValueError('end_date phải >= start_date')
        return v

    @field_validator('paired_class_ids')
    @classmethod
    def validate_paired_classes(cls, v):
        if v:
            for pair in v:
                if len(pair) != 2:
                    raise ValueError('Mỗi cặp paired_class_ids phải có đúng 2 class_id')
        return v


# ============================================================================
# RESPONSE SCHEMAS
# ============================================================================

class GASessionProposal(BaseModel):
    """Chi tiết một session đề xuất từ GA."""
    id: UUID
    class_id: UUID
    class_name: str
    teacher_id: UUID
    teacher_name: str
    room_id: Optional[UUID] = None
    room_name: Optional[str] = None
    session_date: date
    time_slots: List[int]
    start_time: time
    end_time: time
    lesson_topic: Optional[str] = None
    is_conflict: bool = False
    conflict_details: Optional[Dict[str, Any]] = None

    class Config:
        from_attributes = True


class GAConflictInfo(BaseModel):
    """Thông tin xung đột trong kết quả GA."""
    conflict_type: str
    entity_id: Optional[UUID] = None
    entity_name: Optional[str] = None
    session_date: date
    time_slots: List[int]
    reason: str


class ScheduleOverlapInfo(BaseModel):
    """Thông tin trùng lặp khoảng thời gian lập lịch với lịch đã tạo/đã áp dụng."""
    has_overlap: bool = False
    reason: Optional[str] = None
    conflicting_run_id: Optional[UUID] = None
    existing_session_count: int = 0
    conflicting_classes: List[str] = []


class GARunsSummaryResponse(BaseModel):
    """Thống kê tổng quan toàn bộ hàng đợi lần chạy xếp lịch."""
    total: int = 0
    running: int = 0
    ready: int = 0
    applied: int = 0
    failed: int = 0
    superseded: int = 0


class GARunResponse(BaseModel):
    """Response tóm tắt khi tạo/xem GA run."""
    run_id: UUID
    status: str
    review_status: Optional[str] = None
    algorithm_type: Optional[str] = None  # 'GA' | 'CP_SAT' | 'HYBRID'
    best_fitness: Optional[float] = None
    hard_violations: Optional[int] = None
    soft_score: Optional[float] = None
    total_sessions: Optional[int] = None
    conflict_count: Optional[int] = None
    generations_run: Optional[int] = None
    start_date: date
    end_date: date
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    created_at: datetime
    error_message: Optional[str] = None
    runtime: Optional[float] = None
    solver_status: Optional[str] = None
    penalty_breakdown: Optional[Dict[str, float]] = None
    runtime_ga: Optional[float] = None
    runtime_cpsat: Optional[float] = None
    time_to_first_feasible: Optional[float] = None
    optimality_gap: Optional[float] = None
    cpsat_call_count: Optional[int] = None
    room_metrics: Optional[Dict[str, float]] = None
    overlap_conflict: Optional[ScheduleOverlapInfo] = None

    class Config:
        from_attributes = True


class GARunDetailResponse(GARunResponse):
    """Response chi tiết bao gồm danh sách sessions và conflicts."""
    class_ids: Optional[List[UUID]] = None
    sessions: List[GASessionProposal] = []
    conflicts: List[GAConflictInfo] = []
    statistics: Dict[str, Any] = {}
    config: Dict[str, Any] = {}
    convergence_trace: Optional[List[Dict[str, Any]]] = None
    solver_telemetry: Optional[Dict[str, Any]] = None


# ============================================================================
# PRE-FLIGHT & MANUAL PROPOSAL EDIT SCHEMAS
# ============================================================================

class SchedulePreflightRequest(BaseModel):
    """Request kiểm tra tính hợp lệ dữ liệu đầu vào trước khi chạy bộ giải."""
    start_date: date = Field(..., description="Ngày bắt đầu khoảng TKB")
    end_date: date = Field(..., description="Ngày kết thúc")
    class_ids: Optional[List[UUID]] = Field(None, description="Danh sách class cần kiểm tra (null = tất cả lớp khả dụng)")
    scheduling_mode: str = Field("fixed_slot", pattern="^(fixed_slot|flexible)$", description="Chế độ lưới thời gian")
    class_unavailabilities: Optional[List[GAClassUnavailability]] = Field(
        None,
        description="Ràng buộc không học được bổ sung cho từng lớp học.",
    )

    @field_validator('end_date')
    @classmethod
    def validate_preflight_date_range(cls, v: date, info) -> date:
        start = info.data.get('start_date')
        if start and v < start:
            raise ValueError('end_date phải >= start_date')
        return v


class PreflightIssue(BaseModel):
    """Chi tiết lỗi/cảnh báo preflight kèm ngữ cảnh lớp và hành động gợi ý."""
    severity: Literal["error", "warning"]
    code: str
    message: str
    class_id: Optional[UUID] = None
    class_name: Optional[str] = None
    action_type: Optional[
        Literal["edit_class", "view_schedule", "schedule_config", "switch_flexible"]
    ] = None


class SchedulePreflightResponse(BaseModel):
    """Kết quả kiểm tra pre-flight (HC9 + kích thước mô hình CP-SAT)."""
    valid: bool
    hc9_errors: List[str] = []
    weak_quota_class_ids: List[UUID] = []
    class_count: int = 0
    room_count: int = 0
    teacher_count: int = 0
    total_sessions: int = 0
    model_size: Dict[str, Any] = {}
    warnings: List[str] = []
    issues: List[PreflightIssue] = []


class ProposalPatchRequest(BaseModel):
    """Request tinh chỉnh thủ công một buổi học trong đề xuất trước khi Apply."""
    session_date: Optional[date] = None
    time_slots: Optional[List[int]] = None
    start_time: Optional[time] = None
    end_time: Optional[time] = None
    room_id: Optional[UUID] = None
    teacher_id: Optional[UUID] = None


class ProposalPatchResponse(BaseModel):
    """Response sau khi cập nhật đề xuất và re-validate HC1-HC9."""
    proposal: GASessionProposal
    hard_violations: int
    soft_score: Optional[float] = None
    penalty_breakdown: Optional[Dict[str, float]] = None
    room_metrics: Optional[Dict[str, float]] = None
    conflict_count: int = 0


class GAApplyResponse(BaseModel):
    """Response khi apply GA proposal."""
    success: bool
    created_count: int
    skipped_count: int = 0  # Số sessions bị skip do đã tồn tại (tránh đụng độ)
    message: str
    applied_run_id: UUID


# ============================================================================
# TEACHER UNAVAILABILITY SCHEMAS
# ============================================================================

class TeacherUnavailabilityCreate(BaseModel):
    """Request tạo lịch bận giáo viên."""
    teacher_id: UUID
    unavailable_date: Optional[date] = Field(None, description="Ngày bận (bắt buộc nếu is_recurring=false)")
    time_slots: Optional[List[int]] = Field(None, description="Tiết bận (null = cả ngày hoặc theo khung giờ)")
    start_time: Optional[time] = Field(None, description="Giờ bắt đầu bận (HH:MM)")
    end_time: Optional[time] = Field(None, description="Giờ kết thúc bận (HH:MM)")
    reason: str = Field("", max_length=255)
    is_recurring: bool = Field(False, description="True = lặp hàng tuần")
    day_of_week: Optional[int] = Field(None, ge=0, le=6, description="0=Mon, 6=Sun (bắt buộc nếu is_recurring=true)")

    @model_validator(mode="after")
    def validate_unavailability(self):
        if self.is_recurring and self.day_of_week is None:
            raise ValueError("day_of_week bắt buộc khi is_recurring=true")
        if not self.is_recurring and self.unavailable_date is None:
            raise ValueError("unavailable_date bắt buộc khi is_recurring=false")
        if (self.start_time is None) != (self.end_time is None):
            raise ValueError("Cần nhập đủ cả giờ bắt đầu và giờ kết thúc")
        if self.start_time is not None and self.end_time is not None and self.start_time >= self.end_time:
            raise ValueError("Giờ bắt đầu phải nhỏ hơn giờ kết thúc")
        return self


class TeacherUnavailabilityResponse(BaseModel):
    """Response lịch bận giáo viên."""
    id: UUID
    teacher_id: UUID
    unavailable_date: Optional[date] = None
    time_slots: Optional[List[int]] = None
    start_time: Optional[time] = None
    end_time: Optional[time] = None
    reason: Optional[str] = None
    is_recurring: bool
    day_of_week: Optional[int] = None
    created_at: datetime

    class Config:
        from_attributes = True
