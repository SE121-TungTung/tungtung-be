"""
Schedule Runs Router
====================
API endpoints for managing automated schedule runs (GA, CP-SAT, HYBRID).

Endpoints:
- POST   /api/v1/schedule/runs             -> Trigger schedule run
- GET    /api/v1/schedule/runs             -> List schedule runs history (paginated)
- GET    /api/v1/schedule/runs/{run_id}    -> Get detail results and proposals
- POST   /api/v1/schedule/runs/{run_id}/apply -> Apply proposals to class_sessions
- DELETE /api/v1/schedule/runs/{run_id}    -> Delete schedule run

All endpoints require admin authentication.
"""
import logging
from uuid import UUID
from typing import Any, Dict, Optional
from fastapi import APIRouter, Depends, Path, BackgroundTasks, Query, status
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.route import ResponseWrapperRoute
from app.dependencies import get_current_admin_user, CommonQueryParams
from app.models.user import User
from app.schemas.base_schema import ApiResponse
from app.schemas.schedule.ga_schedule import (
    GAApplyResponse,
    GARunDetailResponse,
    GARunResponse,
    GARunsSummaryResponse,
    GAScheduleRequest,
    ProposalPatchRequest,
    ProposalPatchResponse,
    SchedulePreflightRequest,
    SchedulePreflightResponse,
)
from app.services.schedule.ga_service import ga_schedule_service
from app.tasks.ga_tasks import dispatch_ga_task

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/schedule/runs",
    tags=["Schedule Runs"],
    route_class=ResponseWrapperRoute,
    dependencies=[Depends(get_current_admin_user)],
)


@router.post(
    "",
    response_model=ApiResponse[GARunResponse],
    status_code=status.HTTP_202_ACCEPTED,
    summary="Khởi chạy thuật toán xếp lịch (GA, CP-SAT, HYBRID)",
)
async def create_schedule_run(
    request: GAScheduleRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    """
    Khởi chạy thuật toán lập lịch với thuật toán tùy chọn:
    - `algorithm_type`: 'GA' | 'CP_SAT' | 'HYBRID' (mặc định 'CP_SAT')
    - `start_date`, `end_date`: Khoảng thời gian cần xếp lịch
    - `class_ids`: Danh sách lớp (để trống nếu xếp tất cả lớp active)

    Trả về `run_id` ngay lập tức (HTTP 202). Thuật toán chạy background.
    Theo dõi tiến độ tại `GET /api/v1/schedule/runs/{run_id}`.
    """
    result = ga_schedule_service.run_ga_schedule(db, request)

    dispatch_ga_task(background_tasks, result.run_id, request)

    return ApiResponse(
        data=result,
        message=f"Thuật toán {request.algorithm_type} đã bắt đầu chạy. Dùng run_id để theo dõi kết quả.",
    )


@router.get(
    "",
    summary="Lịch sử các lần chạy xếp lịch",
)
async def get_schedule_runs_history(
    params: CommonQueryParams = Depends(),
    status_filter: Optional[str] = Query(
        None,
        pattern="^(running|ready|applied|failed|superseded)$",
        description="Lọc theo nhóm trạng thái hàng đợi",
    ),
    db: Session = Depends(get_db),
):
    """Lấy danh sách các lần chạy xếp lịch với phân trang."""
    return ga_schedule_service.get_run_history(
        db, page=params.page, limit=params.limit, status_filter=status_filter
    )


@router.get(
    "/summary",
    response_model=ApiResponse[GARunsSummaryResponse],
    summary="Thống kê tổng quan hàng đợi xếp lịch",
)
async def get_schedule_runs_summary(
    db: Session = Depends(get_db),
):
    """Trả về số lượng lần chạy theo từng trạng thái trên toàn bộ lịch sử."""
    result = ga_schedule_service.get_runs_summary(db)
    return ApiResponse(data=result)


@router.post(
    "/preflight",
    response_model=ApiResponse[SchedulePreflightResponse],
    summary="Kiểm tra dữ liệu trước khi xếp lịch (HC9 + kích thước mô hình)",
)
async def preflight_schedule_run(
    request: SchedulePreflightRequest,
    db: Session = Depends(get_db),
):
    """Kiểm tra quota HC9, sức chứa phòng và ước lượng kích thước mô hình CP-SAT."""
    result = ga_schedule_service.preflight_schedule(db, request)
    return ApiResponse(data=result)


@router.get(
    "/{run_id}",
    response_model=ApiResponse[GARunDetailResponse],
    summary="Chi tiết kết quả run và danh sách đề xuất",
)
async def get_schedule_run_detail(
    run_id: UUID = Path(..., description="ID của lần chạy xếp lịch"),
    db: Session = Depends(get_db),
):
    """
    Lấy chi tiết kết quả của một lần chạy xếp lịch:
    - Danh sách các buổi học được đề xuất (sessions proposal)
    - Xung đột (nếu có)
    - Chỉ số tối ưu (best_fitness, hard_violations, soft_score, runtime)
    """
    result = ga_schedule_service.get_run_result(db, run_id)
    return ApiResponse(data=result)


@router.patch(
    "/{run_id}/proposals/{proposal_id}",
    response_model=ApiResponse[ProposalPatchResponse],
    summary="Tinh chỉnh thủ công một buổi học trong đề xuất",
)
async def patch_schedule_proposal(
    request: ProposalPatchRequest,
    run_id: UUID = Path(..., description="ID của lần chạy xếp lịch"),
    proposal_id: UUID = Path(..., description="ID của buổi đề xuất cần sửa"),
    db: Session = Depends(get_db),
):
    """Cập nhật ngày/ca/phòng/giáo viên cho 1 buổi đề xuất và kiểm tra lại HC1-HC9."""
    result = ga_schedule_service.patch_proposal(db, run_id, proposal_id, request)
    return ApiResponse(data=result)


@router.post(
    "/{run_id}/apply",
    response_model=ApiResponse[GAApplyResponse],
    status_code=status.HTTP_201_CREATED,
    summary="Phê duyệt & Áp dụng lịch đề xuất vào class_sessions",
)
async def apply_schedule_run_proposal(
    background_tasks: BackgroundTasks,
    run_id: UUID = Path(..., description="ID của lần chạy cần phê duyệt và áp dụng"),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_admin_user),
):
    """
    Admin xác nhận và áp dụng đề xuất vào lịch học thực tế:
    - Kiểm tra tính hợp lệ và không có vi phạm cứng
    - Ghi nhận hàng loạt các bản ghi vào bảng `class_sessions`
    - Cập nhật trạng thái run sang `applied`
    - Gửi thông báo bất đồng bộ cho giáo viên và học viên liên quan
    """
    result = ga_schedule_service.apply_ga_proposal(
        db, run_id, background_tasks=background_tasks, actor_id=current_user.id
    )
    return ApiResponse(data=result)


@router.delete(
    "/{run_id}",
    response_model=ApiResponse[Dict[str, Any]],
    summary="Xóa lần chạy xếp lịch",
)
async def delete_schedule_run(
    run_id: UUID = Path(..., description="ID của lần chạy cần xóa"),
    db: Session = Depends(get_db),
):
    """Soft delete lần chạy xếp lịch và tất cả đề xuất liên quan."""
    result = ga_schedule_service.delete_run(db, run_id)
    return ApiResponse(data=result)
