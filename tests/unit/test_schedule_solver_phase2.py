"""Unit tests for Phase 2: Dynamic schedule config, class duration inheritance,
Q2a pre-flight blocking, free-form time-range unavailability across all 3 engines,
and mixed-duration flexible solving.
"""

from __future__ import annotations

from datetime import date, time
from unittest.mock import MagicMock, patch
from uuid import uuid4

from app.models.academic import Class, Course, Room, RoomStatus, RoomType
from app.models.ga_schedule import TeacherUnavailability
from app.models.session_attendance import ClassSession
from app.models.user import User
from app.schemas.schedule.ga_schedule import (
    GAClassUnavailability,
    GAScheduleRequest,
    SchedulePreflightRequest,
)
from app.schemas.schedule.schedule_config import (
    BreakWindowItem,
    PeriodDefinition,
    ScheduleOperatingConfig,
    SlotTemplateItem,
)
from app.services.schedule.ai_prompts import get_system_prompt
from app.services.schedule.cp_sat_solver import CPSATScheduleSolver
from app.services.schedule.evaluator import validate_hard_constraints
from app.services.schedule.ga_csop import run_ga_csop
from app.services.schedule.ga_service import ga_schedule_service
from app.services.schedule.models import (
    ClassInput,
    OperatingHoursConfig,
    RoomInput,
    ScheduleConfig,
    SessionAssignment,
    TeacherInput,
    UnavailabilityWindow,
    parse_unavailability_windows,
)


def _mock_db_for_csop(classes, courses, rooms, teachers, unavails=None):
    unavails = unavails or []

    def fake_query(model):
        q = MagicMock()
        if model is Class:
            q.filter.return_value.all.return_value = classes
            q.filter.return_value.filter.return_value.all.return_value = classes
            q.filter.return_value.order_by.return_value.all.return_value = classes
            q.filter.return_value.filter.return_value.order_by.return_value.all.return_value = classes
        elif model is Course:
            q.filter.return_value.all.return_value = courses
        elif model is Room:
            q.filter.return_value.all.return_value = rooms
            q.filter.return_value.order_by.return_value.all.return_value = rooms
        elif model is TeacherUnavailability:
            q.filter.return_value.all.return_value = unavails
        elif model is User:
            q.filter.return_value.all.return_value = teachers
        elif model is ClassSession:
            q.filter.return_value.all.return_value = []
            q.filter.return_value.filter.return_value.all.return_value = []
        return q

    db = MagicMock()
    db.query.side_effect = fake_query
    return db


def _make_entities(cls_dur=None, course_dur=120, cls_name="IELTS-120", unavail_slots=None):
    cid = uuid4()
    coid = uuid4()
    tid = uuid4()
    rid = uuid4()

    cls = MagicMock(spec=Class)
    cls.id = cid
    cls.name = cls_name
    cls.course_id = coid
    cls.teacher_id = tid
    cls.room_id = rid
    cls.current_students = 12
    cls.max_students = 20
    cls.sessions_per_week = 2
    cls.session_duration_minutes = cls_dur
    cls.preferred_slots = []
    cls.unavailable_slots = unavail_slots or []
    cls.eligible_teacher_ids = [tid]
    cls.weekly_pattern = None
    cls.enforce_same_start_time = False
    cls.shared_student_group_id = None

    course = MagicMock(spec=Course)
    course.id = coid
    course.session_duration_minutes = course_dur
    course.required_room_type = None
    course.required_equipment = []
    course.teacher_quota = {}

    room = MagicMock(spec=Room)
    room.id = rid
    room.name = "Room 101"
    room.capacity = 25
    room.room_type = RoomType.CLASSROOM
    room.equipment = []
    room.changeover_buffer_minutes = 0
    room.status = RoomStatus.AVAILABLE
    room.unavailable_slots = []

    teacher = MagicMock(spec=User)
    teacher.id = tid
    teacher.first_name = "An"
    teacher.last_name = "Nguyen"
    teacher.teacher_type = "local"
    teacher.contract_type = "full_time"
    teacher.scheduling_profile = {}

    return cls, course, room, teacher


