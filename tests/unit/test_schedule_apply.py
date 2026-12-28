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
