"""Unit tests for Phase 3: [start_time, end_time) interval-overlap conflict checks,
room changeover buffer enforcement, free-form manual sessions, substitution checks,
apply_ga_proposal, and dynamic patch_proposal slot derivation.
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, time, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.core.exceptions import APIException
from app.models.ga_schedule import GARun, GARunStatus, GAScheduleProposal
from app.schemas.schedule.ga_schedule import ProposalPatchRequest
from app.schemas.schedule.schedule import SessionCreate
from app.schemas.schedule.schedule_config import (
    BreakWindowItem,
    PeriodDefinition,
    ScheduleOperatingConfig,
    SlotTemplateItem,
)
from app.services.academic.substitution_service import SubstitutionService
from app.services.schedule.ga_service import ga_schedule_service
from app.services.schedule.models import (
    ClassInput,
    OperatingHoursConfig,
    RoomInput,
    ScheduleConfig,
    TeacherInput,
    times_overlap,
)
from app.services.schedule.schedule_service import ScheduleService


def _make_schedule_service(room_buffer: int = 0):
    repos = {
        "class_repo": MagicMock(),
        "session_repo": MagicMock(),
        "room_repo": MagicMock(),
        "user_repo": MagicMock(),
    }
    repos["room_repo"].get.return_value = SimpleNamespace(
        id=uuid4(), name="P101", changeover_buffer_minutes=room_buffer
    )
    repos["user_repo"].get.return_value = SimpleNamespace(
        id=uuid4(), first_name="An", last_name="Nguyen"
    )
    repos["class_repo"].get.return_value = SimpleNamespace(
        id=uuid4(), name="IELTS-45", teacher_id=uuid4(), max_students=20
    )
    return ScheduleService(**repos), repos


def _db_returning_sessions(sessions):
    db = MagicMock()
    q = db.query.return_value
    q.filter.return_value = q
    q.all.return_value = sessions
    return db


class TestTimesOverlapHelper:
    def test_adjacent_partial_and_buffer(self):
        # Adjacent: 08:00-08:45 & 08:45-09:30
        assert times_overlap(time(8, 0), time(8, 45), time(8, 45), time(9, 30), buffer_minutes=0) is False
        assert times_overlap(time(8, 0), time(8, 45), time(8, 45), time(9, 30), buffer_minutes=15) is True
        # Satisfies 15m buffer
        assert times_overlap(time(8, 0), time(8, 45), time(9, 0), time(9, 45), buffer_minutes=15) is False
        # Partial overlap
        assert times_overlap(time(8, 0), time(8, 45), time(8, 30), time(10, 0), buffer_minutes=0) is True
        # Cross-slot overlap
        assert times_overlap(time(8, 30), time(10, 15), time(9, 45), time(11, 15), buffer_minutes=0) is True


class TestScheduleServiceIntervalConflicts:
    def test_teacher_adjacent_same_slot_no_conflict_but_overlap_empty_slots_conflicts(self):
        svc, _ = _make_schedule_service()
        tid = uuid4()
        d = date(2027, 1, 4)

        existing = SimpleNamespace(
            start_time=time(8, 0),
            end_time=time(8, 45),
            time_slots=[1],
        )
        db = _db_returning_sessions([existing])

        # Adjacent 08:45-09:30 shares slot [1] -> MUST NOT conflict
        assert (
            svc._check_teacher_conflict(
                db, tid, d, [1], start_time=time(8, 45), end_time=time(9, 30)
            )
            is False
        )
        # Overlapping 08:30-10:00 with empty time_slots -> MUST conflict
        assert (
            svc._check_teacher_conflict(
                db, tid, d, [], start_time=time(8, 30), end_time=time(10, 0)
            )
            is True
        )

    def test_room_changeover_buffer_enforced(self):
        svc, _ = _make_schedule_service(room_buffer=15)
        rid = uuid4()
        d = date(2027, 1, 4)
        existing = SimpleNamespace(
            start_time=time(8, 0),
            end_time=time(8, 45),
            time_slots=[1],
        )
        db = _db_returning_sessions([existing])

        # 08:45-09:30 violates 15m buffer -> conflict
        assert (
            svc._check_room_conflict(
                db, rid, d, [1], start_time=time(8, 45), end_time=time(9, 30)
            )
            is True
        )
        # 09:00-09:45 respects 15m buffer -> OK
        assert (
            svc._check_room_conflict(
                db, rid, d, [1], start_time=time(9, 0), end_time=time(9, 45)
            )
            is False
        )

    def test_session_create_validation_and_manual_freeform_derives_slots(self):
        cid, rid, tid = uuid4(), uuid4(), uuid4()
        with pytest.raises(ValidationError):
            SessionCreate(class_id=cid, session_date=date(2027, 1, 4))
        with pytest.raises(ValidationError):
            SessionCreate(class_id=cid, session_date=date(2027, 1, 4), start_time=time(8, 0))
        with pytest.raises(ValidationError):
            SessionCreate(
                class_id=cid,
                session_date=date(2027, 1, 4),
                start_time=time(10, 0),
                end_time=time(9, 0),
            )

        svc, repos = _make_schedule_service(room_buffer=0)
        repos["class_repo"].get.return_value = SimpleNamespace(
            id=cid, name="KIDS-FLEX", teacher_id=tid, max_students=15
        )
        repos["session_repo"].create.side_effect = lambda _db, obj_in: SimpleNamespace(
            id=uuid4(),
            created_at=datetime.now(timezone.utc),
            substitute_teacher_id=None,
            topic=None,
            notes=None,
            **obj_in,
        )
        db = _db_returning_sessions([])
        payload = SessionCreate(
            class_id=cid,
            session_date=date(2027, 1, 4),
            start_time=time(8, 30),
            end_time=time(10, 15),
            room_id=rid,
        )

        with (
            patch("app.services.schedule.schedule_service.schedule_apply_repository") as mock_repo,
            patch(
                "app.services.schedule.schedule_service.schedule_config_service.get_config",
                return_value=ScheduleOperatingConfig(version=1),
            ),
            patch.object(svc, "_send_session_notifications", new=AsyncMock()),
        ):
            mock_repo.get_capacity_map.return_value = {(cid, rid): (10, 20)}
            res = asyncio.run(svc.create_session_manual(db, payload))

        assert res.start_time == time(8, 30)
        assert res.end_time == time(10, 15)
        assert res.time_slots == [1, 2]


class TestSubstitutionIntervalConflicts:
    def test_substitution_detects_flexible_overlap_and_allows_adjacent_same_slot(self):
        sub_svc = SubstitutionService()
        sub_id = uuid4()

        # Flexible session with empty time_slots overlapping substitute's 09:00-10:30
        target_overlap = SimpleNamespace(
            id=uuid4(),
            session_date=date(2027, 1, 4),
            start_time=time(8, 30),
            end_time=time(10, 15),
            time_slots=[],
        )
        existing_sub = SimpleNamespace(
            start_time=time(9, 0),
            end_time=time(10, 30),
            time_slots=[1, 2],
        )
        db = _db_returning_sessions([existing_sub])
        with pytest.raises(APIException) as exc:
            sub_svc._check_substitute_conflict(db, sub_id, target_overlap)
        assert exc.value.status_code == 409
        assert exc.value.code == "TEACHER_SCHEDULE_CONFLICT"

        # Adjacent 08:00-08:45 vs 08:45-09:30 sharing slot [1] -> MUST NOT raise
        target_adj = SimpleNamespace(
            id=uuid4(),
            session_date=date(2027, 1, 4),
            start_time=time(8, 0),
            end_time=time(8, 45),
            time_slots=[1],
        )
        existing_adj = SimpleNamespace(
            start_time=time(8, 45),
            end_time=time(9, 30),
            time_slots=[1],
        )
        db_adj = _db_returning_sessions([existing_adj])
        sub_svc._check_substitute_conflict(db_adj, sub_id, target_adj)


class TestApplyAndPatchIntervalConflicts:
    def _base_run(self, run_id, c1_id, d):
        r = MagicMock(spec=GARun)
        r.id = run_id
        r.status = GARunStatus.COMPLETED
        r.start_date = d
        r.end_date = d
        r.class_ids = [c1_id]
        r.input_snapshot = None
        r.input_version = None
        r.hard_violations = 0
        r.result_summary = {"total_sessions": 2}
        r.config = {"scheduling_mode": "flexible"}
        return r

    def test_apply_allows_adjacent_same_slot_when_buffer_zero(self):
        run_id, c1, c2, t1, r1, r2 = uuid4(), uuid4(), uuid4(), uuid4(), uuid4(), uuid4()
        d = date(2027, 1, 4)
        mock_run = self._base_run(run_id, c1, d)
        p1 = SimpleNamespace(
            id=uuid4(), class_id=c1, teacher_id=t1, room_id=r1, session_date=d,
            start_time=time(8, 0), end_time=time(8, 45), time_slots=[1],
            lesson_topic="S1", is_conflict=False,
        )
        p2 = SimpleNamespace(
            id=uuid4(), class_id=c2, teacher_id=t1, room_id=r2, session_date=d,
            start_time=time(8, 45), end_time=time(9, 30), time_slots=[1],
            lesson_topic="S2", is_conflict=False,
        )
        db = MagicMock()
        with (
            patch("app.services.schedule.ga_service.schedule_apply_repository") as mock_repo,
            patch("app.services.schedule.ga_service.audit_service"),
            patch.object(ga_schedule_service, "_update_class_preferred_slots"),
            patch.object(ga_schedule_service, "_send_apply_notifications"),
        ):
            mock_repo.get_run_for_update.return_value = mock_run
            mock_repo.get_proposals.return_value = [p1, p2]
            mock_repo.get_capacity_map.return_value = {(c1, r1): (10, 20), (c2, r2): (10, 20)}
            mock_repo.get_room_buffers.return_value = {r1: 0, r2: 0}
            mock_repo.get_sessions_for_dates.return_value = []
            mock_repo.get_sessions_for_classes_in_range.return_value = []
            mock_repo.get_class_names.return_value = {c1: "A", c2: "B"}
            resp = ga_schedule_service.apply_ga_proposal(db, run_id)

        assert resp.success is True
        assert resp.created_count == 2

    def test_apply_rejects_room_buffer_violation_and_existing_empty_slot_overlap(self):
        run_id, c1, c2, t1, t2, r1 = uuid4(), uuid4(), uuid4(), uuid4(), uuid4(), uuid4()
        d = date(2027, 1, 4)
        mock_run = self._base_run(run_id, c1, d)

        # Case 1: two proposals in same room violate 15m buffer
        p1 = SimpleNamespace(
            id=uuid4(), class_id=c1, teacher_id=t1, room_id=r1, session_date=d,
            start_time=time(8, 0), end_time=time(8, 45), time_slots=[1],
            lesson_topic="S1", is_conflict=False,
        )
        p2 = SimpleNamespace(
            id=uuid4(), class_id=c2, teacher_id=t2, room_id=r1, session_date=d,
            start_time=time(8, 45), end_time=time(9, 30), time_slots=[1],
            lesson_topic="S2", is_conflict=False,
        )
        db = MagicMock()
        with patch("app.services.schedule.ga_service.schedule_apply_repository") as mock_repo:
            mock_repo.get_run_for_update.return_value = mock_run
            mock_repo.get_proposals.return_value = [p1, p2]
            mock_repo.get_capacity_map.return_value = {(c1, r1): (10, 20), (c2, r1): (10, 20)}
            mock_repo.get_room_buffers.return_value = {r1: 15}
            mock_repo.get_sessions_for_dates.return_value = []
            mock_repo.get_sessions_for_classes_in_range.return_value = []
            with pytest.raises(HTTPException) as exc1:
                ga_schedule_service.apply_ga_proposal(db, run_id)
            assert exc1.value.status_code == 409

        # Case 2: existing DB session with empty time_slots overlaps proposal
        mock_run.result_summary = {"total_sessions": 1}
        existing = SimpleNamespace(
            class_id=uuid4(), teacher_id=t1, substitute_teacher_id=None,
            room_id=uuid4(), session_date=d, status="scheduled",
            start_time=time(8, 30), end_time=time(10, 0), time_slots=[],
        )
        with patch("app.services.schedule.ga_service.schedule_apply_repository") as mock_repo:
            mock_repo.get_run_for_update.return_value = mock_run
            mock_repo.get_proposals.return_value = [p1]
            mock_repo.get_capacity_map.return_value = {(c1, r1): (10, 20)}
            mock_repo.get_room_buffers.return_value = {r1: 0}
            mock_repo.get_sessions_for_dates.return_value = [existing]
            with pytest.raises(HTTPException) as exc2:
                ga_schedule_service.apply_ga_proposal(db, run_id)
            assert exc2.value.status_code == 409

    def test_patch_proposal_derives_slots_and_uses_dynamic_slot_template(self):
        run_id, c1, r1, t1 = uuid4(), uuid4(), uuid4(), uuid4()
        d = date(2027, 1, 4)
        mock_run = MagicMock(spec=GARun)
        mock_run.id = run_id
        mock_run.status = GARunStatus.COMPLETED
        mock_run.start_date = d
        mock_run.end_date = d
        mock_run.class_ids = [c1]
        mock_run.config = {"scheduling_mode": "flexible"}
        mock_run.result_summary = {"total_sessions": 1, "conflict_count": 0}
        mock_run.solver_telemetry = {}

        prop = MagicMock(spec=GAScheduleProposal)
        prop.id = uuid4()
        prop.ga_run_id = run_id
        prop.class_id = c1
        prop.teacher_id = t1
        prop.room_id = r1
        prop.session_date = d
        prop.time_slots = [1]
        prop.start_time = time(8, 0)
        prop.end_time = time(9, 30)
        prop.lesson_topic = "S1"
        prop.is_conflict = False
        prop.conflict_details = None

        db = MagicMock()
        db.query.return_value.filter.return_value.first.side_effect = [
            mock_run,
            prop,
            SimpleNamespace(name="C1"),
            SimpleNamespace(first_name="A", last_name="B"),
            SimpleNamespace(name="R1"),
        ]
        db.query.return_value.filter.return_value.order_by.return_value.all.return_value = [prop]

        entities = (
            [ClassInput(class_id=c1, class_name="C1", eligible_teacher_ids=[t1], session_duration_minutes=105, sessions_per_week=1)],
            [RoomInput(room_id=r1, name="R1", capacity=25)],
            [TeacherInput(teacher_id=t1, name="A B")],
            OperatingHoursConfig(scheduling_mode="flexible"),
            ScheduleConfig(),
        )
        with (
            patch(
                "app.services.schedule.ga_service.schedule_config_service.get_config",
                return_value=ScheduleOperatingConfig(version=1),
            ),
            patch.object(ga_schedule_service, "_load_csop_inputs", return_value=entities),
        ):
            resp = ga_schedule_service.patch_proposal(
                db, run_id, prop.id,
                ProposalPatchRequest(start_time=time(8, 30), end_time=time(10, 15)),
            )

        assert resp.proposal.time_slots == [1, 2]
        assert prop.time_slots == [1, 2]

        # Dynamic slot 7 accepted when defined in center config
        cfg_with_slot7 = ScheduleOperatingConfig(
            version=2,
            open_time="08:00",
            close_time="22:00",
            grid_step_minutes=15,
            break_windows=[BreakWindowItem(start="11:30", end="13:00", label="Nghỉ trưa")],
            periods=[
                PeriodDefinition(key="morning", label="Sáng", start="08:00", end="12:00"),
                PeriodDefinition(key="evening", label="Tối", start="17:30", end="22:00"),
            ],
            slot_template=[
                SlotTemplateItem(slot_number=7, start_time="20:00", end_time="21:30", label="Ca 7", period="evening"),
            ],
        )
        db2 = MagicMock()
        db2.query.return_value.filter.return_value.first.side_effect = [
            mock_run,
            prop,
            SimpleNamespace(name="C1"),
            SimpleNamespace(first_name="A", last_name="B"),
            SimpleNamespace(name="R1"),
        ]
        db2.query.return_value.filter.return_value.order_by.return_value.all.return_value = [prop]
        with (
            patch(
                "app.services.schedule.ga_service.schedule_config_service.get_config",
                return_value=cfg_with_slot7,
            ),
            patch.object(ga_schedule_service, "_load_csop_inputs", return_value=entities),
        ):
            resp7 = ga_schedule_service.patch_proposal(
                db2, run_id, prop.id, ProposalPatchRequest(time_slots=[7])
            )
        assert resp7.proposal.start_time == time(20, 0)
        assert resp7.proposal.end_time == time(21, 30)
