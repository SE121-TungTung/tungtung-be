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
from typing import Any, Dict
from fastapi import APIRouter, Depends, Path, BackgroundTasks, status
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.route import ResponseWrapperRoute
from app.dependencies import get_current_admin_user, CommonQueryParams
from app.schemas.base_schema import ApiResponse
from app.schemas.schedule.ga_schedule import (
    GAApplyResponse,
    GARunDetailResponse,
    GARunResponse,
    GAScheduleRequest,
)
from app.services.schedule.ga_service import ga_schedule_service
from app.tasks.ga_tasks import execute_ga_task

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

    # Trigger Celery background task with FastAPI BackgroundTasks fallback
    try:
        execute_ga_task.delay(str(result.run_id), request.model_dump(mode="json"))
    except Exception as exc:
        logger.warning(
            f"Celery task dispatch failed ({exc}), falling back to FastAPI BackgroundTasks for run_id {result.run_id}"
        )
        background_tasks.add_task(
            ga_schedule_service.execute_ga_background, result.run_id, request
        )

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
    db: Session = Depends(get_db),
):
    """Lấy danh sách các lần chạy xếp lịch với phân trang."""
    return ga_schedule_service.get_run_history(
        db, page=params.page, limit=params.limit
    )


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


@router.post(
    "/{run_id}/apply",
    response_model=ApiResponse[GAApplyResponse],
    status_code=status.HTTP_201_CREATED,
    summary="Phê duyệt & Áp dụng lịch đề xuất vào class_sessions",
)
async def apply_schedule_run_proposal(
    run_id: UUID = Path(..., description="ID của lần chạy cần phê duyệt và áp dụng"),
    db: Session = Depends(get_db),
):
    """
    Admin xác nhận và áp dụng đề xuất vào lịch học thực tế:
    - Kiểm tra tính hợp lệ và không có vi phạm cứng
    - Ghi nhận hàng loạt các bản ghi vào bảng `class_sessions`
    - Cập nhật trạng thái run sang `applied`
    - Gửi thông báo cho giáo viên và học viên liên quan
    """
    result = ga_schedule_service.apply_ga_proposal(db, run_id)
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
