"""Unit coverage for the atomic GA/CP-SAT proposal approval flow."""

from datetime import date, time
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.models.ga_schedule import GARunStatus
from app.services.schedule import ga_service as ga_service_module


class FakeDatabase:
    def __init__(self):
        self.added = []
        self.committed = False
        self.rolled_back = False

    def add(self, value):
        self.added.append(value)

    def flush(self):
        pass

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True


def _proposal(*, teacher_id=None, room_id=None, slots=None):
    return SimpleNamespace(
        id=uuid4(),
        class_id=uuid4(),
        teacher_id=teacher_id or uuid4(),
        room_id=room_id or uuid4(),
        session_date=date(2026, 10, 26),
        time_slots=slots or [1, 2],
        start_time=time(8, 0),
        end_time=time(11, 15),
        lesson_topic="Lesson",
        is_conflict=False,
    )


def _setup_apply(monkeypatch, proposals, existing_sessions=()):
    db = FakeDatabase()
    run = SimpleNamespace(
        status=GARunStatus.COMPLETED,
        hard_violations=0,
        result_summary={"total_sessions": len(proposals)},
    )
    repository = ga_service_module.schedule_apply_repository
    monkeypatch.setattr(repository, "get_run_for_update", lambda *_: run)
    monkeypatch.setattr(repository, "get_proposals", lambda *_: proposals)
    monkeypatch.setattr(repository, "lock_resources", lambda *_: None)
    monkeypatch.setattr(
        repository,
        "get_capacity_map",
        lambda _db, _class_ids, _room_ids: {
            (proposal.class_id, proposal.room_id): (20, 30)
            for proposal in proposals
        },
    )
    monkeypatch.setattr(repository, "get_sessions_for_dates", lambda *_: list(existing_sessions))
    monkeypatch.setattr(ga_service_module.ga_schedule_service, "_update_class_preferred_slots", lambda *_: None)
    monkeypatch.setattr(ga_service_module.ga_schedule_service, "_send_apply_notifications", lambda *_: None)
    return db


def test_apply_creates_every_proposal_in_one_commit(monkeypatch):
    proposals = [_proposal(), _proposal(slots=[3, 4])]
    db = _setup_apply(monkeypatch, proposals)

    result = ga_service_module.ga_schedule_service.apply_ga_proposal(db, uuid4())

    assert result.created_count == len(proposals)
    assert result.skipped_count == 0
    assert len(db.added) == len(proposals)
    assert db.committed is True
    assert db.rolled_back is False


def test_apply_rolls_back_when_current_session_conflicts(monkeypatch):
    proposal = _proposal()
    existing = SimpleNamespace(
        status="scheduled",
        class_id=uuid4(),
        teacher_id=proposal.teacher_id,
        room_id=uuid4(),
        time_slots=[2],
        session_date=proposal.session_date,
    )
    db = _setup_apply(monkeypatch, [proposal], [existing])

    with pytest.raises(HTTPException) as exc_info:
        ga_service_module.ga_schedule_service.apply_ga_proposal(db, uuid4())

    assert exc_info.value.status_code == 409
    assert db.added == []
    assert db.committed is False
    assert db.rolled_back is True


def test_apply_rejects_overlapping_proposals_for_same_teacher(monkeypatch):
    teacher_id = uuid4()
    proposals = [_proposal(teacher_id=teacher_id, slots=[1, 2]), _proposal(teacher_id=teacher_id, slots=[2, 3])]
    db = _setup_apply(monkeypatch, proposals)

    with pytest.raises(HTTPException) as exc_info:
        ga_service_module.ga_schedule_service.apply_ga_proposal(db, uuid4())

    assert exc_info.value.status_code == 409
    assert db.added == []
    assert db.committed is False
    assert db.rolled_back is True


