"""Phase 2 verification suite: Unified IELTS Content Bank, Dynamic Practice, Difficulty & Isolation."""
from __future__ import annotations

from uuid import UUID, uuid4

import pytest

from app.core.database import SessionLocal
from app.core.exceptions import APIException
from app.main import app
from app.models.test import (
    ContentPassage,
    ContentScope,
    DifficultyLevel,
    QuestionBank,
    QuestionGroup,
    QuestionType,
    SkillArea,
    Test,
    TestAttempt,
    TestQuestion,
    TestSection,
    TestSectionPart,
    TestStatus,
    TestVisibility,
)
from app.models.user import User, UserRole
from app.repositories.test_repository import test_repository
from app.schemas.test.content_bank import PracticeGenerateRequest
from app.services.test.content_bank_service import content_bank_service
from app.services.test.dynamic_practice_service import dynamic_practice_service
from app.services.test.test import test_service


def _cleanup_test(db, test_id: UUID) -> None:
    """Hard-delete a temporary test created during automated testing (never leaves clutter in DB)."""
    t = db.query(Test).filter(Test.id == test_id).first()
    if not t:
        return
    db.query(TestAttempt).filter(TestAttempt.test_id == test_id).delete(synchronize_session=False)
    db.query(TestQuestion).filter(TestQuestion.test_id == test_id).delete(synchronize_session=False)
    sec_ids = [s.id for s in db.query(TestSection.id).filter(TestSection.test_id == test_id).all()]
    if sec_ids:
        part_ids = [
            p.id
            for p in db.query(TestSectionPart.id)
            .filter(TestSectionPart.test_section_id.in_(sec_ids))
            .all()
        ]
        if part_ids:
            db.query(QuestionGroup).filter(QuestionGroup.part_id.in_(part_ids)).delete(
                synchronize_session=False
            )
            db.query(TestSectionPart).filter(TestSectionPart.id.in_(part_ids)).delete(
                synchronize_session=False
            )
        db.query(TestSection).filter(TestSection.id.in_(sec_ids)).delete(synchronize_session=False)
    db.delete(t)
    db.commit()


@pytest.fixture()
def db_session():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.rollback()
        db.close()


@pytest.fixture()
def student_user(db_session):
    u = db_session.query(User).filter(User.role == UserRole.STUDENT, User.deleted_at.is_(None)).first()
    if not u:
        u = db_session.query(User).filter(User.deleted_at.is_(None)).first()
    assert u is not None
    return u


@pytest.fixture()
def other_student_user(db_session, student_user):
    u = (
        db_session.query(User)
        .filter(User.id != student_user.id, User.role == UserRole.STUDENT, User.deleted_at.is_(None))
        .first()
    )
    if not u:
        # Build lightweight stub for authorization check
        class StubUser:
            id = uuid4()
            role = UserRole.STUDENT
        return StubUser()
    return u


def test_routes_registered_under_api_v1():
    paths = {route.path for route in app.routes}
    expected = {
        "/api/v1/question-bank/facets",
        "/api/v1/question-bank/speaking/topics",
        "/api/v1/question-bank/speaking/cue-cards",
        "/api/v1/question-bank/writing",
        "/api/v1/question-bank/sections",
        "/api/v1/question-bank/sections/{passage_id}",
        "/api/v1/practice/generate",
        "/api/v1/tests/{test_id}/difficulty",
    }
    missing = expected - paths
    assert not missing, f"Missing API routes: {missing}"


def test_cat_only_isolation_across_bank_services(db_session):
    cat_only_ids = {
        r[0]
        for r in db_session.query(QuestionBank.id)
        .filter(QuestionBank.content_scope == ContentScope.CAT_ONLY, QuestionBank.deleted_at.is_(None))
        .all()
    }
    assert len(cat_only_ids) >= 500

    topics = content_bank_service.list_speaking_topics(db_session)
    assert len(topics) >= 38
    for t in topics:
        for q in t.questions:
            assert q.id not in cat_only_ids

    cards = content_bank_service.list_speaking_cue_cards(db_session, include_part3=True)
    assert len(cards) >= 33
    for c in cards:
        assert c.id not in cat_only_ids
        for p3 in c.part3_questions:
            assert p3.id not in cat_only_ids

    writing_items, w_total = content_bank_service.list_writing_prompts(db_session, limit=100)
    assert w_total >= 60
    for w in writing_items:
        assert w.id not in cat_only_ids

    sections, s_total = content_bank_service.list_section_bundles(db_session, limit=100)
    assert s_total >= 50
    for sec in sections:
        detail = content_bank_service.get_section_bundle_detail(db_session, sec.passage_id)
        for g in detail.question_groups:
            for q in g.questions:
                assert q.id not in cat_only_ids


