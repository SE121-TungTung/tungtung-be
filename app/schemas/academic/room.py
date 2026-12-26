from pydantic import BaseModel, Field, field_validator
from typing import Optional, List, Dict, Any, Text
from datetime import datetime
from app.models.academic import RoomType, RoomStatus
import uuid

class RoomBase(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    capacity: int = Field(..., ge=5, le=50)
    location: Optional[str] = None
    equipment: List[Dict[str, Any]] = Field(default_factory=list)
    room_type: RoomType = RoomType.CLASSROOM
    status: RoomStatus = RoomStatus.AVAILABLE
    changeover_buffer_minutes: int = Field(0, ge=0, le=120)
    unavailable_slots: List[Dict[str, Any]] = Field(default_factory=list)
    notes: Optional[str] = None
    
    @field_validator('name')
    @classmethod
    def validate_name(cls, v):
        if not v.strip():
            raise ValueError('Room name cannot be empty')
        return v.strip()

# class RoomCreate(RoomBase):
#     pass

# class RoomUpdate(BaseModel):
#     name: Optional[str] = None
#     capacity: Optional[int] = Field(None, ge=5, le=50)
#     location: Optional[str] = None
#     equipment: Optional[List[Dict[str, Any]]] = None
#     room_type: Optional[RoomType] = None
#     status: Optional[RoomStatus] = None
#     notes: Optional[str] = None

class RoomResponse(RoomBase):
    id: uuid.UUID
    created_at: datetime
    updated_at: datetime
    
    model_config = {
        "from_attributes": True
    }
    
    @field_validator("equipment", mode="before")
    @classmethod
    def normalize_equipment(cls, v):
        if v is None:
            return []

        if isinstance(v, dict):
            return []

        if not isinstance(v, list):
            return []

        return v

    @field_validator("unavailable_slots", mode="before")
    @classmethod
    def normalize_unavailable_slots(cls, v):
        if v is None or not isinstance(v, list):
            return []
        return v