def _custom_config(version=2, grid_step=15, slot_dur=120):
    slots = [
        SlotTemplateItem(
            slot_number=1,
            start_time="07:30",
            end_time="09:30" if slot_dur == 120 else "09:00",
            label="Ca 1",
            period="morning",
        ),
        SlotTemplateItem(
            slot_number=2,
            start_time="10:00",
            end_time="12:00" if slot_dur == 120 else "11:30",
            label="Ca 2",
            period="morning",
        ),
        SlotTemplateItem(
            slot_number=3,
            start_time="13:30",
            end_time="15:30" if slot_dur == 120 else "15:00",
            label="Ca 3",
            period="afternoon",
        ),
    ]
    return ScheduleOperatingConfig(
        version=version,
        open_time="07:30",
        close_time="20:00",
        grid_step_minutes=grid_step,
        break_windows=[BreakWindowItem(start="12:00", end="13:30", label="Nghỉ trưa")],
        periods=[
            PeriodDefinition(key="morning", label="Sáng", start="07:30", end="12:00"),
            PeriodDefinition(key="afternoon", label="Chiều", start="13:30", end="20:00"),
        ],
        slot_template=slots,
    )


class TestDurationInheritanceAndDynamicConfig:
    def test_inherits_course_duration_without_forced_90m_override(self):
        cls, course, room, teacher = _make_entities(cls_dur=None, course_dur=120)
        db = _mock_db_for_csop([cls], [course], [room], [teacher])
        default_cfg = ScheduleOperatingConfig(version=1)
        req = GAScheduleRequest(
            start_date=date(2027, 1, 4),
            end_date=date(2027, 1, 10),
            scheduling_mode="fixed_slot",
        )
        with patch(
            "app.services.schedule.ga_service.schedule_config_service.get_config",
            return_value=default_cfg,
        ):
            csop_classes, _, _, op_hours, _ = ga_schedule_service._load_csop_inputs(db, req)

        assert csop_classes[0].session_duration_minutes == 120
        assert op_hours.scheduling_mode == "fixed_slot"

    def test_class_duration_overrides_course_duration(self):
        cls, course, room, teacher = _make_entities(cls_dur=105, course_dur=90)
        db = _mock_db_for_csop([cls], [course], [room], [teacher])
        default_cfg = ScheduleOperatingConfig(version=1)
        req = GAScheduleRequest(
            start_date=date(2027, 1, 4),
            end_date=date(2027, 1, 10),
            scheduling_mode="flexible",
        )
        with patch(
            "app.services.schedule.ga_service.schedule_config_service.get_config",
            return_value=default_cfg,
        ):
            csop_classes, _, _, _, _ = ga_schedule_service._load_csop_inputs(db, req)

        assert csop_classes[0].session_duration_minutes == 105

    def test_custom_schedule_config_flows_into_op_hours(self):
        cls, course, room, teacher = _make_entities(cls_dur=None, course_dur=120)
        db = _mock_db_for_csop([cls], [course], [room], [teacher])
        custom_cfg = _custom_config(version=4, grid_step=30, slot_dur=120)
        req = GAScheduleRequest(
            start_date=date(2027, 1, 4),
            end_date=date(2027, 1, 10),
            scheduling_mode="fixed_slot",
        )
        with patch(
            "app.services.schedule.ga_service.schedule_config_service.get_config",
            return_value=custom_cfg,
        ):
            _, _, _, op_hours, _ = ga_schedule_service._load_csop_inputs(db, req)

        assert op_hours.open_minute == 7 * 60 + 30
        assert op_hours.close_minute == 20 * 60
        assert op_hours.break_windows == [(12 * 60, 13 * 60 + 30)]
        assert op_hours.grid_step_minutes == 30
        assert op_hours.fixed_slots[1] == (7 * 60 + 30, 9 * 60 + 30)
        assert op_hours.period_ranges["afternoon"] == (13 * 60 + 30, 20 * 60)

    def test_snapshot_and_diff_detect_config_version_change(self):
        cls, course, room, teacher = _make_entities(cls_dur=90, course_dur=90)
        db = _mock_db_for_csop([cls], [course], [room], [teacher])
        with patch(
            "app.services.schedule.ga_service.schedule_config_service.get_config",
            side_effect=[_custom_config(version=1), _custom_config(version=2)],
        ):
            snap1, hash1 = ga_schedule_service._build_input_snapshot(
                db, date(2027, 1, 4), date(2027, 1, 10)
            )
            snap2, hash2 = ga_schedule_service._build_input_snapshot(
                db, date(2027, 1, 4), date(2027, 1, 10)
            )

        assert hash1 != hash2
        diff = ga_schedule_service._diff_snapshots(snap1, snap2)
        assert diff["schedule_config_changed"] is True


