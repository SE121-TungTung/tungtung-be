from sqlalchemy import (
    Column, String, Boolean, ForeignKey, Text, JSON, TIMESTAMP, UUID
)
from sqlalchemy.dialects.postgresql import INET
from sqlalchemy.sql import func

import enum
from sqlalchemy.types import Enum
from app.models.base import Base
from pydantic import BaseModel as pyBase
from datetime import datetime
import uuid

from typing import Optional, Dict, Any

class AuditAction(enum.Enum):
    INSERT = "INSERT"
    CREATE = "CREATE"
    UPDATE = "UPDATE"
    DELETE = "DELETE"
    PUBLISH = "PUBLISH"
    UNPUBLISH = "UNPUBLISH"
    SUBMIT = "SUBMIT"
    GRADE = "GRADE"
    APPROVE = "APPROVE"
    REJECT = "REJECT"
    PAY = "PAY"
    LOGIN = "LOGIN"
    LOGOUT = "LOGOUT"
    LOGIN_FAILED = "LOGIN_FAILED"
    PASSWORD_CHANGE = "PASSWORD_CHANGE"
    PERMISSION_CHANGE = "PERMISSION_CHANGE"

class AuditLog(Base):
    __tablename__ = "audit_logs"

    id = Column(UUID(as_uuid=True), primary_key=True, default=func.gen_random_uuid())
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"))

    action = Column(
        Enum(
            AuditAction,
            values_callable=lambda obj: [e.value for e in obj],
            native_enum=False,
            name="audit_action",
        ),
        nullable=False,
    )

    table_name = Column(String(100), nullable=False)
    record_id = Column(UUID(as_uuid=True), nullable=True)

    old_values = Column(JSON, nullable=True)
    new_values = Column(JSON, nullable=True)

    ip_address = Column(INET, nullable=True)
    user_agent = Column(Text, nullable=True)
    session_id = Column(UUID(as_uuid=True), nullable=True)

    timestamp = Column(TIMESTAMP(timezone=True), server_default=func.now())

    success = Column(Boolean, default=True)
    error_message = Column(Text, nullable=True)

# Schemas for AuditLog

class AuditLogCreate(pyBase):
    user_id: Optional[uuid.UUID]
    action: str
    table_name: str
    record_id: Optional[uuid.UUID]
    old_values: Optional[Dict[str, Any]]
    new_values: Optional[Dict[str, Any]]
    ip_address: Optional[str]
    user_agent: Optional[str]
    session_id: Optional[uuid.UUID]
    success: bool = True
    error_message: Optional[str]

    model_config = {
        "from_attributes": True
    }

class AuditLogResponse(pyBase):
    id: uuid.UUID
    user_id: Optional[uuid.UUID]
    action: str
    table_name: str
    record_id: Optional[uuid.UUID]

    old_values: Optional[Dict[str, Any]]
    new_values: Optional[Dict[str, Any]]

    ip_address: Optional[str]
    user_agent: Optional[str]
    session_id: Optional[uuid.UUID]

    success: bool
    error_message: Optional[str]
    timestamp: datetime

    model_config = {
        "from_attributes": True
    }
