"""System Config router (Center Support auto-welcome configuration)."""

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.route import ResponseWrapperRoute
from app.dependencies import require_role
from app.models.user import UserRole
from app.schemas.base_schema import ApiResponse
from app.schemas.message.message import (
    CenterWelcomeConfigResponse,
    CenterWelcomeConfigUpdate,
)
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