def test_apply_blocks_when_target_class_already_has_session_in_window(monkeypatch):
    """If Class A already has Mon+Tue sessions in the window, block applying Fri+Sat sessions."""
    proposal = _proposal()
    db = FakeDatabase()
    run = SimpleNamespace(
        status=GARunStatus.COMPLETED,
        hard_violations=0,
        start_date=date(2026, 10, 26),
        end_date=date(2026, 11, 1),
        result_summary={"total_sessions": 1},
    )
    repository = ga_service_module.schedule_apply_repository
    monkeypatch.setattr(repository, "get_run_for_update", lambda *_: run)
    monkeypatch.setattr(repository, "get_proposals", lambda *_: [proposal])
    monkeypatch.setattr(repository, "lock_resources", lambda *_: None)
    monkeypatch.setattr(
        repository,
        "get_sessions_for_classes_in_range",
        lambda *_args, **_kwargs: [
            SimpleNamespace(
                class_id=proposal.class_id,
                session_date=date(2026, 10, 27),
                status="scheduled",
            )
        ],
    )
    monkeypatch.setattr(
        repository,
        "get_class_names",
        lambda *_args, **_kwargs: {proposal.class_id: "IELTS Intensive A"},
    )

    with pytest.raises(HTTPException) as exc_info:
        ga_service_module.ga_schedule_service.apply_ga_proposal(db, uuid4())

    assert exc_info.value.status_code == 409
    assert "IELTS Intensive A" in str(exc_info.value.detail)
    assert db.added == []
    assert db.committed is False
    assert db.rolled_back is True


def test_compute_run_overlap_conflict_detects_applied_run_and_sessions():
    class_a = uuid4()
    applied_run = SimpleNamespace(
        id=uuid4(),
        status=GARunStatus.APPLIED,
        start_date=date(2026, 10, 26),
        end_date=date(2026, 11, 8),
        class_ids=[str(class_a)],
    )
    candidate_run = SimpleNamespace(
        id=uuid4(),
        status=GARunStatus.COMPLETED,
        hard_violations=0,
        start_date=date(2026, 11, 2),
        end_date=date(2026, 11, 15),
        class_ids=[str(class_a)],
    )
    existing_session = SimpleNamespace(
        class_id=class_a,
        session_date=date(2026, 11, 4),
        status="scheduled",
    )

    info = ga_service_module.ga_schedule_service._compute_run_overlap_conflict(
        candidate_run,
        [applied_run],
        [existing_session],
        {class_a: "IELTS K27"},
    )

    assert info is not None
    assert info.has_overlap is True
    assert info.conflicting_run_id == applied_run.id
    assert info.existing_session_count == 1
    assert info.conflicting_classes == ["IELTS K27"]


def test_compute_run_overlap_conflict_none_for_disjoint_range():
    class_a = uuid4()
    applied_run = SimpleNamespace(
        id=uuid4(),
        status=GARunStatus.APPLIED,
        start_date=date(2026, 10, 26),
        end_date=date(2026, 11, 8),
        class_ids=[str(class_a)],
    )
    candidate_run = SimpleNamespace(
        id=uuid4(),
        status=GARunStatus.COMPLETED,
        hard_violations=0,
        start_date=date(2026, 11, 9),
        end_date=date(2026, 11, 22),
        class_ids=[str(class_a)],
    )

    info = ga_service_module.ga_schedule_service._compute_run_overlap_conflict(
        candidate_run,
        [applied_run],
        [],
        {class_a: "IELTS K27"},
    )

    assert info is None


def test_weight_validation_rejects_excessive_values():
    from pydantic import ValidationError
    from app.schemas.schedule.ga_schedule import GAScheduleRequest

    with pytest.raises(ValidationError):
        GAScheduleRequest(
            start_date=date(2026, 11, 2),
            end_date=date(2026, 11, 15),
            w_consec=100.0,
        )

    valid_req = GAScheduleRequest(
        start_date=date(2026, 11, 2),
        end_date=date(2026, 11, 15),
        w_consec=20.0,
    )
    assert valid_req.w_consec == 20.0


