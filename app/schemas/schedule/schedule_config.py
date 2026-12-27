"""Pydantic schemas for center-wide schedule operating hours and slot templates."""

from __future__ import annotations

import re
from datetime import datetime
from typing import List, Literal, Optional
from uuid import UUID

from pydantic import BaseModel, Field, field_validator, model_validator

_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def _parse_hhmm(value: str) -> int:
    """Validate strict HH:MM string and convert to minutes since midnight."""
    if not isinstance(value, str) or not _HHMM_RE.match(value):
        raise ValueError("Định dạng giờ không hợp lệ (cần HH:MM, ví dụ 08:00)")
    hours, minutes = value.split(":")
    return int(hours) * 60 + int(minutes)


class BreakWindowItem(BaseModel):
    """Khoảng nghỉ cố định trong ngày (ví dụ nghỉ trưa)."""

    start: str = Field(..., description="Giờ bắt đầu khoảng nghỉ (HH:MM)")
    end: str = Field(..., description="Giờ kết thúc khoảng nghỉ (HH:MM)")
    label: str = Field(default="Nghỉ giải lao", max_length=100)

    @field_validator("start", "end")
    @classmethod
    def validate_time_format(cls, v: str) -> str:
        _parse_hhmm(v)
        return v

    @model_validator(mode="after")
    def validate_range(self) -> "BreakWindowItem":
        if _parse_hhmm(self.start) >= _parse_hhmm(self.end):
            raise ValueError("Giờ bắt đầu khoảng nghỉ phải nhỏ hơn giờ kết thúc")
        return self


class PeriodDefinition(BaseModel):
    """Khung buổi học (Sáng / Chiều / Tối)."""

    key: str = Field(..., min_length=1, max_length=32, pattern=r"^[a-z0-9_]+$")
    label: str = Field(..., min_length=1, max_length=50)
    start: str = Field(..., description="Giờ bắt đầu buổi (HH:MM)")
    end: str = Field(..., description="Giờ kết thúc buổi (HH:MM)")

    @field_validator("start", "end")
    @classmethod
    def validate_time_format(cls, v: str) -> str:
        _parse_hhmm(v)
        return v

    @model_validator(mode="after")
    def validate_range(self) -> "PeriodDefinition":
        if _parse_hhmm(self.start) >= _parse_hhmm(self.end):
            raise ValueError("Giờ bắt đầu buổi học phải nhỏ hơn giờ kết thúc")
        return self


class SlotTemplateItem(BaseModel):
    """Một ca học mẫu trong chế độ xếp theo ca cố định."""

    slot_number: int = Field(..., ge=1, le=24)
    start_time: str = Field(..., description="Giờ bắt đầu ca (HH:MM)")
    end_time: str = Field(..., description="Giờ kết thúc ca (HH:MM)")
    label: str = Field(..., min_length=1, max_length=50)
    period: str = Field(..., min_length=1, max_length=32)

    @field_validator("start_time", "end_time")
    @classmethod
    def validate_time_format(cls, v: str) -> str:
        _parse_hhmm(v)
        return v

    @model_validator(mode="after")
    def validate_slot(self) -> "SlotTemplateItem":
        start_min = _parse_hhmm(self.start_time)
        end_min = _parse_hhmm(self.end_time)
        if start_min >= end_min:
            raise ValueError("Giờ bắt đầu ca học phải nhỏ hơn giờ kết thúc")
        dur = end_min - start_min
        if dur < 15 or dur % 15 != 0:
            raise ValueError("Thời lượng ca học phải là bội số của 15 phút")
        return self


def _default_break_windows() -> List[BreakWindowItem]:
    return [BreakWindowItem(start="11:30", end="13:00", label="Nghỉ trưa")]


def _default_periods() -> List[PeriodDefinition]:
    return [
        PeriodDefinition(key="morning", label="Sáng", start="08:00", end="12:00"),
        PeriodDefinition(key="afternoon", label="Chiều", start="13:00", end="17:30"),
        PeriodDefinition(key="evening", label="Tối", start="17:30", end="21:30"),
    ]


def _default_slot_template() -> List[SlotTemplateItem]:
    return [
        SlotTemplateItem(
            slot_number=1,
            start_time="08:00",
            end_time="09:30",
            label="Ca 1",
            period="morning",
        ),
        SlotTemplateItem(
            slot_number=2,
            start_time="09:45",
            end_time="11:15",
            label="Ca 2",
            period="morning",
        ),
        SlotTemplateItem(
            slot_number=3,
            start_time="13:00",
            end_time="14:30",
            label="Ca 3",
            period="afternoon",
        ),
        SlotTemplateItem(
            slot_number=4,
            start_time="14:45",
            end_time="16:15",
            label="Ca 4",
            period="afternoon",
        ),
        SlotTemplateItem(
            slot_number=5,
            start_time="18:00",
            end_time="19:30",
            label="Ca 5",
            period="evening",
        ),
        SlotTemplateItem(
            slot_number=6,
            start_time="19:45",
            end_time="21:15",
            label="Ca 6",
            period="evening",
        ),
    ]


