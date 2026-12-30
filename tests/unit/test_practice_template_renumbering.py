from types import SimpleNamespace

from app.services.adaptive_quiz.adaptive_quiz_service import AdaptiveQuizService
from app.services.test.test import TestService


def test_normalize_placeholder_numbers_remaps_subset_part_template():
    template = (
        "# Lecture\n"
        "- Item {{31}} in 1956.\n"
        "- Severe {{32}} occurred.\n"
        "- Uses {{33}} and {{34}}.\n"
    )
    result = TestService._normalize_placeholder_numbers(template, [1, 2, 3, 4])
    assert "{{1}}" in result
    assert "{{2}}" in result
    assert "{{3}}" in result
    assert "{{4}}" in result
    assert "{{31}}" not in result
    assert "{{34}}" not in result


def test_normalize_placeholder_numbers_preserves_matching_numbers():
    template = "- Item {{1}} and {{2}}."
    result = TestService._normalize_placeholder_numbers(template, [1, 2])
    assert result == template


def test_normalize_placeholder_numbers_skips_mismatched_counts():
    template = "- Item {{31}} and {{32}}."
    result = TestService._normalize_placeholder_numbers(template, [1, 2, 3])
    assert result == template


def test_normalize_placeholder_numbers_handles_spaces_and_repeated_tokens():
    template = "| Col | Val |\n| --- | --- |\n| A | {{ 14 }} |\n| B | {{15}} |\n| C | {{14}} |"
    result = TestService._normalize_placeholder_numbers(template, [1, 2])
    assert result.count("{{1}}") == 2
    assert result.count("{{2}}") == 1


def test_build_test_response_normalizes_summary_completion_partial_overlap():
    summary_text = (
        "Part A {{6}}, Part B {{7}}, Part C {{8}}, and Part D {{9}}."
    )
    tqs = []
    for idx, order_num in enumerate([4, 5, 6, 7], start=1):
        qb = SimpleNamespace(
            id=f"q-{order_num}",
            title=f"Q{order_num}",
            question_text=(
                summary_text
                if idx == 1
                else f"Gap token {{{{gap_abc_{idx - 1}}}}}"
            ),
            question_type=SimpleNamespace(value="summary_completion"),
            difficulty_level=None,
            skill_area=SimpleNamespace(value="reading"),
            options=None,
            image_url=None,
            audio_url=None,
            tags=None,
            status=SimpleNamespace(value="published"),
            extra_metadata=None,
            correct_answer="ans",
            rubric=None,
            explanation=None,
        )
        tqs.append(
            SimpleNamespace(
                question=qb,
                points=1,
                order_number=order_num,
                group_order_number=idx,
            )
        )

    grp = SimpleNamespace(
        id="grp-summary",
        name="Summary",
        order_number=1,
        question_type=SimpleNamespace(value="summary_completion"),
        instructions="Complete the summary.",
        image_url=None,
        test_questions=tqs,
    )
    part = SimpleNamespace(
        id="part-1",
        name="Part 1",
        order_number=1,
        passage=None,
        question_groups=[grp],
        min_questions=4,
        max_questions=4,
        image_url=None,
        audio_url=None,
        instructions=None,
        structure_part_id=None,
    )
    section = SimpleNamespace(
        id="sec-1",
        name="Reading",
        order_number=1,
        skill_area=SimpleNamespace(value="reading"),
        time_limit_minutes=20,
        instructions=None,
        structure_section_id=None,
        parts=[part],
    )
    test = SimpleNamespace(
        id="test-1",
        title="Practice Test",
        description=None,
        test_type=SimpleNamespace(value="practice"),
        skill_area=SimpleNamespace(value="reading"),
        status=SimpleNamespace(value="published"),
        difficulty_level=None,
        difficulty_override=False,
        target_band_min=None,
        target_band_max=None,
        time_limit_minutes=20,
        total_points=4,
        passing_score=None,
        max_attempts=1,
        randomize_questions=False,
        show_results_immediately=True,
        start_time=None,
        end_time=None,
        ai_grading_enabled=False,
        visibility=SimpleNamespace(value="public"),
        is_public=False,
        is_placement=False,
        instructions=None,
        metadata_json=None,
        extra_metadata=None,
        created_at=None,
        updated_at=None,
        created_by=None,
        class_id=None,
        course_id=None,
        exam_type_id=None,
        structure_id=None,
        sections=[section],
    )

    service = TestService()
    resp = service.build_test_response(test)
    qs = resp["sections"][0]["parts"][0]["question_groups"][0]["questions"]
    assert qs[0]["question_text"] == (
        "Part A {{4}}, Part B {{5}}, Part C {{6}}, and Part D {{7}}."
    )
    assert qs[1]["question_text"] == "Gap token {{gap_abc_1}}"


def test_adaptive_check_correctness_normalizes_free_text_and_variants():
    service = AdaptiveQuizService()
    q_single = SimpleNamespace(options=None, correct_answer="presented")
    assert service._check_correctness(q_single, "  Presented  ") is True
    assert service._check_correctness(q_single, "present") is False

    q_variants = SimpleNamespace(options=None, correct_answer="colour / color")
    assert service._check_correctness(q_variants, "COLOR") is True
    assert service._check_correctness(q_variants, "colour") is True

    q_list = SimpleNamespace(options=[], correct_answer=["two weeks", "2 weeks"])
    assert service._check_correctness(q_list, "Two   weeks") is True
    assert service._check_correctness(q_list, "three weeks") is False

    q_mcq = SimpleNamespace(
        options=[
            {"id": "A", "text": "to which"},
            {"id": "B", "text": "in which"},
        ],
        correct_answer="B",
    )
    assert service._check_correctness(q_mcq, "B") is True
    assert service._check_correctness(q_mcq, "in which") is True
    assert service._check_correctness(q_mcq, "A") is False