class TestPreflightQ2a:
    def test_fixed_slot_blocks_mismatched_duration_and_suggests_flexible(self):
        cls, course, room, teacher = _make_entities(cls_dur=None, course_dur=120, cls_name="IELTS-120")
        db = _mock_db_for_csop([cls], [course], [room], [teacher])
        req = SchedulePreflightRequest(
            start_date=date(2027, 1, 4),
            end_date=date(2027, 1, 10),
            scheduling_mode="fixed_slot",
        )
        with patch(
            "app.services.schedule.ga_service.schedule_config_service.get_config",
            return_value=ScheduleOperatingConfig(version=1),
        ):
            res = ga_schedule_service.preflight_schedule(db, req)

        assert res.valid is False
        assert any("Linh hoạt" in e and "120 phút" in e for e in res.hc9_errors)

    def test_flexible_allows_mixed_durations_and_warns_on_grid_step_mismatch(self):
        c1, co1, r1, t1 = _make_entities(cls_dur=45, course_dur=90, cls_name="KIDS-45")
        c2, co2, r2, t2 = _make_entities(cls_dur=90, course_dur=90, cls_name="GEN-90")
        c3, co3, r3, t3 = _make_entities(cls_dur=135, course_dur=90, cls_name="EXAM-135")
        db = _mock_db_for_csop([c1, c2, c3], [co1, co2, co3], [r1, r2, r3], [t1, t2, t3])

        # grid_step=15 -> no mismatch warnings
        req = SchedulePreflightRequest(
            start_date=date(2027, 1, 4),
            end_date=date(2027, 1, 10),
            scheduling_mode="flexible",
        )
        with patch(
            "app.services.schedule.ga_service.schedule_config_service.get_config",
            return_value=ScheduleOperatingConfig(version=1, grid_step_minutes=15),
        ):
            res15 = ga_schedule_service.preflight_schedule(db, req)
        assert res15.valid is True
        assert not any("chưa chia hết" in w for w in res15.warnings)

        # grid_step=30 -> valid with non-blocking warnings for 45m and 135m
        with patch(
            "app.services.schedule.ga_service.schedule_config_service.get_config",
            return_value=ScheduleOperatingConfig(version=1, grid_step_minutes=30),
        ):
            res30 = ga_schedule_service.preflight_schedule(db, req)
        assert res30.valid is True
        assert sum(1 for w in res30.warnings if "chưa chia hết" in w) == 2

    def test_flexible_blocks_duration_too_long_for_operating_hours(self):
        cls, course, room, teacher = _make_entities(cls_dur=300, course_dur=300, cls_name="MARATHON-5H")
        db = _mock_db_for_csop([cls], [course], [room], [teacher])
        tight_cfg = ScheduleOperatingConfig(
            version=1,
            open_time="08:00",
            close_time="16:00",
            grid_step_minutes=15,
            break_windows=[BreakWindowItem(start="11:30", end="13:00", label="Nghỉ trưa")],
            periods=[
                PeriodDefinition(key="morning", label="Sáng", start="08:00", end="11:30"),
                PeriodDefinition(key="afternoon", label="Chiều", start="13:00", end="16:00"),
            ],
            slot_template=[
                SlotTemplateItem(slot_number=1, start_time="08:00", end_time="09:30", label="Ca 1", period="morning"),
                SlotTemplateItem(slot_number=2, start_time="13:00", end_time="14:30", label="Ca 2", period="afternoon"),
            ],
        )
        req = SchedulePreflightRequest(
            start_date=date(2027, 1, 4),
            end_date=date(2027, 1, 10),
            scheduling_mode="flexible",
        )
        with patch(
            "app.services.schedule.ga_service.schedule_config_service.get_config",
            return_value=tight_cfg,
        ):
            res = ga_schedule_service.preflight_schedule(db, req)
        assert res.valid is False
        assert any("không vừa với khung giờ" in e for e in res.hc9_errors)