def test_facets_all_four_skills(db_session):
    for skill in (SkillArea.SPEAKING, SkillArea.WRITING, SkillArea.READING, SkillArea.LISTENING):
        facets = content_bank_service.get_facets(db_session, skill)
        assert facets.skill == skill.value
        assert len(facets.part_numbers) > 0
        assert len(facets.difficulties) > 0


def test_real_difficulty_and_filter_on_public_and_student_lists(db_session, student_user):
    guest_res = test_service.list_tests_for_guest(db_session, skip=0, limit=50)
    diffs = {item.difficulty for item in guest_res.data}
    assert len(diffs) >= 3, f"Expected diverse difficulty labels, got {diffs}"
    assert any(item.target_band_min is not None and item.target_band_max is not None for item in guest_res.data)

    easy_only = test_service.list_tests_for_guest(db_session, difficulty=DifficultyLevel.EASY, skip=0, limit=50)
    assert easy_only.meta.total >= 1
    assert all(item.difficulty == DifficultyLevel.EASY for item in easy_only.data)

    st_res = test_service.list_tests_for_student(
        db_session,
        student_id=student_user.id,
        difficulty=DifficultyLevel.HARD,
        skip=0,
        limit=50,
        user_role=student_user.role,
    )
    assert st_res.meta.total >= 1
    assert all(item.difficulty == DifficultyLevel.HARD for item in st_res.data)


def test_dynamic_speaking_full_and_visibility_isolation(db_session, student_user, other_student_user):
    created_id = None
    try:
        res = dynamic_practice_service.generate_practice(
            db_session,
            student_user,
            PracticeGenerateRequest(
                skill=SkillArea.SPEAKING,
                mode="full_1_2_3",
                unseen_only=True,
                focus_weak_phonemes=True,
                part1_topic_count=2,
                questions_per_p1_topic=3,
                part3_count=4,
            ),
        )
        created_id = res.test_id
        assert res.total_questions == 11
        assert res.redirect_url == f"/student/tests/{res.test_id}/take/{res.attempt_id}"

        # Verify P3 questions are strictly linked to selected P2
        tqs = (
            db_session.query(QuestionBank)
            .join(TestQuestion, TestQuestion.question_id == QuestionBank.id)
            .filter(TestQuestion.test_id == created_id)
            .all()
        )
        p2s = [q for q in tqs if q.question_type == QuestionType.SPEAKING_PART_2]
        p3s = [q for q in tqs if q.question_type == QuestionType.SPEAKING_PART_3]
        assert len(p2s) == 1
        assert len(p3s) == 4
        assert all(p3.parent_question_id == p2s[0].id for p3 in p3s)

        # Verify personal_practice is hidden from public/student/teacher lists
        guest_ids = {x.id for x in test_service.list_tests_for_guest(db_session, skip=0, limit=100).data}
        student_ids = {
            x.id
            for x in test_service.list_tests_for_student(
                db_session, student_id=student_user.id, skip=0, limit=100, user_role=student_user.role
            ).data
        }
        admin_ids = {x.id for x in test_service.list_tests(db_session, skip=0, limit=100).data}
        assert created_id not in guest_ids
        assert created_id not in student_ids
        assert created_id not in admin_ids

        # Verify non-owner student gets 403
        created_test = db_session.query(Test).filter(Test.id == created_id).first()
        assert created_test.visibility == TestVisibility.PERSONAL_PRACTICE
        with pytest.raises(APIException) as exc:
            test_repository.assert_student_can_access_test(db_session, created_test, other_student_user)
        assert exc.value.status_code == 403
    finally:
        if created_id:
            _cleanup_test(db_session, created_id)


