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
