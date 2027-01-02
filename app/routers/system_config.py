"""System Config router (Center Support auto-welcome configuration)."""

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.route import ResponseWrapperRoute
from app.dependencies import require_role
from app.models.user import User, UserRole
from app.schemas.base_schema import ApiResponse
from app.schemas.kpi.kpi import (
    SystemPayrollDefaultsResponse,
    SystemPayrollDefaultsUpdate,
)
from app.schemas.message.message import (
    CenterWelcomeConfigResponse,
    CenterWelcomeConfigUpdate,
)
from app.services.kpi.payroll_service import teacher_payroll_config_service
from app.services.message.center_support_service import (
    get_welcome_config,
    update_welcome_config,
)

router = APIRouter(
    prefix="/system",
    tags=["System Config"],
    route_class=ResponseWrapperRoute,
)


@router.get("/center-welcome-message", response_model=ApiResponse[CenterWelcomeConfigResponse])
def read_center_welcome_message(
    db: Session = Depends(get_db),
    _=Depends(require_role([UserRole.OFFICE_ADMIN, UserRole.CENTER_ADMIN, UserRole.SYSTEM_ADMIN])),
):
    """Get auto-welcome message configuration for new Center Support rooms."""
    return ApiResponse(data=CenterWelcomeConfigResponse(**get_welcome_config(db)))


@router.put("/center-welcome-message", response_model=ApiResponse[CenterWelcomeConfigResponse])
def write_center_welcome_message(
    payload: CenterWelcomeConfigUpdate,
    db: Session = Depends(get_db),
    _=Depends(require_role([UserRole.CENTER_ADMIN, UserRole.SYSTEM_ADMIN])),
):
    """Update auto-welcome message configuration for new Center Support rooms."""
    updated = update_welcome_config(db, enabled=payload.enabled, message=payload.message)
    return ApiResponse(data=CenterWelcomeConfigResponse(**updated))


@router.get("/payroll-defaults", response_model=ApiResponse[SystemPayrollDefaultsResponse])
def read_payroll_defaults(
    db: Session = Depends(get_db),
    _=Depends(require_role([UserRole.OFFICE_ADMIN, UserRole.CENTER_ADMIN, UserRole.SYSTEM_ADMIN])),
):
    """Get center-wide default payroll policy tiers (FULL_TIME, PART_TIME, NATIVE) and native multiplier."""
    data = teacher_payroll_config_service.get_system_defaults(db)
    return ApiResponse(data=SystemPayrollDefaultsResponse(**data))


@router.put("/payroll-defaults", response_model=ApiResponse[SystemPayrollDefaultsResponse])
def write_payroll_defaults(
    payload: SystemPayrollDefaultsUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_role([UserRole.CENTER_ADMIN, UserRole.SYSTEM_ADMIN])),
):
    """Update center-wide default payroll policy tiers and native multiplier."""
    updated = teacher_payroll_config_service.update_system_defaults(
        db, payload, actor_id=current_user.id
    )
    return ApiResponse(
        data=SystemPayrollDefaultsResponse(**updated),
        message="Đã cập nhật khung lương mặc định thành công.",
    )
