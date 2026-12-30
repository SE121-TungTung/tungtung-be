"""System Health, RBAC Matrix, and Center Pending Approvals Router."""

import asyncio
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import httpx
from fastapi import APIRouter, Depends
from sqlalchemy import func, text
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.core.redis import redis_manager
from app.core.route import ResponseWrapperRoute
from app.dependencies import require_any_role, require_role
from app.models.finance import Refund, RefundStatus, WalletTransaction, WalletTxStatus
from app.models.kpi import DisputeStatus, KpiDispute
from app.models.lead import Lead, LeadStatus
from app.models.substitution import SubstitutionRequest, SubstitutionStatus
from app.models.user import User, UserRole
from app.schemas.base_schema import ApiResponse

router = APIRouter(
    prefix="/system",
    tags=["System Health & Operations"],
    route_class=ResponseWrapperRoute,
)

ROLE_METADATA: List[Dict[str, str]] = [
    {
        "role": UserRole.SYSTEM_ADMIN.value,
        "label": "Quản trị Hệ thống",
        "layer": "governance",
        "scope": "Hạ tầng, cấu hình toàn cục, sức khỏe AI services, phân quyền RBAC, Audit Logs và hỗ trợ kỹ thuật.",
    },
    {
        "role": UserRole.CENTER_ADMIN.value,
        "label": "Quản lý Trung tâm",
        "layer": "governance",
        "scope": "Vận hành đào tạo, khóa/lớp học, xếp TKB tự động, KPI, duyệt bảng lương, hoàn tiền và báo cáo tài chính.",
    },
    {
        "role": UserRole.OFFICE_ADMIN.value,
        "label": "Nhân viên Học vụ",
        "layer": "operations",
        "scope": "Quản lý leads, tạo hồ sơ học viên, ghi danh, xếp lịch cơ bản, hóa đơn học phí và hỗ trợ nhập liệu KPI.",
    },
    {
        "role": UserRole.TEACHER.value,
        "label": "Giảng viên",
        "layer": "teaching",
        "scope": "Quản lý lớp dạy, điểm danh QR, bảng tin, tạo/chấm đề thi, Flashcards, lịch bận/dạy thay, KPI và phiếu lương.",
    },
    {
        "role": UserRole.TA.value,
        "label": "Trợ giảng",
        "layer": "teaching",
        "scope": "Hỗ trợ lớp học, điểm danh, quản lý bài đăng/tài liệu, hỗ trợ chấm bài và quản lý học liệu Flashcards.",
    },
    {
        "role": UserRole.STUDENT.value,
        "label": "Học viên chính thức",
        "layer": "learning",
        "scope": "Lớp học, tự điểm danh QR, thi IELTS, Adaptive Quiz, Phát âm AI, Flashcards FSRS, Lộ trình AI, Ví & Hóa đơn.",
    },
    {
        "role": UserRole.GUEST_STUDENT.value,
        "label": "Học viên dùng thử",
        "layer": "learning",
        "scope": "Luyện thi thử, Adaptive Quiz, luyện phát âm, Flashcards cơ bản và nhắn tin tư vấn theo quota miễn phí.",
    },
    {
        "role": UserRole.GUEST.value,
        "label": "Khách vãng lai",
        "layer": "learning",
        "scope": "Xem khóa học, lớp đang mở, thi thử công khai, trò chuyện AI giới hạn và gửi yêu cầu tư vấn.",
    },
]

