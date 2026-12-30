"""Unit tests for Phase 3.5 audit_ielts_consistency helpers and guardrails."""

from __future__ import annotations

from scripts.audits.audit_ielts_consistency import (
    _split_answer_alternatives,
    alternate_uk_us_phrase,
    answer_found_in_text,
    build_date_variants,
    normalize_text_for_match,
)


def test_split_answer_alternatives_handles_pipe_and_slash_without_breaking_dates():
    assert _split_answer_alternatives("7/7th April") == ["7", "7th April"]
    assert _split_answer_alternatives("colour | color") == ["colour", "color"]
    assert _split_answer_alternatives("12/05") == ["12/05"]


def test_normalize_text_handles_multi_comma_numbers_and_spelled_codes():
    assert "1200000" in normalize_text_for_match("Budget is $1,200,000 per year.")
    assert "battenburg" in normalize_text_for_match("Spell it: B-A-T-T-E-N-B-U-R-G.")
    assert "05443chi771" in normalize_text_for_match("Ref: 0 5 4 4 3 C H I 7 7 1.")


def test_answer_found_in_text_uses_word_boundaries():
    found, _ = answer_found_in_text("age", "Read the passage carefully.")
    assert found is False

    found_ok, _ = answer_found_in_text("age", "At the age of ten.")
    assert found_ok is True


def test_answer_found_in_text_detects_uk_us_dual_candidate_and_ordinal_variants():
    found, note = answer_found_in_text("aggressive behaviour", "Aggressive behavior increased.")
    assert found is True
    assert note == "uk_us:aggressive behavior"

    assert "1st May" in build_date_variants("1 May") or "1st may" in build_date_variants("1 May")
    assert "2nd May" in build_date_variants("2 May") or "2nd may" in build_date_variants("2 May")
    assert "3rd May" in build_date_variants("3 May") or "3rd may" in build_date_variants("3 May")
    assert alternate_uk_us_phrase("organisation") == "organization"
    assert alternate_uk_us_phrase("organising") == "organizing"