def test_preflight_returns_structured_issues_for_hc9_and_overlap(monkeypatch):
    from app.services.schedule.models import ClassInput, OperatingHoursConfig, RoomInput, ScheduleConfig, TeacherInput
    from app.schemas.schedule.ga_schedule import SchedulePreflightRequest

    cls_id = uuid4()
    teacher_id = uuid4()
    room_id = uuid4()

    csop_classes = [
        ClassInput(
            class_id=cls_id,
            class_name="IELTS Intensive K27-01",
            eligible_teacher_ids=[teacher_id],
            default_teacher_id=teacher_id,
            preferred_room_id=room_id,
            current_students=12,
            max_students=20,
            sessions_per_week=2,
            session_duration_minutes=90,
            teacher_quota={"native": {"min": 2, "max": 2}, "local": {"min": 2, "max": 2}},
        )
    ]
    csop_rooms = [RoomInput(room_id=room_id, name="R101", capacity=25)]
    csop_teachers = [TeacherInput(teacher_id=teacher_id, name="GV Viet", teacher_type="local")]
    op_hours = OperatingHoursConfig(
        open_minute=480,
        close_minute=1290,
        break_windows=[],
        grid_step_minutes=15,
        scheduling_mode="fixed_slot",
        fixed_slots={1: (480, 570), 2: (585, 675)},
    )
    sched_cfg = ScheduleConfig()

    monkeypatch.setattr(
        ga_service_module.ga_schedule_service,
        "_load_csop_inputs",
        lambda *_args, **_kwargs: (csop_classes, csop_rooms, csop_teachers, op_hours, sched_cfg),
    )
    monkeypatch.setattr(
        ga_service_module.CPSATScheduleSolver,
        "from_csop",
        lambda *_args, **_kwargs: SimpleNamespace(probe_model_size=lambda: {"vars": 10}),
    )

    class _FakeQuery:
        def filter(self, *_args, **_kwargs):
            return self
        def order_by(self, *_args, **_kwargs):
            return self
        def all(self):
            return [SimpleNamespace(class_id=cls_id, session_date=date(2026, 11, 3), status="scheduled")]

    class _QueryDB:
        def query(self, *_args, **_kwargs):
            return _FakeQuery()

    res = ga_service_module.ga_schedule_service.preflight_schedule(
        _QueryDB(),
        SchedulePreflightRequest(start_date=date(2026, 11, 2), end_date=date(2026, 11, 15)),
    )

    assert res.valid is False
    codes = {issue.code for issue in res.issues}
    assert "EXISTING_SESSIONS_OVERLAP" in codes
    assert "HC9_QUOTA" in codes
    hc9_issue = next(i for i in res.issues if i.code == "HC9_QUOTA")
    assert hc9_issue.class_id == cls_id
    assert hc9_issue.action_type == "edit_class"


def test_runs_summary_and_status_filter(monkeypatch):
    class_a = uuid4()
    runs = [
        SimpleNamespace(
            id=uuid4(), status=GARunStatus.PENDING, hard_violations=None,
            start_date=date(2026, 11, 1), end_date=date(2026, 11, 7),
            class_ids=[str(class_a)], created_at="2026-11-01T00:00:00Z",
        ),
        SimpleNamespace(
            id=uuid4(), status=GARunStatus.APPLIED, hard_violations=0,
            start_date=date(2026, 11, 1), end_date=date(2026, 11, 7),
            class_ids=[str(class_a)], created_at="2026-11-01T00:00:00Z",
        ),
        SimpleNamespace(
            id=uuid4(), status=GARunStatus.FAILED, hard_violations=None,
            start_date=date(2026, 11, 1), end_date=date(2026, 11, 7),
            class_ids=[str(class_a)], created_at="2026-11-01T00:00:00Z",
        ),
        SimpleNamespace(
            id=uuid4(), status=GARunStatus.COMPLETED, hard_violations=0,
            start_date=date(2026, 11, 1), end_date=date(2026, 11, 7),
            class_ids=[str(class_a)], created_at="2026-11-01T00:00:00Z",
        ),
        SimpleNamespace(
            id=uuid4(), status=GARunStatus.COMPLETED, hard_violations=0,
            start_date=date(2026, 11, 8), end_date=date(2026, 11, 14),
            class_ids=[str(class_a)], created_at="2026-11-01T00:00:00Z",
        ),
    ]

    class _RunQuery:
        def filter(self, *_args, **_kwargs):
            return self
        def all(self):
            return runs

    class _RunDB:
        def query(self, *_args, **_kwargs):
            return _RunQuery()

    monkeypatch.setattr(
        ga_service_module.ga_schedule_service,
        "_build_overlap_map_for_runs",
        lambda _db, _runs: {
            runs[3].id: ga_service_module.ScheduleOverlapInfo(has_overlap=True, reason="Overlap"),
            runs[4].id: None,
        },
    )

    summary = ga_service_module.ga_schedule_service.get_runs_summary(_RunDB())
    assert summary.total == 5
    assert summary.running == 1
    assert summary.applied == 1
    assert summary.failed == 1
    assert summary.superseded == 1
    assert summary.ready == 1