RBAC_MODULES: List[Dict[str, Any]] = [
    {
        "module": "Hệ thống, Audit & Sức khỏe AI",
        "description": "Kiểm tra hạ tầng, microservices AI, ma trận phân quyền và nhật ký kiểm toán",
        "permissions": {
            "system_admin": "full",
            "center_admin": "read",
            "office_admin": "none",
            "teacher": "none",
            "ta": "none",
            "student": "none",
            "guest_student": "none",
            "guest": "none",
        },
    },
    {
        "module": "Cấu hình vận hành & Chatbot RAG",
        "description": "Cấu hình điểm danh, welcome message, chuỗi học tập và tài liệu RAG",
        "permissions": {
            "system_admin": "full",
            "center_admin": "full",
            "office_admin": "none",
            "teacher": "none",
            "ta": "none",
            "student": "none",
            "guest_student": "none",
            "guest": "none",
        },
    },
    {
        "module": "Quản lý Người dùng & Leads CRM",
        "description": "Tạo/cập nhật/khóa tài khoản và xử lý khách hàng đăng ký tư vấn",
        "permissions": {
            "system_admin": "full",
            "center_admin": "write",
            "office_admin": "write",
            "teacher": "none",
            "ta": "none",
            "student": "self",
            "guest_student": "self",
            "guest": "none",
        },
    },
    {
        "module": "Khóa học, Phòng học & Lớp học",
        "description": "Danh mục khóa học, cơ sở vật chất, vòng đời lớp và chứng chỉ",
        "permissions": {
            "system_admin": "full",
            "center_admin": "full",
            "office_admin": "write",
            "teacher": "read",
            "ta": "read",
            "student": "self",
            "guest_student": "read",
            "guest": "read",
        },
    },
    {
        "module": "Lịch học, Xếp TKB & Dạy thay",
        "description": "Chạy GA/CP-SAT xếp lịch, duyệt dạy thay và đăng ký lịch bận",
        "permissions": {
            "system_admin": "full",
            "center_admin": "full",
            "office_admin": "write",
            "teacher": "self",
            "ta": "self",
            "student": "self",
            "guest_student": "none",
            "guest": "none",
        },
    },
    {
        "module": "Đề thi IELTS, Chấm bài & Flashcards",
        "description": "Soạn đề, chấm bài tự luận, quản lý/kiểm duyệt bộ thẻ và hiệu chỉnh IRT",
        "permissions": {
            "system_admin": "full",
            "center_admin": "full",
            "office_admin": "read",
            "teacher": "write",
            "ta": "write",
            "student": "self",
            "guest_student": "self",
            "guest": "read",
        },
    },
    {
        "module": "KPI & Bảng lương (Payroll)",
        "description": "Thiết lập template KPI, tính toán, giải quyết khiếu nại và chi trả lương",
        "permissions": {
            "system_admin": "full",
            "center_admin": "full",
            "office_admin": "write",
            "teacher": "self",
            "ta": "self",
            "student": "none",
            "guest_student": "none",
            "guest": "none",
        },
    },
    {
        "module": "Tài chính, Hóa đơn & Ví điện tử",
        "description": "Thu học phí, duyệt hoàn tiền, duyệt giao dịch ví và báo cáo doanh thu",
        "permissions": {
            "system_admin": "full",
            "center_admin": "full",
            "office_admin": "write",
            "teacher": "self",
            "ta": "self",
            "student": "self",
            "guest_student": "none",
            "guest": "none",
        },
    },
]


async def _probe_http_service(
    client: httpx.AsyncClient,
    key: str,
    name: str,
    category: str,
    base_url: Optional[str],
    health_path: str = "/health",
) -> Dict[str, Any]:
    if not base_url or not base_url.strip():
        return {
            "key": key,
            "name": name,
            "category": category,
            "status": "not_configured",
            "latency_ms": None,
            "endpoint": None,
            "detail": "Chưa cấu hình URL dịch vụ trong biến môi trường.",
        }

    url = f"{base_url.rstrip('/')}{health_path}"
    started = time.perf_counter()
    try:
        response = await client.get(url)
        latency_ms = round((time.perf_counter() - started) * 1000, 1)
        if 200 <= response.status_code < 300:
            return {
                "key": key,
                "name": name,
                "category": category,
                "status": "healthy",
                "latency_ms": latency_ms,
                "endpoint": base_url.rstrip("/"),
                "detail": f"HTTP {response.status_code}",
            }
        return {
            "key": key,
            "name": name,
            "category": category,
            "status": "degraded",
            "latency_ms": latency_ms,
            "endpoint": base_url.rstrip("/"),
            "detail": f"Phản hồi HTTP {response.status_code}",
        }
    except Exception as exc:
        latency_ms = round((time.perf_counter() - started) * 1000, 1)
        return {
            "key": key,
            "name": name,
            "category": category,
            "status": "degraded",
            "latency_ms": latency_ms,
            "endpoint": base_url.rstrip("/"),
            "detail": f"Không thể kết nối: {type(exc).__name__}",
        }


