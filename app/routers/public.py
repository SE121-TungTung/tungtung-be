from fastapi import APIRouter, Depends, HTTPException, Request, Query
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session, joinedload
from typing import List, Optional
from pydantic import BaseModel
import hashlib
import json
import logging

from app.core.cache import cache_get_json, cache_set_json
from app.core.database import get_db
from app.models.academic import Course, Class, CourseStatus, ClassStatus
from app.models.lead import Lead, LeadStatus
from app.models.user import User, UserRole, UserStatus
from app.schemas.system.public import PublicCourseResponse, PublicClassResponse, PublicLeadCreate
from app.schemas.base_schema import ApiResponse
from app.schemas.system.notification import NotificationCreate
from app.models.notification import NotificationType, NotificationPriority
from app.services.system.notification_service import notification_service
from app.core.exceptions import APIException
from app.core.rate_limit import (
    agent_user_rpm_limiter,
    chatbot_user_limiter,
    guest_ai_grader_ip_limiter,
    public_agent_ip_rpm_limiter,
    public_chatbot_ip_limiter,
    public_lead_ip_limiter,
)
from app.schemas.ai.chatbot import PageContext, sanitize_page_context
from app.services.ai.agent_tools_service import agent_tools_service
from app.services.ai.chatbot_service import chatbot_service
from app.services.test.test_attempt_service import attempt_service
from app.dependencies import get_current_user_optional

logger = logging.getLogger(__name__)


class PublicChatRequest(BaseModel):
    message: str
    history: list = []
    retrieval_mode: str = "hybrid_rerank"
    page_context: Optional[PageContext] = None


router = APIRouter(prefix="/public", tags=["Public"])


@router.get("/courses", response_model=ApiResponse[List[PublicCourseResponse]])
def get_public_courses(db: Session = Depends(get_db)):
    cached = cache_get_json("cache:public:courses")
    if cached is not None:
        return ApiResponse(data=[PublicCourseResponse.model_validate(item) for item in cached])

    courses = (
        db.query(Course)
        .filter(
            Course.status == CourseStatus.ACTIVE,
            Course.deleted_at.is_(None),
        )
        .all()
    )

    data = []
    for c in courses:
        data.append(PublicCourseResponse(
            id=c.id,
            name=c.name,
            description=c.description,
            level=c.level.value if hasattr(c.level, 'value') else c.level,
            course_type=c.course_type.value if hasattr(c.course_type, 'value') else c.course_type,
            duration_hours=c.duration_hours,
            fee_amount=float(c.fee_amount),
            currency=c.currency
        ))

    cache_set_json("cache:public:courses", [item.model_dump(mode="json") for item in data], ttl_seconds=60)
    return ApiResponse(data=data)


@router.get("/classes/open", response_model=ApiResponse[List[PublicClassResponse]])
def get_public_open_classes(db: Session = Depends(get_db)):
    cached = cache_get_json("cache:public:open_classes")
    if cached is not None:
        return ApiResponse(data=[PublicClassResponse.model_validate(item) for item in cached])

    classes = (
        db.query(Class)
        .options(joinedload(Class.course))
        .join(Course, Class.course_id == Course.id)
        .filter(Class.status == ClassStatus.OPEN)
        .filter(Class.deleted_at.is_(None))
        .filter(Course.status == CourseStatus.ACTIVE)
        .filter(Course.deleted_at.is_(None))
        .all()
    )

    data = []
    for cls in classes:
        available = max(0, cls.max_students - cls.current_students)
        data.append(PublicClassResponse(
            id=cls.id,
            name=cls.name,
            course_id=cls.course_id,
            course_name=cls.course.name,
            course_level=cls.course.level.value if hasattr(cls.course.level, 'value') else cls.course.level,
            start_date=cls.start_date,
            end_date=cls.end_date,
            sessions_per_week=cls.sessions_per_week,
            is_online=cls.is_online,
            fee_amount=float(cls.fee_amount),
            max_students=cls.max_students,
            current_students=cls.current_students,
            available_spots=available
        ))

    cache_set_json("cache:public:open_classes", [item.model_dump(mode="json") for item in data], ttl_seconds=30)
    return ApiResponse(data=data)


@router.post("/leads", response_model=ApiResponse[dict], dependencies=[Depends(public_lead_ip_limiter)])
def create_public_lead(payload: PublicLeadCreate, db: Session = Depends(get_db)):
    new_lead = Lead(
        full_name=payload.full_name,
        email=payload.email,
        phone=payload.phone,
        target_band=payload.target_band,
        notes=payload.intent,
        source="homepage_form",
        status=LeadStatus.NEW
    )
    db.add(new_lead)
    db.commit()
    db.refresh(new_lead)

    admins = db.query(User).filter(
        User.role.in_([UserRole.OFFICE_ADMIN, UserRole.CENTER_ADMIN]),
        User.status == UserStatus.ACTIVE
    ).all()

    for admin in admins:
        noti = NotificationCreate(
            user_id=admin.id,
            title="Có khách hàng mới đăng ký tư vấn",
            content=f"Khách hàng {new_lead.full_name} ({new_lead.phone}) vừa để lại thông tin tư vấn.",
            priority=NotificationPriority.NORMAL,
            notification_type=NotificationType.SYSTEM_ALERT,
            channels=["in_app"],
            action_url="/admin/leads"
        )
        notification_service.send_notification_sync(db, noti)

    return ApiResponse(message="Đăng ký nhận tư vấn thành công", data={"id": new_lead.id})


def _extract_client_ip(request: Request) -> str:
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


async def _consume_public_quota(limiter, identifier, role) -> None:
    try:
        await limiter.check_and_consume(identifier=identifier, role=role)
    except APIException as exc:
        if exc.status_code == 429:
            raise APIException(
                status_code=429,
                code="QUOTA_EXCEEDED",
                message=exc.message,
                details=exc.details,
            )
        raise