class TestTimeRangeUnavailabilityAcrossEngines:
    def test_parse_unavailability_windows_supports_start_end_time_strings(self):
        wins = parse_unavailability_windows([
            {"day": "tuesday", "start_time": "13:00", "end_time": "15:00", "reason": "Bảo trì"},
            {"date": "2027-01-05", "start_time": "08:30", "end_time": "10:15"},
            {"day": "monday", "slots": [1, 2]},
        ])
        assert len(wins) == 3
        assert (wins[0].day_of_week, wins[0].start_minute, wins[0].end_minute) == (1, 780, 900)
        assert (wins[1].specific_date, wins[1].start_minute, wins[1].end_minute) == (date(2027, 1, 5), 510, 615)
        assert (wins[2].day_of_week, wins[2].blocked_slots) == (0, [1, 2])

    def test_teacher_and_class_time_range_unavailability_in_evaluator(self):
        tid, rid, cid = uuid4(), uuid4(), uuid4()
        teachers = {
            tid: TeacherInput(
                teacher_id=tid,
                unavailability_windows=[
                    UnavailabilityWindow(day_of_week=0, start_minute=8 * 60 + 30, end_minute=10 * 60, reason="Họp")
                ],
            )
        }
        rooms = {rid: RoomInput(room_id=rid, name="R1", capacity=25)}
        classes = {
            cid: ClassInput(
                class_id=cid,
                class_name="C1",
                eligible_teacher_ids=[tid],
                session_duration_minutes=45,
                sessions_per_week=1,
                unavailable_slots=[{"day": "tuesday", "start_time": "08:00", "end_time": "11:30"}],
            )
        }
        op = OperatingHoursConfig(scheduling_mode="flexible", grid_step_minutes=15)

        # Adjacent 08:00-08:30 -> wait 30m != 45m, so test 45m blocks:
        # 08:00-08:45 overlaps 08:30-10:00 -> HC5 teacher violation
        v_cnt, vs = validate_hard_constraints(
            [SessionAssignment(cid, 0, tid, date(2027, 1, 4), 8 * 60, 8 * 60 + 45, rid)],
            teachers, rooms, classes, op,
        )
        assert v_cnt == 1 and vs[0]["constraint"] == "HC5"

        # 10:00-10:45 starts right when unavailability ends -> valid
        v_cnt_ok, _ = validate_hard_constraints(
            [SessionAssignment(cid, 0, tid, date(2027, 1, 4), 10 * 60, 10 * 60 + 45, rid)],
            teachers, rooms, classes, op,
        )
        assert v_cnt_ok == 0

        # Class blocked on Tuesday morning (2027-01-05)
        v_cnt_cls, vs_cls = validate_hard_constraints(
            [SessionAssignment(cid, 0, tid, date(2027, 1, 5), 9 * 60, 9 * 60 + 45, rid)],
            teachers, rooms, classes, op,
        )
        assert v_cnt_cls == 1 and vs_cls[0]["constraint"] == "HC5"

    def test_ga_class_unavailability_accepts_time_range_without_slots(self):
        rule = GAClassUnavailability(
            class_id=uuid4(),
            day="tuesday",
            start_time=time(8, 30),
            end_time=time(10, 15),
        )
        assert rule.slots is None
        assert rule.start_time == time(8, 30)

    def test_mixed_duration_flexible_solve_cpsat_and_ga_respect_time_range_blocks(self):
        t1, t2 = uuid4(), uuid4()
        r1, r2 = uuid4(), uuid4()
        c45, c90, c135 = uuid4(), uuid4(), uuid4()

        teachers = [
            TeacherInput(
                teacher_id=t1,
                name="GV1",
                unavailability_windows=[
                    UnavailabilityWindow(day_of_week=0, start_minute=8 * 60 + 30, end_minute=10 * 60, reason="Họp sáng")
                ],
            ),
            TeacherInput(teacher_id=t2, name="GV2"),
        ]
        rooms = [
            RoomInput(
                room_id=r1,
                name="P101",
                capacity=25,
                unavailability_windows=[
                    UnavailabilityWindow(day_of_week=1, start_minute=13 * 60, end_minute=15 * 60, reason="Bảo trì")
                ],
            ),
            RoomInput(room_id=r2, name="P102", capacity=25),
        ]
        classes = [
            ClassInput(
                class_id=c45,
                class_name="KIDS-45",
                eligible_teacher_ids=[t1, t2],
                sessions_per_week=2,
                session_duration_minutes=45,
                unavailable_slots=[{"day": "monday", "start_time": "08:00", "end_time": "11:30"}],
            ),
            ClassInput(
                class_id=c90,
                class_name="GEN-90",
                eligible_teacher_ids=[t1, t2],
                sessions_per_week=2,
                session_duration_minutes=90,
            ),
            ClassInput(
                class_id=c135,
                class_name="EXAM-135",
                eligible_teacher_ids=[t1, t2],
                sessions_per_week=2,
                session_duration_minutes=135,
            ),
        ]
        op = OperatingHoursConfig(
            open_minute=8 * 60,
            close_minute=21 * 60 + 30,
            break_windows=[(11 * 60 + 30, 13 * 60)],
            grid_step_minutes=15,
            scheduling_mode="flexible",
        )
        cfg = ScheduleConfig(
            population_size=30,
            generations=40,
            time_limit_seconds=10.0,
            solver_seed=7,
            num_search_workers=2,
        )
        date_range = (date(2027, 1, 4), date(2027, 1, 10))
        dur_by_class = {c.class_id: c.session_duration_minutes for c in classes}

        # CP-SAT
        cp_res = CPSATScheduleSolver.from_csop(
            classes, rooms, teachers, op, cfg, date_range
        ).solve_csop(max_time_in_seconds=10.0)
        assert cp_res.hard_violations == 0
        assert len(cp_res.assignments) == 6
        for a in cp_res.assignments:
            assert (a.end_minute - a.start_minute) == dur_by_class[a.class_id]
            assert not (a.start_minute < 13 * 60 and 11 * 60 + 30 < a.end_minute)

        # GA CSOP
        ga_res = run_ga_csop(classes, rooms, teachers, op, cfg, date_range)
        assert ga_res.hard_violations == 0
        assert len(ga_res.assignments) == 6
        for a in ga_res.assignments:
            assert (a.end_minute - a.start_minute) == dur_by_class[a.class_id]
            assert not (a.start_minute < 13 * 60 and 11 * 60 + 30 < a.end_minute)


def test_ai_prompt_includes_dynamic_schedule_config():
    cfg = _custom_config(version=3, grid_step=15, slot_dur=120).model_dump()
    prompt = get_system_prompt(
        [{"class_id": str(uuid4()), "class_name": "IELTS-120", "session_duration_minutes": 120, "students": []}],
        schedule_config=cfg,
    )
    assert "07:30–20:00" in prompt
    assert "12:00–13:30" in prompt
    assert "07:30–09:30" in prompt
    assert "start_time" in prompt and "end_time" in prompt