def _check_database(db: Session) -> Dict[str, Any]:
    started = time.perf_counter()
    try:
        db.execute(text("SELECT 1"))
        latency_ms = round((time.perf_counter() - started) * 1000, 1)
        return {
            "key": "postgresql",
            "name": "PostgreSQL Database",
            "category": "infrastructure",
            "status": "healthy",
            "latency_ms": latency_ms,
            "endpoint": None,
            "detail": "Kết nối cơ sở dữ liệu ổn định.",
        }
    except Exception as exc:
        latency_ms = round((time.perf_counter() - started) * 1000, 1)
        return {
            "key": "postgresql",
            "name": "PostgreSQL Database",
            "category": "infrastructure",
            "status": "degraded",
            "latency_ms": latency_ms,
            "endpoint": None,
            "detail": f"Lỗi truy vấn: {type(exc).__name__}",
        }


async def _check_redis() -> Dict[str, Any]:
    if not redis_manager.redis_client:
        return {
            "key": "redis",
            "name": "Redis Cache & WebSocket",
            "category": "infrastructure",
            "status": "degraded",
            "latency_ms": None,
            "endpoint": None,
            "detail": "Redis client chưa được khởi tạo hoặc mất kết nối.",
        }

    started = time.perf_counter()
    try:
        await redis_manager.redis_client.ping()
        latency_ms = round((time.perf_counter() - started) * 1000, 1)
        return {
            "key": "redis",
            "name": "Redis Cache & WebSocket",
            "category": "infrastructure",
            "status": "healthy",
            "latency_ms": latency_ms,
            "endpoint": None,
            "detail": "PONG",
        }
    except Exception as exc:
        latency_ms = round((time.perf_counter() - started) * 1000, 1)
        return {
            "key": "redis",
            "name": "Redis Cache & WebSocket",
            "category": "infrastructure",
            "status": "degraded",
            "latency_ms": latency_ms,
            "endpoint": None,
            "detail": f"Lỗi kết nối Redis: {type(exc).__name__}",
        }


@router.get("/health", response_model=ApiResponse[Dict[str, Any]])
async def get_system_health(
    db: Session = Depends(get_db),
    _: User = Depends(require_role([UserRole.SYSTEM_ADMIN])),
):
    """Kiểm tra trạng thái và độ trễ của hạ tầng & các AI microservices."""
    db_status = _check_database(db)

    async with httpx.AsyncClient(timeout=3.0) as client:
        redis_status, chatbot_status, rec_status, grader_status = await asyncio.gather(
            _check_redis(),
            _probe_http_service(
                client,
                key="chatbot",
                name="Chatbot RAG Service",
                category="ai_service",
                base_url=settings.CHATBOT_SERVICE_URL,
            ),
            _probe_http_service(
                client,
                key="recommendation",
                name="Recommendation AI Service",
                category="ai_service",
                base_url=settings.RECOMMENDATION_SERVICE_URL,
            ),
            _probe_http_service(
                client,
                key="ielts_grader",
                name="IELTS Grader AI Service",
                category="ai_service",
                base_url=settings.AI_BASE_URL,
            ),
        )

    services = [db_status, redis_status, chatbot_status, rec_status, grader_status]
    has_degraded = any(item["status"] == "degraded" for item in services)

    from app.core.circuit_breaker import chatbot_cb, grader_cb
    from app.services.ai.recommendation_circuit_breaker import recommendation_cb

    cb_chatbot, cb_grader, cb_rec = await asyncio.gather(
        chatbot_cb.get_status(),
        grader_cb.get_status(),
        recommendation_cb.get_status(),
    )

    return ApiResponse(
        data={
            "overall_status": "degraded" if has_degraded else "healthy",
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "services": services,
            "circuit_breakers": {
                "chatbot": cb_chatbot,
                "ielts_grader": cb_grader,
                "recommendation": cb_rec,
            },
            "runtime": {
                "project_name": settings.PROJECT_NAME,
                "version": settings.VERSION,
                "gemini_model": settings.GEMINI_MODEL,
                "email_verification_mode": settings.EMAIL_VERIFICATION_MODE,
            },
        }
    )


