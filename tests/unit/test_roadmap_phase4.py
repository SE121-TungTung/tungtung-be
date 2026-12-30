"""Unit tests for Cluster B Phase 4: Curriculum-centric DB Roadmap,
event-driven rule engine, 10-minute AI debounce, 6-signal explainability,
daily 00:05 worker, and idempotent 4-template seeder.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

from app.core.exceptions import APIException
from app.models.roadmap import RoadmapTemplate, RoadmapTemplateUnit, StudentRoadmap, StudentRoadmapUnit
from app.services.roadmap.roadmap_seeder import TEMPLATE_SPECS, seed_roadmap_templates
from app.services.roadmap.roadmap_service import (
    AI_DEBOUNCE_SECONDS,
    RoadmapService,
    _compute_estimated_weeks,
    _round_half_band,
)


def _make_template(code: str, bmin: float, bmax: float, target: float):
    return SimpleNamespace(
        id=uuid4(),
        code=code,
        title=f"Template {code}",
        description="desc",
        band_min=bmin,
        band_max=bmax,
        target_band=target,
        estimated_weeks=10,
        is_active=True,
    )


def _make_tpl_unit(template_id, stage: int, order: int, title: str, is_cp: bool = False, act: str = "practice_test"):
    return SimpleNamespace(
        id=uuid4(),
        template_id=template_id,
        stage_number=stage,
        stage_title=f"Chặng {stage}",
        unit_order=order,
        title=title,
        description="desc",
        skill="reading",
        activity_type=act,
        estimated_minutes=20,
        target_action_url="/student/tests",
        resource_ref_id=None,
        is_checkpoint=is_cp,
    )


def _make_unit(roadmap_id, stage: int, order: int, status: str = "locked", is_cp: bool = False, act: str = "practice_test"):
    return SimpleNamespace(
        id=uuid4(),
        roadmap_id=roadmap_id,
        template_unit_id=uuid4(),
        stage_number=stage,
        stage_title=f"Chặng {stage}",
        unit_order=order,
        title=f"Unit {order}",
        description="desc",
        skill="reading",
        activity_type=act,
        estimated_minutes=20,
        action_url="/student/tests",
        resource_ref_id=None,
        is_checkpoint=is_cp,
        status=status,
        completed_at=None,
        evidence=None,
    )


def test_helpers_round_and_estimated_weeks():
    assert _round_half_band(5.74) == 5.5
    assert _round_half_band(5.76) == 6.0
    assert _round_half_band(12.0) == 9.0
    assert _round_half_band(-1.0) == 0.0

    today = date(2026, 12, 29)
    assert _compute_estimated_weeks(5.0, 6.5, 45, today + timedelta(days=30), today) == 5
    assert _compute_estimated_weeks(5.0, 6.5, 45, None, today) == 12
    assert _compute_estimated_weeks(5.0, 6.5, 90, None, today) < 12


def test_select_template_for_band_ranges():
    svc = RoadmapService()
    db = MagicMock()
    t1 = _make_template("band_35_45", 0.0, 4.5, 4.5)
    t2 = _make_template("band_45_55", 4.5, 5.5, 5.5)
    t3 = _make_template("band_55_65", 5.5, 6.5, 6.5)
    t4 = _make_template("band_65_75", 6.5, 9.0, 7.5)

    with patch("app.services.roadmap.roadmap_service.roadmap_repo") as repo_mock:
        repo_mock.list_active_templates.return_value = [t1, t2, t3, t4]
        assert svc.select_template_for_band(db, 4.0, 5.0).code == "band_35_45"
        assert svc.select_template_for_band(db, 5.0, 6.0).code == "band_45_55"
        assert svc.select_template_for_band(db, 6.0, 6.5).code == "band_55_65"
        assert svc.select_template_for_band(db, 7.0, 8.0).code == "band_65_75"
        assert svc.select_template_for_band(db, 9.0, 9.0).code == "band_65_75"


def test_seeder_is_idempotent_with_4_templates_40_units():
    assert len(TEMPLATE_SPECS) == 4
    total_units_spec = sum(len(units) for sp in TEMPLATE_SPECS for _, _, units in sp["stages"])
    assert total_units_spec == 40

    db = MagicMock()
    tpl_query = MagicMock()
    tpl_query.filter.return_value = tpl_query
    tpl_query.first.return_value = None
    tpl_query.all.return_value = []

    def query_side(model):
        return tpl_query

    db.query.side_effect = query_side
    with patch("app.services.roadmap.roadmap_seeder._lookup_live_resources", return_value=(uuid4(), uuid4())):
        res = seed_roadmap_templates(db)
        assert res["created_templates"] == 4
        assert res["created_units"] == 40


def test_build_today_4_step_session_and_6_signals():
    svc = RoadmapService()
    rm = SimpleNamespace(weakest_skill="listening", current_band=5.5, target_band=6.5)
    units = [_make_unit(uuid4(), 1, 1, status="available")]
    signals = {
        "exam_scores": {"latest_band": 5.5, "attempt_count": 2},
        "pronunciation": {"avg_score": 76.0, "practice_count": 3},
        "flashcards": {"due_today": 8, "requeue_count": 2, "avg_stability": 5.2},
        "adaptive_quiz": {"estimated_band": 5.5, "theta": -0.1, "skill_area": "listening"},
        "attendance": {"attendance_rate": 90.0, "current_streak": 6},
        "mistakes": {"unresolved_count": 5, "top_skill": "reading"},
    }
    steps = svc.build_today_4_step_session(rm, units, signals)
    assert len(steps) == 4
    assert "8" in steps[0]["title"]
    assert "5" in steps[1]["title"]
    assert steps[2]["signal_source"] == "adaptive_quiz"
    assert "76/100" in steps[3]["reason_vi"]

    # Safe fallback collect_6_signals on empty/mocked DB
    db = MagicMock()
    q = MagicMock()
    q.filter.return_value = q
    q.order_by.return_value = q
    q.group_by.return_value = q
    q.limit.return_value = q
    q.all.return_value = []
    q.first.return_value = None
    q.scalar.return_value = 0
    db.query.return_value = q
    collected = svc.collect_6_signals(db, uuid4())
    assert set(collected.keys()) == {
        "exam_scores",
        "pronunciation",
        "flashcards",
        "adaptive_quiz",
        "attendance",
        "mistakes",
    }


def test_get_or_create_student_roadmap_initializes_once():
    svc = RoadmapService()
    db = MagicMock()
    student_id = uuid4()
    tpl = _make_template("band_45_55", 4.5, 5.5, 5.5)
    tpl_units = [
        _make_tpl_unit(tpl.id, 1, 1, "U1", is_cp=False, act="flashcard"),
        _make_tpl_unit(tpl.id, 1, 2, "U2", is_cp=True, act="cat_checkpoint"),
        _make_tpl_unit(tpl.id, 2, 3, "U3", is_cp=False, act="practice_test"),
    ]
    created_holder = {}

    def fake_create(_db, rm):
        rm.id = uuid4()
        created_holder["rm"] = rm
        return rm

    with (
        patch("app.services.roadmap.roadmap_service.roadmap_repo") as repo_mock,
        patch.object(svc, "collect_6_signals", return_value={"adaptive_quiz": {"estimated_band": 5.0}, "flashcards": {"due_today": 3}, "mistakes": {"unresolved_count": 2, "top_skill": "reading"}, "pronunciation": {}, "exam_scores": {}, "attendance": {}}),
        patch.object(svc, "select_template_for_band", return_value=tpl),
    ):
        repo_mock.get_student_roadmap.return_value = None
        repo_mock.create_student_roadmap.side_effect = fake_create
        repo_mock.get_template_units.return_value = tpl_units
        repo_mock.list_recent_events.return_value = []

        rm, units, _ = svc.get_or_create_student_roadmap(db, student_id)
        assert rm.current_band == 5.0
        assert len(units) == 3
        assert units[0].status == "available"
        assert units[2].status == "locked"
        assert len(rm.today_session_steps) == 4
        repo_mock.create_event.assert_called_once()


def test_record_learning_event_unlocks_stage_and_debounces_ai():
    svc = RoadmapService()
    db = MagicMock()
    student_id = uuid4()
    now_vn = datetime(2026, 12, 29, 14, 30, tzinfo=timezone(timedelta(hours=7)))
    rm = SimpleNamespace(
        id=uuid4(),
        student_id=student_id,
        template_id=uuid4(),
        current_band=5.0,
        target_band=6.5,
        weakest_skill="reading",
        expected_exam_date=None,
        daily_study_minutes=45,
        estimated_weeks=12,
        current_stage=1,
        completion_pct=0.0,
        ai_narrative="old",
        ai_narrative_updated_at=now_vn.astimezone(timezone.utc) - timedelta(seconds=AI_DEBOUNCE_SECONDS + 30),
        today_session_date=now_vn.date(),
        today_session_steps=[
            {"id": "step-flashcard", "activity_type": "flashcard", "completed": False},
            {"id": "step-unit", "activity_type": "cat_checkpoint", "completed": False},
        ],
        signals_snapshot={},
        last_event_at=None,
    )
    units = [
        _make_unit(rm.id, 1, 1, status="available", is_cp=True, act="cat_checkpoint"),
        _make_unit(rm.id, 2, 2, status="locked", is_cp=False, act="practice_test"),
    ]
    recorded_events = []

    with (
        patch.object(svc, "get_or_create_student_roadmap", return_value=(rm, units, [])),
        patch.object(svc, "select_template_for_band", return_value=_make_template("band_55_65", 5.5, 6.5, 6.5)),
        patch.object(svc, "collect_6_signals", return_value={"flashcards": {"due_today": 1}, "mistakes": {"unresolved_count": 0}}),
        patch("app.services.roadmap.roadmap_service.roadmap_repo") as repo_mock,
    ):
        repo_mock.create_event.side_effect = lambda _db, ev: recorded_events.append(ev)

        # Significant jump (+0.5) past debounce -> triggers AI narrative + unlocks Stage 2
        svc.record_learning_event(db, student_id, "cat_checkpoint", {"estimated_band": 5.5}, now_vn=now_vn)
        assert units[0].status == "completed"
        assert units[1].status == "available"
        assert recorded_events[-1].triggered_ai is True
        assert "Chặng 2" in recorded_events[-1].summary_vi

        # Second significant jump 60s later -> debounced (triggered_ai False)
        svc.record_learning_event(
            db,
            student_id,
            "cat_checkpoint",
            {"estimated_band": 6.0},
            now_vn=now_vn + timedelta(seconds=60),
        )
        assert recorded_events[-1].triggered_ai is False

        # Flashcard event auto-checks daily step
        svc.record_learning_event(db, student_id, "flashcard_completed", {}, now_vn=now_vn + timedelta(seconds=120))
        assert rm.today_session_steps[0]["completed"] is True


def test_complete_step_unit_goal_and_daily_worker():
    svc = RoadmapService()
    db = MagicMock()
    student_id = uuid4()
    rm = SimpleNamespace(
        id=uuid4(),
        student_id=student_id,
        template_id=uuid4(),
        current_band=5.5,
        target_band=6.5,
        weakest_skill="reading",
        expected_exam_date=None,
        daily_study_minutes=45,
        estimated_weeks=8,
        current_stage=1,
        completion_pct=0.0,
        ai_narrative="",
        ai_narrative_updated_at=None,
        today_session_date=date(2026, 12, 28),
        today_session_steps=[{"id": "step-flashcard", "title": "Ôn thẻ", "completed": False}],
        signals_snapshot={},
        last_event_at=None,
    )
    u1 = _make_unit(rm.id, 1, 1, status="available", is_cp=True)
    u2 = _make_unit(rm.id, 2, 2, status="locked", is_cp=False)

    with (
        patch.object(svc, "get_or_create_student_roadmap", return_value=(rm, [u1, u2], [])),
        patch.object(svc, "collect_6_signals", return_value={"flashcards": {"due_today": 2}, "mistakes": {"unresolved_count": 1}}),
        patch("app.services.roadmap.roadmap_service.roadmap_repo") as repo_mock,
    ):
        with pytest.raises(APIException):
            svc.complete_daily_step(db, student_id, "missing")
        svc.complete_daily_step(db, student_id, "step-flashcard")
        assert rm.today_session_steps[0]["completed"] is True

        repo_mock.get_unit_by_id_and_roadmap.return_value = u2
        with pytest.raises(APIException):
            svc.complete_unit(db, student_id, u2.id)

        repo_mock.get_unit_by_id_and_roadmap.return_value = u1
        svc.complete_unit(db, student_id, u1.id)
        assert u1.status == "completed"
        assert u2.status == "available"

        repo_mock.list_stale_daily_roadmaps.return_value = [rm]
        repo_mock.get_roadmap_units.return_value = [u1, u2]
        # Before 00:05 skips
        assert svc.refresh_daily_sessions_for_active_roadmaps(
            db, now_vn=datetime(2026, 12, 29, 0, 2, tzinfo=timezone(timedelta(hours=7)))
        )["refreshed_count"] == 0
        # After 00:05 refreshes stale roadmap
        assert svc.refresh_daily_sessions_for_active_roadmaps(
            db, now_vn=datetime(2026, 12, 29, 0, 10, tzinfo=timezone(timedelta(hours=7)))
        )["refreshed_count"] == 1

        # Update goal triggers goal_updated event
        svc.update_goal(db, student_id, target_band=7.0, daily_study_minutes=60)
        assert rm.target_band == 7.0
        assert rm.daily_study_minutes == 60