class ScheduleOperatingConfigBase(BaseModel):
    """Cấu hình khung giờ hoạt động, bước lưới và mẫu ca học của trung tâm."""

    open_time: str = Field(default="08:00", description="Giờ mở cửa trung tâm (HH:MM)")
    close_time: str = Field(default="21:30", description="Giờ đóng cửa trung tâm (HH:MM)")
    grid_step_minutes: Literal[15, 30] = Field(
        default=15,
        description="Bước lưới thời gian cho chế độ xếp linh hoạt (15 hoặc 30 phút)",
    )
    break_windows: List[BreakWindowItem] = Field(default_factory=_default_break_windows)
    periods: List[PeriodDefinition] = Field(default_factory=_default_periods)
    slot_template: List[SlotTemplateItem] = Field(default_factory=_default_slot_template)

    @field_validator("open_time", "close_time")
    @classmethod
    def validate_open_close_format(cls, v: str) -> str:
        _parse_hhmm(v)
        return v

    @model_validator(mode="after")
    def validate_operating_config(self) -> "ScheduleOperatingConfigBase":
        open_min = _parse_hhmm(self.open_time)
        close_min = _parse_hhmm(self.close_time)
        if open_min >= close_min:
            raise ValueError("Giờ mở cửa phải nhỏ hơn giờ đóng cửa")

        # Validate & sort break_windows
        sorted_breaks = sorted(self.break_windows, key=lambda b: _parse_hhmm(b.start))
        for i, bw in enumerate(sorted_breaks):
            bw_start = _parse_hhmm(bw.start)
            bw_end = _parse_hhmm(bw.end)
            if bw_start < open_min or bw_end > close_min:
                raise ValueError(
                    f"Khoảng nghỉ '{bw.label}' ({bw.start}–{bw.end}) phải nằm trong giờ mở cửa ({self.open_time}–{self.close_time})"
                )
            if i > 0:
                prev = sorted_breaks[i - 1]
                if _parse_hhmm(prev.end) > bw_start:
                    raise ValueError(
                        f"Khoảng nghỉ '{prev.label}' và '{bw.label}' không được chồng lấn nhau"
                    )
        self.break_windows = sorted_breaks

        # Validate & sort periods
        if not self.periods:
            raise ValueError("Cần cấu hình ít nhất một buổi học")
        seen_period_keys = set()
        for p in self.periods:
            if p.key in seen_period_keys:
                raise ValueError(f"Mã buổi học '{p.key}' bị trùng lặp")
            seen_period_keys.add(p.key)
        sorted_periods = sorted(self.periods, key=lambda p: _parse_hhmm(p.start))
        for i in range(1, len(sorted_periods)):
            prev_p = sorted_periods[i - 1]
            curr_p = sorted_periods[i]
            if _parse_hhmm(prev_p.end) > _parse_hhmm(curr_p.start):
                raise ValueError(
                    f"Buổi '{prev_p.label}' và '{curr_p.label}' không được chồng lấn nhau"
                )
        self.periods = sorted_periods

        # Validate & sort slot_template
        if not (1 <= len(self.slot_template) <= 20):
            raise ValueError("Danh sách ca học mẫu phải có từ 1 đến 20 ca")
        seen_slot_numbers = set()
        for s in self.slot_template:
            if s.slot_number in seen_slot_numbers:
                raise ValueError(f"Số thứ tự ca học {s.slot_number} bị trùng lặp")
            seen_slot_numbers.add(s.slot_number)
            if s.period not in seen_period_keys:
                raise ValueError(
                    f"Ca học '{s.label}' tham chiếu buổi học '{s.period}' không tồn tại"
                )
            s_start = _parse_hhmm(s.start_time)
            s_end = _parse_hhmm(s.end_time)
            if s_start < open_min or s_end > close_min:
                raise ValueError(
                    f"Ca học '{s.label}' ({s.start_time}–{s.end_time}) phải nằm trong giờ mở cửa ({self.open_time}–{self.close_time})"
                )
            for bw in self.break_windows:
                bw_start = _parse_hhmm(bw.start)
                bw_end = _parse_hhmm(bw.end)
                if s_start < bw_end and bw_start < s_end:
                    raise ValueError(
                        f"Ca học '{s.label}' ({s.start_time}–{s.end_time}) không được chồng lấn khoảng nghỉ '{bw.label}' ({bw.start}–{bw.end})"
                    )

        slots_by_time = sorted(self.slot_template, key=lambda s: _parse_hhmm(s.start_time))
        for i in range(1, len(slots_by_time)):
            prev_s = slots_by_time[i - 1]
            curr_s = slots_by_time[i]
            if _parse_hhmm(prev_s.end_time) > _parse_hhmm(curr_s.start_time):
                raise ValueError(
                    f"Ca học '{prev_s.label}' và '{curr_s.label}' không được chồng lấn nhau"
                )

        self.slot_template = sorted(self.slot_template, key=lambda s: s.slot_number)
        return self


class ScheduleOperatingConfigUpdate(ScheduleOperatingConfigBase):
    """Payload cập nhật cấu hình khung giờ học (phiên bản do máy chủ tự tăng)."""


class ScheduleOperatingConfig(ScheduleOperatingConfigBase):
    """Cấu hình khung giờ học đang áp dụng kèm số phiên bản."""

    version: int = Field(default=1, ge=1)


class ScheduleConfigHistoryItem(BaseModel):
    """Một phiên bản đã lưu trong lịch sử cấu hình khung giờ học."""

    audit_id: UUID
    version: int
    previous_version: Optional[int] = None
    changed_at: datetime
    actor_id: Optional[UUID] = None
    actor_name: Optional[str] = None
    config: ScheduleOperatingConfig