@router.get("/rbac-matrix", response_model=ApiResponse[Dict[str, Any]])
def get_rbac_matrix(
    db: Session = Depends(get_db),
    _: User = Depends(require_role([UserRole.SYSTEM_ADMIN])),
):
    """Trả về thống kê tài khoản theo 8 vai trò và ma trận phân quyền phân hệ."""
    counts_raw = (
        db.query(User.role, func.count(User.id))
        .filter(User.deleted_at.is_(None))
        .group_by(User.role)
        .all()
    )
    counts_map: Dict[str, int] = {}
    for role_val, cnt in counts_raw:
        key = role_val.value if hasattr(role_val, "value") else str(role_val)
        counts_map[key] = int(cnt)

    roles_data = [
        {
            **meta,
            "user_count": counts_map.get(meta["role"], 0),
        }
        for meta in ROLE_METADATA
    ]

    return ApiResponse(
        data={
            "roles": roles_data,
            "modules": RBAC_MODULES,
            "total_users": sum(counts_map.values()),
        }
    )


@router.get("/pending-approvals", response_model=ApiResponse[Dict[str, Any]])
def get_pending_approvals(
    db: Session = Depends(get_db),
    _: User = Depends(
        require_any_role(
            UserRole.OFFICE_ADMIN,
            UserRole.CENTER_ADMIN,
            UserRole.SYSTEM_ADMIN,
        )
    ),
):
    """Tổng hợp số lượng đầu việc vận hành đang chờ xử lý / phê duyệt (có cache 15s)."""
    from app.core.cache import cache_get_json, cache_set_json

    cache_key = "cache:system:pending_approvals"
    cached = cache_get_json(cache_key)
    if cached is not None:
        return ApiResponse(data=cached)

    pending_leads = (
        db.query(func.count(Lead.id))
        .filter(Lead.status == LeadStatus.NEW, Lead.deleted_at.is_(None))
        .scalar()
        or 0
    )
    pending_substitutions = (
        db.query(func.count(SubstitutionRequest.id))
        .filter(
            SubstitutionRequest.status.in_(
                [SubstitutionStatus.PENDING, SubstitutionStatus.ACCEPTED]
            ),
            SubstitutionRequest.deleted_at.is_(None),
        )
        .scalar()
        or 0
    )
    pending_kpi_disputes = (
        db.query(func.count(KpiDispute.id))
        .filter(KpiDispute.status == DisputeStatus.PENDING)
        .scalar()
        or 0
    )
    pending_refunds = (
        db.query(func.count(Refund.id))
        .filter(Refund.status == RefundStatus.PENDING, Refund.deleted_at.is_(None))
        .scalar()
        or 0
    )
    pending_wallet_transactions = (
        db.query(func.count(WalletTransaction.id))
        .filter(
            WalletTransaction.status == WalletTxStatus.PENDING,
            WalletTransaction.deleted_at.is_(None),
        )
        .scalar()
        or 0
    )

    total = (
        int(pending_leads)
        + int(pending_substitutions)
        + int(pending_kpi_disputes)
        + int(pending_refunds)
        + int(pending_wallet_transactions)
    )

    payload = {
        "pending_leads": int(pending_leads),
        "pending_substitutions": int(pending_substitutions),
        "pending_kpi_disputes": int(pending_kpi_disputes),
        "pending_refunds": int(pending_refunds),
        "pending_wallet_transactions": int(pending_wallet_transactions),
        "total": total,
    }
    cache_set_json(cache_key, payload, ttl_seconds=15)
    return ApiResponse(data=payload)
