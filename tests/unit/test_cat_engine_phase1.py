"""Phase 1 unit tests for upgraded CAT 3PL-IRT engine."""

import math
import random
import pytest

from app.services.adaptive_quiz.cat_engine import (
    CONTENT_BALANCE_PENALTY,
    IRT_D,
    PLACEMENT_BLUEPRINT,
    choose_skill_by_blueprint,
    estimate_skill_breakdown,
    extract_passage_key,
    fisher_information,
    is_stopping_condition_met,
    p_correct,
    select_next_question,
    theta_to_band,
    update_theta,
)


def test_irt_d_scaling_constant_and_effect():
    assert abs(IRT_D - 1.702) < 1e-6
    # At theta = b, P(theta) = (1 + c) / 2 regardless of D
    assert abs(p_correct(0.5, 1.4, 0.5, 0.25) - 0.625) < 1e-6
    # Away from b, D=1.702 steepens the curve compared to D=1.0
    p_d17 = p_correct(1.0, 1.2, 0.0, 0.25)
    p_d10 = 0.25 + 0.75 / (1.0 + math.exp(-1.2 * 1.0))
    assert p_d17 > p_d10
    # Fisher information at theta=b scales by D^2 (~2.897x)
    info_d17 = fisher_information(0.0, 1.2, 0.0, 0.25)
    info_d10 = ((1.2 * (0.625 - 0.25) * 0.375 / 0.75) ** 2) / (0.625 * 0.375)
    assert abs(info_d17 / info_d10 - IRT_D ** 2) < 1e-4


def test_convergence_simulation_stops_under_14_items():
    rng = random.Random(2026)
    pool = [
        {
            "id": f"item-{i:03d}",
            "a": rng.uniform(1.0, 1.7),
            "b": -2.5 + 5.0 * i / 99,
            "c": 0.25,
            "question_type": "multiple_choice" if i % 2 == 0 else "true_false_not_given",
            "skill_area": "reading",
        }
        for i in range(100)
    ]

    true_theta = 0.8
    lengths = []
    se_stops = 0
    for _ in range(40):
        th, se = 0.0, 1.0
        used, responses, recent = [], [], []
        for step in range(1, 21):
            sel = select_next_question(
                th, pool, used_question_ids=used, recent_items=recent, top_k=3, rng=rng
            )
            assert sel is not None
            item, raw_info = sel
            assert raw_info > 0
            ok = rng.random() < p_correct(true_theta, item["a"], item["b"], item["c"])
            used.append(item["id"])
            responses.append({"a": item["a"], "b": item["b"], "c": item["c"], "is_correct": ok})
            recent.append(
                {
                    "question_type": item["question_type"],
                    "passage_key": None,
                    "skill_area": item["skill_area"],
                }
            )
            th, se = update_theta(th, responses)
            stop, reason = is_stopping_condition_met(se, step, max_items=20, min_items=5, se_threshold=0.30)
            if stop:
                lengths.append(step)
                if reason == "se_threshold":
                    se_stops += 1
                break

    avg_items = sum(lengths) / len(lengths)
    assert avg_items <= 14.0, f"Expected avg <= 14 items, got {avg_items:.2f}"
    assert se_stops >= 36, f"Expected most trials to stop by SE<0.30, got {se_stops}/40"


def test_exposure_control_randomesque_top3():
    candidates = [
        {"id": "q1", "a": 1.5, "b": 0.00, "c": 0.25},
        {"id": "q2", "a": 1.48, "b": 0.02, "c": 0.25},
        {"id": "q3", "a": 1.46, "b": -0.02, "c": 0.25},
        {"id": "q4", "a": 1.0, "b": 2.5, "c": 0.25},
    ]
    rng = random.Random(7)
    first_picks = set()
    for _ in range(50):
        item, _ = select_next_question(0.0, candidates, top_k=3, rng=rng)
        first_picks.add(item["id"])

    assert len(first_picks) >= 2
    assert "q4" not in first_picks


def test_exposure_control_respects_relative_floor():
    # q2 is far below 70% of q1's info, so even with top_k=3 q1 must always win
    candidates = [
        {"id": "q1", "a": 2.0, "b": 0.0, "c": 0.20},
        {"id": "q2", "a": 0.6, "b": 2.0, "c": 0.25},
    ]
    rng = random.Random(123)
    picks = {select_next_question(0.0, candidates, top_k=3, rng=rng)[0]["id"] for _ in range(20)}
    assert picks == {"q1"}