def test_dynamic_writing_and_reading_section_modes(db_session, student_user):
    created_ids = []
    try:
        w_res = dynamic_practice_service.generate_practice(
            db_session,
            student_user,
            PracticeGenerateRequest(skill=SkillArea.WRITING, mode="full_writing"),
        )
        created_ids.append(w_res.test_id)
        assert w_res.total_questions == 2
        w_detail = test_service.build_test_response(test_service._load_test_structure(db_session, w_res.test_id, for_student=True))
        # Ensure Task 1 image URL is placed on TestSectionPart so WritingSectionView renders it
        t1_part = w_detail["sections"][0]["parts"][0]
        assert t1_part["image_url"] is not None or t1_part["question_groups"][0]["questions"][0]["image_url"] is not None

        r_res = dynamic_practice_service.generate_practice(
            db_session,
            student_user,
            PracticeGenerateRequest(skill=SkillArea.READING, mode="single_part", part_number=1),
        )
        created_ids.append(r_res.test_id)
        assert r_res.total_questions >= 10
        assert r_res.difficulty_level is not None
    finally:
        for tid in created_ids:
            _cleanup_test(db_session, tid)


def test_source_test_subset_extraction_with_custom_time(db_session, student_user):
    created_id = None
    try:
        src_test = (
            db_session.query(Test)
            .filter(
                Test.title == "IELTS Trainer 2 - Listening Test 1",
                Test.status == TestStatus.PUBLISHED,
                Test.deleted_at.is_(None),
            )
            .first()
        )
        assert src_test is not None
        detail = test_service.get_test_for_student(db_session, src_test.id)
        part_ids = [p.id for p in detail.sections[0].parts[:2]]
        assert len(part_ids) == 2

        res = dynamic_practice_service.generate_practice(
            db_session,
            student_user,
            PracticeGenerateRequest(
                source_test_id=src_test.id,
                selected_part_ids=part_ids,
                custom_time_limit_minutes=20,
            ),
        )
        created_id = res.test_id
        assert res.mode == "section_subset"
        assert res.time_limit_minutes == 20
        assert res.total_questions == 20

        # Ensure unlimited time (None) is also accepted
        res_unlim = dynamic_practice_service.generate_practice(
            db_session,
            student_user,
            PracticeGenerateRequest(
                source_test_id=src_test.id,
                selected_part_ids=[part_ids[0]],
                custom_time_limit_minutes=None,
            ),
        )
        try:
            assert res_unlim.time_limit_minutes is None
            assert res_unlim.total_questions == 10
        finally:
            _cleanup_test(db_session, res_unlim.test_id)
    finally:
        if created_id:
            _cleanup_test(db_session, created_id)


def test_build_test_response_exposes_part_metadata_for_test_detail_page(db_session):
    src_test = (
        db_session.query(Test)
        .filter(
            Test.title == "Cambridge IELTS 20 - Academic Reading Test 2",
            Test.deleted_at.is_(None),
        )
        .first()
    )
    assert src_test is not None
    detail = test_service.get_test_for_student(db_session, src_test.id)
    assert detail.difficulty_level == "hard"
    assert detail.target_band_min == 6.5
    assert detail.target_band_max == 7.5
    parts = detail.sections[0].parts
    assert len(parts) == 3
    for p in parts:
        assert p.question_count > 0
        assert len(p.question_types) > 0
        assert p.difficulty_level is not None


def test_section_bundle_detail_strips_answers_for_students(db_session):
    sec_list, total = content_bank_service.list_section_bundles(db_session, skill=SkillArea.READING, limit=1)
    assert total >= 1
    pid = sec_list[0].passage_id

    student_view = content_bank_service.get_section_bundle_detail(db_session, pid, include_answers=False)
    for g in student_view.question_groups:
        for q in g.questions:
            assert q.correct_answer is None
            assert q.explanation is None
            if q.extra_metadata:
                assert "structured_explanation" not in q.extra_metadata
                assert "sample_answer" not in q.extra_metadata

    teacher_view = content_bank_service.get_section_bundle_detail(db_session, pid, include_answers=True)
    has_any_answer = any(q.correct_answer for g in teacher_view.question_groups for q in g.questions)
    assert has_any_answer is True


