from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session, joinedload
from uuid import UUID
from typing import List, Optional

from app.core.database import get_db
from app.dependencies import get_current_admin_user, get_current_active_user, get_current_user, CommonQueryParams, require_non_guest, require_any_role
from app.models.academic import Class, ClassStatus
from app.routers.generator import create_crud_router
from app.schemas.academic.classes import ClassCreate, ClassResponse, ClassUpdate
from app.models.user import UserRole, User
from app.repositories.class_session import class_repository

# Step 1: Import core components
from app.core.route import ResponseWrapperRoute
from app.schemas.base_schema import ApiResponse, PaginationResponse
from app.core.exceptions import APIException

# Generate base CRUD
base_router = create_crud_router(
    model=Class,
    db_dependency=get_db,
    auth_dependency=require_non_guest,
    write_auth_dependency=require_any_role(UserRole.SYSTEM_ADMIN, UserRole.CENTER_ADMIN, UserRole.OFFICE_ADMIN),
    exclude_routes=["list", "get", "create", "update"]
)

# Step 1: Khai báo Router với ResponseWrapperRoute
router = APIRouter(tags=["Classes"], route_class=ResponseWrapperRoute)
router.include_router(base_router, prefix="")

# ============================================================
# LIST CLASSES
# ============================================================
@router.get("/classes", response_model=PaginationResponse[ClassResponse])
def list_classes(
    params: CommonQueryParams = Depends(),
    sort_by: Optional[str] = Query("created_at"),
    sort_order: str = Query("asc", pattern="^(asc|desc)$"),
    search: Optional[str] = Query(None),
    include_deleted: bool = Query(False),
    db: Session = Depends(get_db),
    current_user = Depends(require_non_guest)
):
    """Danh sách lớp học có phân trang, sort, search và join các bảng liên quan"""

    query = (
        db.query(Class)
        .options(
            joinedload(Class.course),
            joinedload(Class.teacher),
            joinedload(Class.substitute_teacher),
            joinedload(Class.room),
        )
    )

    if not include_deleted:
        query = query.filter(Class.deleted_at.is_(None))

    if search:
        search_term = f"%{search.lower()}%"
        query = query.filter(Class.name.ilike(search_term))

    # --- Sort ---
    sort_column = getattr(Class, sort_by, None)
    if sort_column is not None:
        if sort_order.lower() == "desc":
            sort_column = sort_column.desc()
        query = query.order_by(sort_column)

    # Step 3: Xử lý Pagination
    total = query.count()
    items = query.offset(params.skip).limit(params.limit).all()

    result_data = [
        {
            **class_.__dict__,
            "course_name": class_.course.name if class_.course else None,
            "course_session_duration_minutes": (
                class_.course.session_duration_minutes if class_.course else None
            ),
            "effective_session_duration_minutes": (
                class_.session_duration_minutes
                or (class_.course.session_duration_minutes if class_.course else None)
            ),
            "teacher_name": f"{class_.teacher.first_name} {class_.teacher.last_name}" if class_.teacher else None,
            "substitute_teacher_name": f"{class_.substitute_teacher.first_name} {class_.substitute_teacher.last_name}" if class_.substitute_teacher else None,
            "room_name": class_.room.name if class_.room else None,
        }
        for class_ in items
    ]

    return PaginationResponse(
        data=result_data,
        total=total,
        page=params.page,
        limit=params.limit
    )

# ============================================================
# GET CLASS DETAIL
# ============================================================
def _serialize_class(c: Class) -> ClassResponse:
    return ClassResponse.model_validate(c).model_copy(
        update={
            "course_name": c.course.name if c.course else None,
            "course_session_duration_minutes": (
                c.course.session_duration_minutes if c.course else None
            ),
            "effective_session_duration_minutes": (
                c.session_duration_minutes
                or (c.course.session_duration_minutes if c.course else None)
            ),
            "teacher_name": c.teacher.full_name if c.teacher else None,
            "substitute_teacher_name": c.substitute_teacher.full_name if c.substitute_teacher else None,
            "room_name": c.room.name if c.room else None,
        }
    )


