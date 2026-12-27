"""Phase 3 unit tests: CSOP CRUD schemas, preflight validation, and manual proposal patch."""
from __future__ import annotations

import json
from datetime import date, datetime, time, timezone
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.models.academic import CourseLevel, CourseStatus, CourseType, RoomStatus, RoomType
from app.models.ga_schedule import GARun, GARunStatus, GAScheduleProposal
from app.schemas.academic.classes import ClassResponse
from app.schemas.academic.course import CourseResponse
from app.schemas.academic.room import RoomResponse
from app.schemas.schedule.ga_schedule import (
    ProposalPatchRequest,
    SchedulePreflightRequest,
)
from app.schemas.system.user import UserUpdate, UserUpdateForm
from app.services.schedule.ga_service import ga_schedule_service
from app.services.schedule.models import (
    ClassInput,
    OperatingHoursConfig,
    RoomInput,
    ScheduleConfig,
    TeacherInput,
)


def _sample_csop_entities(teacher_quota=None, current_students=12):
    t1 = TeacherInput(teacher_id=uuid4(), name="Native 1", teacher_type="native")
    t2 = TeacherInput(teacher_id=uuid4(), name="Local 1", teacher_type="local")
    r1 = RoomInput(room_id=uuid4(), name="R101", capacity=25)
    c1 = ClassInput(
        class_id=uuid4(),
        class_name="IELTS-A",
        eligible_teacher_ids=[t1.teacher_id, t2.teacher_id],
        default_teacher_id=t1.teacher_id,
        current_students=current_students,
        max_students=25,
        sessions_per_week=2,
        session_duration_minutes=90,
        teacher_quota=teacher_quota or {},
    )
    op = OperatingHoursConfig(scheduling_mode="fixed_slot")
    cfg = ScheduleConfig()
    return [c1], [r1], [t1, t2], op, cfg


def test_csop_crud_schemas_expose_fields_and_parse_json_form():
    now = datetime.now(timezone.utc)
    cid, course_id, tid, rid = uuid4(), uuid4(), uuid4(), uuid4()

    cls = ClassResponse(
        id=cid,
        name="IELTS-CSOP",
        course_id=course_id,
        teacher_id=tid,
        room_id=rid,
        start_date=date(2026, 5, 4),
        end_date=date(2026, 6, 4),
        max_students=20,
        current_students=10,
        fee_amount=5000000,
        sessions_per_week=2,
        weekly_pattern="mon_wed_fri",
        enforce_same_start_time=True,
        eligible_teacher_ids=[tid],
        shared_student_group_id="cohort-a",
        status="active",
        notes=None,
        created_at=now,
    )
    assert cls.weekly_pattern == "mon_wed_fri"
    assert cls.enforce_same_start_time is True
    assert cls.eligible_teacher_ids == [tid]
    assert cls.shared_student_group_id == "cohort-a"

    course = CourseResponse(
        id=course_id,
        name="IELTS 6.5",
        level=CourseLevel.INTERMEDIATE,
        course_type=CourseType.IELTS,
        duration_hours=40,
        session_duration_minutes=90,
        required_room_type="classroom",
        required_equipment=None,
        teacher_quota=None,
        fee_amount=5000000,
        status=CourseStatus.ACTIVE,
        created_at=now,
        updated_at=now,
    )
    assert course.session_duration_minutes == 90
    assert course.required_equipment == []
    assert course.teacher_quota == {}

    room = RoomResponse(
        id=rid,
        name="A101",
        capacity=25,
        room_type=RoomType.CLASSROOM,
        status=RoomStatus.AVAILABLE,
        changeover_buffer_minutes=15,
        unavailable_slots=None,
        created_at=now,
        updated_at=now,
    )
    assert room.changeover_buffer_minutes == 15
    assert room.unavailable_slots == []

    form = UserUpdateForm(
        first_name="Minh",
        teacher_type="native",
        contract_type="full_time",
        scheduling_profile=json.dumps({"max_daily_minutes": 240, "preferred_time_period": "morning"}),
    )
    upd = form.to_update_schema(UserUpdate)
    assert upd.teacher_type == "native"
    assert upd.contract_type == "full_time"
    assert upd.scheduling_profile == {"max_daily_minutes": 240, "preferred_time_period": "morning"}


def test_preflight_schedule_valid_returns_model_size():
    entities = _sample_csop_entities()
    req = SchedulePreflightRequest(
        start_date=date(2026, 5, 4),
        end_date=date(2026, 5, 10),
        scheduling_mode="fixed_slot",
    )
    with patch.object(ga_schedule_service, "_load_csop_inputs", return_value=entities):
        resp = ga_schedule_service.preflight_schedule(MagicMock(), req)

    assert resp.valid is True
    assert resp.hc9_errors == []
    assert resp.class_count == 1
    assert resp.room_count == 1
    assert resp.teacher_count == 2
    assert resp.total_sessions == 2
    assert resp.model_size.get("n_bool_vars", 0) > 0


