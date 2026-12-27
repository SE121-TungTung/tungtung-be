from fastapi import APIRouter, Depends, status
from sqlalchemy.orm import Session
from typing import List
from uuid import UUID

from app.core.database import get_db
from app.core.route import ResponseWrapperRoute
from app.schemas.base_schema import ApiResponse
from app.schemas.academic.substitution import SubstitutionRequestCreate, SubstitutionRequestResponse
from app.services.academic.substitution_service import substitution_service
from app.models.user import User, UserRole
from app.dependencies import (
    get_current_active_user,
    get_current_teacher_or_admin,
    get_current_admin_user,
    require_any_role,
)

router = APIRouter(route_class=ResponseWrapperRoute, prefix="/substitutions", tags=["Substitutions"])

@router.post("", response_model=ApiResponse[SubstitutionRequestResponse], status_code=status.HTTP_201_CREATED)
def create_substitution_request(
    payload: SubstitutionRequestCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_teacher_or_admin)
):
    """
    Teacher creates a new substitution request for their own class session.
    """
    request = substitution_service.create_request(db, payload, current_user.id)
    return ApiResponse(data=SubstitutionRequestResponse.model_validate(request))

@router.get("", response_model=ApiResponse[List[SubstitutionRequestResponse]])
def get_substitution_requests(
    db: Session = Depends(get_db),
    current_user: User = Depends(
        require_any_role(
            UserRole.TEACHER,
            UserRole.TA,
            UserRole.OFFICE_ADMIN,
            UserRole.CENTER_ADMIN,
            UserRole.SYSTEM_ADMIN,
        )
    ),
):
    """
    Get substitution requests relevant to the user.
    Admin (office/center/system) sees all. Teacher sees requests they made, are targeted for, or open requests.
    TA sees only requests they made or are targeted for.
    """
    if current_user.role in (UserRole.OFFICE_ADMIN, UserRole.CENTER_ADMIN, UserRole.SYSTEM_ADMIN):
        role = "admin"
    elif current_user.role == UserRole.TA:
        role = "ta"
    else:
        role = "teacher"
    requests = substitution_service.get_requests(db, current_user.id, role)
    return ApiResponse(data=[SubstitutionRequestResponse.model_validate(r) for r in requests])

@router.post("/{request_id}/accept", response_model=ApiResponse[SubstitutionRequestResponse])
def accept_substitution(
    request_id: UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_teacher_or_admin)
):
    """
    Substitute teacher accepts a substitution request.
    """
    request = substitution_service.substitute_accept(db, request_id, current_user.id)
    return ApiResponse(data=SubstitutionRequestResponse.model_validate(request))

@router.post("/{request_id}/decline", response_model=ApiResponse[SubstitutionRequestResponse])
def decline_substitution(
    request_id: UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_teacher_or_admin)
):
    """
    Substitute teacher declines a substitution request.
    """
    request = substitution_service.substitute_decline(db, request_id, current_user.id)
    return ApiResponse(data=SubstitutionRequestResponse.model_validate(request))

@router.post("/{request_id}/approve", response_model=ApiResponse[SubstitutionRequestResponse])
def admin_approve_substitution(
    request_id: UUID,
    target_substitute_id: UUID = None,
    admin_note: str = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(
        require_any_role(
            UserRole.OFFICE_ADMIN,
            UserRole.CENTER_ADMIN,
            UserRole.SYSTEM_ADMIN,
        )
    ),
):
    """
    Admin approves a substitution request.
    Can choose or override target_substitute_id.
    """
    request = substitution_service.admin_approve(db, request_id, current_user.id, target_substitute_id, admin_note)
    return ApiResponse(data=SubstitutionRequestResponse.model_validate(request))

@router.post("/{request_id}/reject", response_model=ApiResponse[SubstitutionRequestResponse])
def admin_reject_substitution(
    request_id: UUID,
    admin_note: str = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(
        require_any_role(
            UserRole.OFFICE_ADMIN,
            UserRole.CENTER_ADMIN,
            UserRole.SYSTEM_ADMIN,
        )
    ),
):
    """
    Admin rejects a substitution request.
    """
    request = substitution_service.admin_reject(db, request_id, current_user.id, admin_note)
    return ApiResponse(data=SubstitutionRequestResponse.model_validate(request))


@router.post("/{request_id}/cancel", response_model=ApiResponse[SubstitutionRequestResponse])
def cancel_substitution(
    request_id: UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_teacher_or_admin),
):
    """
    Requester or Admin cancels a substitution request before final approval.
    """
    is_admin = current_user.role in (
        UserRole.OFFICE_ADMIN,
        UserRole.CENTER_ADMIN,
        UserRole.SYSTEM_ADMIN,
    )
    request = substitution_service.cancel_request(db, request_id, current_user.id, is_admin=is_admin)
    return ApiResponse(data=SubstitutionRequestResponse.model_validate(request))