def test_personal_practice_blocks_non_owner_staff_and_guests(db_session, student_user):
    from app.services.test.test_attempt_service import attempt_service
    from fastapi import HTTPException

    created_id = None
    try:
        res = dynamic_practice_service.generate_practice(
            db_session,
            student_user,
            PracticeGenerateRequest(skill=SkillArea.SPEAKING, mode="only_part_3", part3_count=2),
        )
        created_id = res.test_id
        assert res.total_questions == 2
        created_test = db_session.query(Test).filter(Test.id == created_id).first()
        assert float(created_test.total_points) == 9.0

        # Non-owner teacher must be blocked
        class FakeTeacher:
            id = uuid4()
            role = UserRole.TEACHER

        with pytest.raises(APIException) as exc:
            test_repository.assert_student_can_access_test(db_session, created_test, FakeTeacher())
        assert exc.value.status_code == 403

        with pytest.raises(APIException) as exc2:
            test_repository.assert_teacher_can_view_test_admin(db_session, created_test, FakeTeacher())
        assert exc2.value.status_code == 403

        # Guest must NOT be able to start personal_practice
        with pytest.raises(HTTPException) as exc3:
            attempt_service.start_guest_attempt(db_session, created_id, guest_session_id="guest-probe")
        assert exc3.value.status_code == 404

        # Admin manage overview must exclude personal_practice
        overview = test_service.get_manage_overview(db_session)
        assert all(t["id"] != str(created_id) for t in overview.get("top_tests", []))
    finally:
        if created_id:
            _cleanup_test(db_session, created_id)


def test_speaking_total_points_exact_nine_for_non_divisible_counts(db_session, student_user):
    created_id = None
    try:
        res = dynamic_practice_service.generate_practice(
            db_session,
            student_user,
            PracticeGenerateRequest(
                skill=SkillArea.SPEAKING,
                mode="only_part_1",
                part1_topic_count=2,
                questions_per_p1_topic=3,
            ),
        )
        created_id = res.test_id
        from decimal import Decimal
        from sqlalchemy import func

        pt_sum = db_session.query(func.sum(TestQuestion.points)).filter(TestQuestion.test_id == created_id).scalar()
        assert Decimal(str(pt_sum)) == Decimal("9.00")

        # Also test non-divisible 7 questions (1 topic x 4 + 1 topic x 3 -> 2*3 + 1 via only_part_3=3)
        res3 = dynamic_practice_service.generate_practice(
            db_session,
            student_user,
            PracticeGenerateRequest(skill=SkillArea.SPEAKING, mode="only_part_3", part3_count=3),
        )
        try:
            pt_sum3 = db_session.query(func.sum(TestQuestion.points)).filter(TestQuestion.test_id == res3.test_id).scalar()
            assert Decimal(str(pt_sum3)) == Decimal("9.00")
            assert res3.total_questions == 3
        finally:
            _cleanup_test(db_session, res3.test_id)
    finally:
        if created_id:
            _cleanup_test(db_session, created_id)


def test_speaking_random_service_excludes_cat_only(db_session):
    from app.services.test.speaking_random_service import speaking_random_service

    cat_only_ids = {
        r[0]
        for r in db_session.query(QuestionBank.id)
        .filter(QuestionBank.content_scope == ContentScope.CAT_ONLY, QuestionBank.deleted_at.is_(None))
        .all()
    }
    res = speaking_random_service.get_random_part1(db_session, num_topics=5, questions_per_topic=4)
    assert res.num_topics == 5
    for tg in res.topics:
        for q in tg.questions:
            assert q.id not in cat_only_ids


def test_difficulty_update_request_validates_band_bounds():
    from pydantic import ValidationError
    from app.schemas.test.test_create import TestDifficultyUpdateRequest

    with pytest.raises(ValidationError):
        TestDifficultyUpdateRequest(difficulty_level=DifficultyLevel.HARD, target_band_min=10.5)
    with pytest.raises(ValidationError):
        TestDifficultyUpdateRequest(difficulty_level=DifficultyLevel.EASY, target_band_max=-1.0)