def test_content_balancing_penalties():
    # q_same matches last 2 question_types, last passage_key, and last 2 skills -> heavily penalized
    candidates = [
        {
            "id": "q_same",
            "a": 1.5,
            "b": 0.0,
            "c": 0.25,
            "question_type": "multiple_choice",
            "passage_title": "Passage A",
            "skill_area": "reading",
        },
        {
            "id": "q_fresh",
            "a": 1.45,
            "b": 0.0,
            "c": 0.25,
            "question_type": "true_false_not_given",
            "passage_title": "Passage B",
            "skill_area": "listening",
        },
    ]
    recent = [
        {"question_type": "multiple_choice", "passage_key": "passage x", "skill_area": "reading"},
        {"question_type": "multiple_choice", "passage_key": "passage a", "skill_area": "reading"},
    ]
    chosen, raw_info = select_next_question(
        0.0, candidates, recent_items=recent, top_k=1, rng=random.Random(0)
    )
    assert chosen["id"] == "q_fresh"
    # Verify raw_info returned is unpenalized Fisher info of chosen item
    expected_raw = round(fisher_information(0.0, 1.45, 0.0, 0.25), 6)
    assert abs(raw_info - expected_raw) < 1e-6
    assert CONTENT_BALANCE_PENALTY == 0.55


def test_extract_passage_key_sources():
    assert extract_passage_key({"passage_title": "  Energy Grid "}) == "energy grid"
    assert extract_passage_key({"extra_metadata": {"passage_title": "Ocean Reefs"}}) == "ocean reefs"
    assert extract_passage_key({"extra_metadata": {"topic": "Climate"}}) == "climate"

    # ORM-like object with nested passage
    class Obj:
        pass

    p = Obj()
    p.id = "pas-123"
    part = Obj()
    part.passage = p
    grp = Obj()
    grp.part = part
    tq = Obj()
    tq.group = grp
    q = Obj()
    q.test_questions = [tq]
    assert extract_passage_key(q) == "pas-123"
    assert extract_passage_key({}) is None


def test_choose_skill_by_blueprint():
    counts = {"reading": 0, "listening": 0, "grammar": 0, "vocabulary": 0}
    avail = {"reading", "listening", "grammar", "vocabulary"}
    first = choose_skill_by_blueprint(counts, PLACEMENT_BLUEPRINT, avail)
    assert first == "listening"  # tie 0.3 between listening & reading -> alphabetical tie-break

    counts["listening"] = 1
    second = choose_skill_by_blueprint(counts, PLACEMENT_BLUEPRINT, avail)
    assert second == "reading"

    # Skips unavailable skills gracefully
    third = choose_skill_by_blueprint(
        {"reading": 2, "listening": 2, "grammar": 0, "vocabulary": 0},
        PLACEMENT_BLUEPRINT,
        {"reading", "listening"},
    )
    assert third in {"reading", "listening"}

    # Falls back to sorted available if blueprint keys don't intersect
    assert choose_skill_by_blueprint({}, {"reading": 1.0}, {"grammar", "vocabulary"}) == "grammar"

    with pytest.raises(ValueError):
        choose_skill_by_blueprint({}, PLACEMENT_BLUEPRINT, set())


def test_estimate_skill_breakdown():
    responses = [
        {"skill_area": "reading", "a": 1.2, "b": 0.0, "c": 0.25, "is_correct": True},
        {"skill_area": "reading", "a": 1.3, "b": 0.5, "c": 0.25, "is_correct": True},
        {"skill_area": "grammar", "a": 1.1, "b": -0.5, "c": 0.25, "is_correct": False},
    ]
    breakdown = estimate_skill_breakdown(responses)
    assert set(breakdown.keys()) == {"grammar", "reading"}
    assert breakdown["reading"]["n"] == 2
    assert breakdown["grammar"]["n"] == 1
    assert breakdown["reading"]["theta"] > breakdown["grammar"]["theta"]
    assert breakdown["reading"]["band"] == theta_to_band(breakdown["reading"]["theta"])
