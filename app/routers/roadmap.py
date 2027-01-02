"""Router: Curriculum-Centric DB Roadmap (Cluster B Phase 4).

Prefix: /api/v1/roadmap
No manual refresh endpoint — updates happen automatically via learning events.
"""

from uuid import UUID

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.route import ResponseWrapperRoute
from app.dependencies import get_current_active_user
from app.models.user import User
from app.schemas.base_schema import ApiResponse
from app.schemas.roadmap import (
    DailySessionStepOut,
    RoadmapEventOut,
    RoadmapGoalUpdateRequest,
    RoadmapUnitOut,
    StudentRoadmapResponse,
)
from app.services.roadmap.roadmap_service import roadmap_service

router = APIRouter(
    prefix="/roadmap",
    tags=["Roadmap"],
    route_class=ResponseWrapperRoute,
)


def _serialize_roadmap(db: Session, student_id: UUID) -> StudentRoadmapResponse:
    roadmap, units, events = roadmap_service.get_or_create_student_roadmap(db, student_id)
    steps = [DailySessionStepOut(**s) for s in (roadmap.today_session_steps or [])]
    return StudentRoadmapResponse(
        id=roadmap.id,
        student_id=roadmap.student_id,
        template_id=roadmap.template_id,
        current_band=float(roadmap.current_band),
        target_band=float(roadmap.target_band),
        weakest_skill=roadmap.weakest_skill,
        expected_exam_date=roadmap.expected_exam_date,
        daily_study_minutes=int(roadmap.daily_study_minutes),
        estimated_weeks=int(roadmap.estimated_weeks),
        current_stage=int(roadmap.current_stage),
        completion_pct=float(roadmap.completion_pct),
        ai_narrative=roadmap.ai_narrative,
        ai_narrative_updated_at=roadmap.ai_narrative_updated_at,
        today_session_date=roadmap.today_session_date,
        today_session_steps=steps,
        signals_snapshot=roadmap.signals_snapshot or {},
        last_event_at=roadmap.last_event_at,
        units=[RoadmapUnitOut.model_validate(u) for u in units],
        events=[RoadmapEventOut.model_validate(e) for e in events],
    )


@router.get(
    "/me",
    response_model=ApiResponse[StudentRoadmapResponse],
    summary="Lấy lộ trình học tập cá nhân lưu trong DB kèm 6 tín hiệu giải thích & nhật ký tự động",
)
def get_my_roadmap(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    return ApiResponse(data=_serialize_roadmap(db, current_user.id))


@router.post(
    "/me/steps/{step_id}/complete",
    response_model=ApiResponse[StudentRoadmapResponse],
    summary="Đánh dấu hoàn thành 1 bước trong phiên học hôm nay",
)
def complete_daily_step(
    step_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    roadmap_service.complete_daily_step(db, current_user.id, step_id)
    return ApiResponse(
        data=_serialize_roadmap(db, current_user.id),
        message="Đã ghi nhận hoàn thành bước học hôm nay.",
    )


@router.post(
    "/me/units/{unit_id}/complete",
    response_model=ApiResponse[StudentRoadmapResponse],
    summary="Đánh dấu hoàn thành 1 bài học trong lộ trình (tự động mở khóa chặng tiếp theo nếu đạt điều kiện)",
)
def complete_roadmap_unit(
    unit_id: UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    roadmap_service.complete_unit(db, current_user.id, unit_id)
    return ApiResponse(
        data=_serialize_roadmap(db, current_user.id),
        message="Đã cập nhật tiến độ lộ trình.",
    )


@router.put(
    "/me/goal",
    response_model=ApiResponse[StudentRoadmapResponse],
    summary="Cập nhật mục tiêu Band / ngày thi / thời lượng học và tự động tính lại lộ trình",
)
async def update_my_roadmap_goal(
    payload: RoadmapGoalUpdateRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    roadmap_service.update_goal(
        db=db,
        student_id=current_user.id,
        target_band=payload.target_band,
        expected_exam_date=payload.expected_exam_date,
        daily_study_minutes=payload.daily_study_minutes,
    )
    try:
        from sqlalchemy.orm.attributes import flag_modified
        from app.services.ai.recommendation_service import recommendation_service

        prefs = dict(current_user.preferences or {})
        changed = False
        if payload.target_band is not None:
            band_val = max(4.0, min(9.0, float(payload.target_band)))
            prefs["target_band"] = band_val
            prefs["target_cefr"] = recommendation_service._band_to_cefr(band_val)
            changed = True
        if payload.expected_exam_date is not None:
            prefs["expected_exam_date"] = payload.expected_exam_date.isoformat()
            changed = True
        if payload.daily_study_minutes is not None:
            prefs["daily_study_minutes"] = max(15, min(240, int(payload.daily_study_minutes)))
            changed = True
        if changed:
            current_user.preferences = prefs
            flag_modified(current_user, "preferences")
            db.commit()
        await recommendation_service.invalidate_student_recommendation_cache(db, current_user.id)
    except Exception:
        pass
    return ApiResponse(
        data=_serialize_roadmap(db, current_user.id),
        message="Đã lưu mục tiêu và tự động cập nhật lộ trình.",
    )