def test_preflight_schedule_invalid_hc9_quota_returns_errors():
    # Impossible quota: native min 3 for a class with only 2 sessions in window
    entities = _sample_csop_entities(
        teacher_quota={"native": {"min": 3, "max": 3}, "local": {"min": 0, "max": 0}}
    )
    req = SchedulePreflightRequest(
        start_date=date(2026, 5, 4),
        end_date=date(2026, 5, 10),
        scheduling_mode="fixed_slot",
    )
    with patch.object(ga_schedule_service, "_load_csop_inputs", return_value=entities):
        resp = ga_schedule_service.preflight_schedule(MagicMock(), req)

    assert resp.valid is False
    assert len(resp.hc9_errors) >= 1


def test_patch_proposal_rejects_non_completed_run():
    mock_run = MagicMock(spec=GARun)
    mock_run.status = GARunStatus.APPLIED
    db = MagicMock()
    db.query.return_value.filter.return_value.first.return_value = mock_run

    with pytest.raises(HTTPException) as exc:
        ga_schedule_service.patch_proposal(db, uuid4(), uuid4(), ProposalPatchRequest(time_slots=[2]))
    assert exc.value.status_code == 409


def test_patch_proposal_detects_collision_and_updates_metrics():
    classes, rooms, teachers, op, cfg = _sample_csop_entities()
    c1, r1, t1 = classes[0], rooms[0], teachers[0]

    run_id = uuid4()
    mock_run = MagicMock(spec=GARun)
    mock_run.id = run_id
    mock_run.status = GARunStatus.COMPLETED
    mock_run.start_date = date(2026, 5, 4)
    mock_run.end_date = date(2026, 5, 10)
    mock_run.class_ids = [c1.class_id]
    mock_run.config = {"scheduling_mode": "fixed_slot"}
    mock_run.result_summary = {"total_sessions": 2, "conflict_count": 0}
    mock_run.solver_telemetry = {}

    p1 = MagicMock(spec=GAScheduleProposal)
    p1.id = uuid4()
    p1.ga_run_id = run_id
    p1.class_id = c1.class_id
    p1.teacher_id = t1.teacher_id
    p1.room_id = r1.room_id
    p1.session_date = date(2026, 5, 4)
    p1.time_slots = [1]
    p1.start_time = time(8, 0)
    p1.end_time = time(9, 30)
    p1.lesson_topic = "S1"
    p1.is_conflict = False
    p1.conflict_details = None

    p2 = MagicMock(spec=GAScheduleProposal)
    p2.id = uuid4()
    p2.ga_run_id = run_id
    p2.class_id = c1.class_id
    p2.teacher_id = t1.teacher_id
    p2.room_id = r1.room_id
    p2.session_date = date(2026, 5, 6)
    p2.time_slots = [2]
    p2.start_time = time(9, 45)
    p2.end_time = time(11, 15)
    p2.lesson_topic = "S2"
    p2.is_conflict = False
    p2.conflict_details = None

    cls_row = MagicMock()
    cls_row.name = c1.class_name
    teacher_row = MagicMock()
    teacher_row.first_name = "Native"
    teacher_row.last_name = "One"
    room_row = MagicMock()
    room_row.name = r1.name

    db = MagicMock()
    db.query.return_value.filter.return_value.first.side_effect = [
        mock_run,
        p2,
        cls_row,
        teacher_row,
        room_row,
    ]
    db.query.return_value.filter.return_value.order_by.return_value.all.return_value = [p1, p2]

    # Move p2 onto the EXACT same date/slot as p1 -> must trigger HC conflicts & update metrics
    from app.schemas.schedule.schedule_config import ScheduleOperatingConfig

    with (
        patch.object(
            ga_schedule_service,
            "_load_csop_inputs",
            return_value=(classes, rooms, teachers, op, cfg),
        ),
        patch(
            "app.services.schedule.ga_service.schedule_config_service.get_config",
            return_value=ScheduleOperatingConfig(version=1),
        ),
    ):
        resp = ga_schedule_service.patch_proposal(
            db,
            run_id,
            p2.id,
            ProposalPatchRequest(session_date=date(2026, 5, 4), time_slots=[1]),
        )

    assert resp.hard_violations > 0
    assert resp.conflict_count >= 1
    assert resp.proposal.is_conflict is True
    assert resp.proposal.start_time == time(8, 0)
    assert resp.proposal.end_time == time(9, 30)
    assert resp.penalty_breakdown is not None
    assert resp.room_metrics is not None
    assert "a_room" in resp.room_metrics
    assert db.commit.called