async def _check_and_increment_public_quota(request: Request, current_user: User | None):
    ip_address = _extract_client_ip(request)

    if current_user is not None:
        limiter = chatbot_user_limiter
        identifier = current_user.id
        role_label = current_user.role.value if hasattr(current_user.role, "value") else str(current_user.role)
        await _consume_public_quota(limiter, identifier, current_user.role)
        return limiter, identifier, role_label

    limiter = public_chatbot_ip_limiter
    identifier = ip_address
    role_label = "guest"
    await _consume_public_quota(limiter, identifier, None)
    return limiter, identifier, role_label


@router.get("/quota", response_model=ApiResponse[dict])
async def get_public_quota(
    request: Request,
    guest_session_id: Optional[str] = Query(None, description="Guest session ID from localStorage"),
    db: Session = Depends(get_db),
):
    """Inspect current unauthenticated IP quotas and optional guest session attempt summary without consuming quota."""
    ip_address = _extract_client_ip(request)
    chatbot_usage = await public_chatbot_ip_limiter.get_usage(ip_address)
    ai_grader_usage = await guest_ai_grader_ip_limiter.get_usage(ip_address)
    guest_session = (
        attempt_service.get_guest_quota_session_summary(db, guest_session_id)
        if guest_session_id
        else None
    )
    return ApiResponse(
        data={
            "chatbot": chatbot_usage,
            "ai_grader": ai_grader_usage,
            "guest_session": guest_session,
        }
    )


async def _safe_build_catalog_snapshot(db: Session) -> Optional[dict]:
    try:
        return await agent_tools_service.build_public_catalog_snapshot(db)
    except Exception as exc:
        logger.warning(f"Failed building public catalog snapshot: {exc}")
        return None


async def _check_public_agent_redis_rpm(request: Request, current_user: User | None) -> tuple[bool, object, object]:
    """Kiểm tra RPM trên Redis cho Agent; nếu vượt ngưỡng thì hạ cấp mượt sang RAG."""
    if current_user is not None:
        ok, _ = await agent_user_rpm_limiter.try_consume(
            identifier=current_user.id,
            role=current_user.role,
        )
        return ok, (agent_user_rpm_limiter if ok else None), (current_user.id if ok else None)

    ip_address = _extract_client_ip(request)
    ok, _ = await public_agent_ip_rpm_limiter.try_consume(identifier=ip_address, role=None)
    return ok, (public_agent_ip_rpm_limiter if ok else None), (ip_address if ok else None)


@router.post("/chatbot/ask", response_model=ApiResponse[dict])
async def public_chat_with_ai(
    request: Request,
    payload: PublicChatRequest,
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_current_user_optional),
):
    limiter, identifier, role_label = await _check_and_increment_public_quota(request, current_user)
    rpm_ok, rpm_limiter, rpm_identifier = await _check_public_agent_redis_rpm(request, current_user)
    client_key = (
        f"ip:{hashlib.sha256(_extract_client_ip(request).encode()).hexdigest()[:16]}"
        if current_user is None
        else None
    )
    catalog_snapshot = await _safe_build_catalog_snapshot(db)

    try:
        response = await chatbot_service.ask_bot(
            message=payload.message,
            user_role=role_label,
            history=payload.history,
            retrieval_mode=payload.retrieval_mode,
            user_id=str(current_user.id) if current_user else None,
            auth_token=request.headers.get("authorization"),
            client_key=client_key,
            catalog_snapshot=catalog_snapshot,
            agent_rpm_exceeded=not rpm_ok,
            gateway_rpm_checked=True,
            page_context=sanitize_page_context(payload.page_context),
        )
        return ApiResponse(data=response)
    except Exception as e:
        if limiter and identifier is not None:
            await limiter.rollback(identifier)
        if rpm_limiter and rpm_identifier is not None:
            await rpm_limiter.rollback(rpm_identifier)
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/chatbot/ask/stream")
async def public_chat_with_ai_stream(
    request: Request,
    payload: PublicChatRequest,
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_current_user_optional),
):
    limiter, identifier, role_label = await _check_and_increment_public_quota(request, current_user)
    rpm_ok, rpm_limiter, rpm_identifier = await _check_public_agent_redis_rpm(request, current_user)
    client_key = (
        f"ip:{hashlib.sha256(_extract_client_ip(request).encode()).hexdigest()[:16]}"
        if current_user is None
        else None
    )
    catalog_snapshot = await _safe_build_catalog_snapshot(db)

    try:
        stream_gen = await chatbot_service.ask_bot_stream(
            message=payload.message,
            user_role=role_label,
            history=payload.history,
            retrieval_mode=payload.retrieval_mode,
            user_id=str(current_user.id) if current_user else None,
            auth_token=request.headers.get("authorization"),
            client_key=client_key,
            catalog_snapshot=catalog_snapshot,
            agent_rpm_exceeded=not rpm_ok,
            gateway_rpm_checked=True,
            page_context=sanitize_page_context(payload.page_context),
        )

        async def sse_wrapper():
            async for chunk in stream_gen:
                if isinstance(chunk, dict):
                    yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
                else:
                    yield f"data: {json.dumps({'text': str(chunk)}, ensure_ascii=False)}\n\n"

        return StreamingResponse(sse_wrapper(), media_type="text/event-stream")
    except Exception as e:
        if limiter and identifier is not None:
            await limiter.rollback(identifier)
        if rpm_limiter and rpm_identifier is not None:
            await rpm_limiter.rollback(rpm_identifier)
        raise HTTPException(status_code=500, detail=str(e))
