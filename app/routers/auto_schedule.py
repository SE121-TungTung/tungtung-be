"""
Auto Schedule Router
==================
API endpoints for the Auto Schedule optimizer (GA, CP-SAT, HYBRID).

All endpoints require admin authentication.
"""
from fastapi import APIRouter, Depends, Path, Query, status, BackgroundTasks
from typing import Any, Dict
from sqlalchemy.orm import Session
from uuid import UUID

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

router = APIRouter(
    prefix="/schedule/auto",
    tags=["Auto Schedule Optimizer"],
    route_class=ResponseWrapperRoute,
    dependencies=[Depends(get_current_admin_user)],
)

@router.post(
    "/run",
    response_model=ApiResponse[GARunResponse],
    status_code=status.HTTP_202_ACCEPTED,
    summary="Chạy thuật toán tạo đề xuất TKB",
)
async def run_auto_schedule(
    request: GAScheduleRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    """
    Khởi chạy thuật toán lập lịch (GA, CP-SAT, HYBRID).

    - Trả về `run_id` ngay lập tức (HTTP 202).
    - Thuật toán chạy background. Poll `GET /runs/{run_id}` để xem kết quả.
    - Khi status = `completed`, call `POST /runs/{run_id}/apply` để áp dụng.
    """
    # The request payload now contains algorithm_type which is passed to the task
    result = ga_schedule_service.run_ga_schedule(db, request)

    # Trigger Celery background task with BackgroundTasks fallback
    try:
        execute_ga_task.delay(str(result.run_id), request.model_dump(mode='json'))
    except Exception:
        background_tasks.add_task(
            ga_schedule_service.execute_ga_background, result.run_id, request
        )

    return ApiResponse(data=result, message="Thuật toán đã bắt đầu chạy. Dùng run_id để theo dõi kết quả.")

@router.get(
    "/runs",
    summary="Lịch sử các lần chạy",
)
async def get_auto_run_history(
    params: CommonQueryParams = Depends(),
    db: Session = Depends(get_db),
):
    """Lấy danh sách các lần chạy với phân trang."""
    return ga_schedule_service.get_run_history(db, page=params.page, limit=params.limit)

@router.get(
    "/runs/{run_id}",
    response_model=ApiResponse[GARunDetailResponse],
    summary="Chi tiết kết quả run",
)
async def get_auto_run_detail(
    run_id: UUID = Path(..., description="ID của run"),
    db: Session = Depends(get_db),
):
    """
    Lấy chi tiết kết quả của một lần chạy.
    """
    result = ga_schedule_service.get_run_result(db, run_id)
    return ApiResponse(data=result)

@router.post(
    "/runs/{run_id}/apply",
    response_model=ApiResponse[GAApplyResponse],
    status_code=status.HTTP_201_CREATED,
    summary="Confirm & apply proposal",
)
async def apply_auto_proposal(
    run_id: UUID = Path(..., description="ID của run cần apply"),
    db: Session = Depends(get_db),
):
    """
    Admin xác nhận và áp dụng đề xuất vào lịch học thực tế.
    """
    result = ga_schedule_service.apply_ga_proposal(db, run_id)
    return ApiResponse(data=result)

@router.delete(
    "/runs/{run_id}",
    response_model=ApiResponse[Dict[str, Any]],
    summary="Xóa run",
)
async def delete_auto_run(
    run_id: UUID = Path(..., description="ID của run cần xóa"),
    db: Session = Depends(get_db),
):
    """Soft delete run và tất cả proposals liên quan."""
    result = ga_schedule_service.delete_run(db, run_id)
    return ApiResponse(data=result)