def _load_class_with_relations(db: Session, class_id: UUID) -> Optional[Class]:
    return (
        db.query(Class)
        .options(
            joinedload(Class.course),
            joinedload(Class.teacher),
            joinedload(Class.substitute_teacher),
            joinedload(Class.room),
        )
        .filter(Class.id == class_id)
        .first()
    )


@router.get("/classes/{class_id}", response_model=ApiResponse[ClassResponse])
def get_class(class_id: UUID, db: Session = Depends(get_db), current_user = Depends(require_non_guest)):
    c = _load_class_with_relations(db, class_id)

    if not c:
        raise APIException(status_code=404, code="NOT_FOUND", message="Class not found")

    return ApiResponse(data=_serialize_class(c))


# ============================================================
# CREATE / UPDATE CLASS (explicit Pydantic validation + nullable resets)
# ============================================================
@router.post("/classes", status_code=201, response_model=ApiResponse[ClassResponse])
def create_class(
    payload: ClassCreate,
    db: Session = Depends(get_db),
    current_user = Depends(require_any_role(UserRole.SYSTEM_ADMIN, UserRole.CENTER_ADMIN, UserRole.OFFICE_ADMIN)),
):
    data = payload.model_dump(exclude_unset=True)
    if "status" in data and isinstance(data["status"], str):
        try:
            data["status"] = ClassStatus(data["status"])
        except ValueError as exc:
            raise APIException(status_code=422, code="VALIDATION_ERROR", message=f"Invalid class status: {data['status']}") from exc
    data["created_by"] = current_user.id
    db_obj = Class(**data)
    db.add(db_obj)
    db.commit()
    db.refresh(db_obj)
    loaded = _load_class_with_relations(db, db_obj.id) or db_obj
    return ApiResponse(data=_serialize_class(loaded))


@router.put("/classes/{item_id}", response_model=ApiResponse[ClassResponse])
def update_class(
    item_id: UUID,
    payload: ClassUpdate,
    db: Session = Depends(get_db),
    current_user = Depends(require_any_role(UserRole.SYSTEM_ADMIN, UserRole.CENTER_ADMIN, UserRole.OFFICE_ADMIN)),
):
    db_obj = db.query(Class).filter(Class.id == item_id, Class.deleted_at.is_(None)).first()
    if not db_obj:
        raise APIException(status_code=404, code="NOT_FOUND", message="Class not found")

    nullable_fields = {
        "session_duration_minutes",
        "weekly_pattern",
        "substitute_teacher_id",
        "ta_id",
        "room_id",
        "eligible_teacher_ids",
        "shared_student_group_id",
        "online_meeting_url",
        "notes",
    }
    update_data = payload.model_dump(exclude_unset=True)
    for field, value in update_data.items():
        if not hasattr(db_obj, field):
            continue
        if field == "status" and isinstance(value, str):
            try:
                value = ClassStatus(value)
            except ValueError as exc:
                raise APIException(status_code=422, code="VALIDATION_ERROR", message=f"Invalid class status: {value}") from exc
        if value is not None or field in nullable_fields:
            setattr(db_obj, field, value)

    db_obj.updated_by = current_user.id
    db.add(db_obj)
    db.commit()
    db.refresh(db_obj)
    loaded = _load_class_with_relations(db, db_obj.id) or db_obj
    return ApiResponse(data=_serialize_class(loaded))

# ============================================================
# TEACHER CLASSES
# ============================================================
@router.get("/teacher/classes", response_model=PaginationResponse[ClassResponse])
def get_classes_by_teacher(
    params: CommonQueryParams = Depends(),
    current_user = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    if current_user.role != UserRole.TEACHER:
        raise APIException(
            status_code=403, 
            code="FORBIDDEN", 
            message="Access forbidden: Only teachers can access their classes."
        )

    return class_repository.get_classes_by_teacher(
        db, 
        teacher_id=current_user.id,
        page=params.page,
        limit=params.limit
    )