"""AI vs. Teacher Grading Calibration & Statistical Evaluation Service (KLTN Evaluation Analytics).

Computes MAE, RMSE, Mean Signed Bias, Exact Agreement, Within-0.5-Band Agreement,
Within-1.0-Band Agreement, Pearson r, Quadratic Weighted Kappa (QWK),
per-criterion breakdowns, delta histograms, and outlier cases.
"""

from __future__ import annotations

import math
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from uuid import UUID

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.models.test import (
    QuestionBank,
    QuestionType,
    Test,
    TestAttempt,
    TestResponse,
)
from app.models.user import User

_WRITING_TYPES = (QuestionType.WRITING_TASK_1, QuestionType.WRITING_TASK_2)
_SPEAKING_TYPES = (
    QuestionType.SPEAKING_PART_1,
    QuestionType.SPEAKING_PART_2,
    QuestionType.SPEAKING_PART_3,
)

_WRITING_CRITERIA: List[Tuple[str, str, Tuple[str, ...]]] = [
    ("task_response", "Task Achievement / Response", ("task_response", "taskResponse", "task_achievement", "taskAchievement")),
    ("coherence_cohesion", "Coherence & Cohesion", ("coherence_cohesion", "coherenceCohesion")),
    ("lexical_resource", "Lexical Resource", ("lexical_resource", "lexicalResource")),
    ("grammatical_range", "Grammatical Range & Accuracy", ("grammatical_range", "grammaticalRange")),
]

_SPEAKING_CRITERIA: List[Tuple[str, str, Tuple[str, ...]]] = [
    ("fluency_coherence", "Fluency & Coherence", ("fluency_coherence", "fluencyCoherence")),
    ("lexical_resource", "Lexical Resource", ("lexical_resource", "lexicalResource")),
    ("grammatical_range", "Grammatical Range & Accuracy", ("grammatical_range", "grammaticalRange")),
    ("pronunciation", "Pronunciation", ("pronunciation",)),
]


def _extract_criterion(rubric: Any, aliases: Tuple[str, ...]) -> Optional[float]:
    if not isinstance(rubric, dict):
        return None
    for alias in aliases:
        val = rubric.get(alias)
        if val is not None and val != "":
            try:
                num = float(val)
                if 0.0 <= num <= 9.0:
                    return num
            except (TypeError, ValueError):
                continue
    return None


def _band_to_index(band: float) -> int:
    """Map IELTS band 0.0..9.0 (step 0.5) to discrete integer index 0..18."""
    return max(0, min(18, int(math.floor(float(band) * 2.0 + 0.5))))


def compute_qwk(ai_vals: List[float], teacher_vals: List[float]) -> Optional[float]:
    """Compute Quadratic Weighted Kappa (QWK) on the 19-level IELTS half-band grid (0.0..9.0)."""
    n = len(ai_vals)
    if n < 2:
        return None

    num_levels = 19  # 0.0, 0.5, ..., 9.0
    obs = [[0.0] * num_levels for _ in range(num_levels)]
    hist_a = [0.0] * num_levels
    hist_b = [0.0] * num_levels

    for a_val, t_val in zip(ai_vals, teacher_vals):
        ia = _band_to_index(a_val)
        ib = _band_to_index(t_val)
        obs[ia][ib] += 1.0
        hist_a[ia] += 1.0
        hist_b[ib] += 1.0

    denom_sq = float((num_levels - 1) ** 2)
    numerator = 0.0
    denominator = 0.0
    for i in range(num_levels):
        for j in range(num_levels):
            w = ((i - j) ** 2) / denom_sq
            expected = (hist_a[i] * hist_b[j]) / float(n)
            numerator += w * obs[i][j]
            denominator += w * expected

    if denominator == 0.0:
        return 1.0 if numerator == 0.0 else 0.0
    return round(1.0 - (numerator / denominator), 4)


def compute_pearson_r(ai_vals: List[float], teacher_vals: List[float]) -> Optional[float]:
    n = len(ai_vals)
    if n < 2:
        return None
    mean_a = sum(ai_vals) / n
    mean_t = sum(teacher_vals) / n
    num = sum((a - mean_a) * (t - mean_t) for a, t in zip(ai_vals, teacher_vals))
    den_a = math.sqrt(sum((a - mean_a) ** 2 for a in ai_vals))
    den_t = math.sqrt(sum((t - mean_t) ** 2 for t in teacher_vals))
    if den_a == 0.0 or den_t == 0.0:
        return None
    return round(num / (den_a * den_t), 4)


def compute_pair_metrics(pairs: List[Tuple[float, float]]) -> Dict[str, Any]:
    n = len(pairs)
    if n == 0:
        return {
            "sample_count": 0,
            "ai_mean": None,
            "teacher_mean": None,
            "mae": None,
            "rmse": None,
            "mean_signed_bias": None,
            "exact_agreement_rate": None,
            "within_half_band_rate": None,
            "within_one_band_rate": None,
            "pearson_r": None,
            "qwk": None,
        }

    ai_vals = [float(a) for a, _ in pairs]
    teacher_vals = [float(t) for _, t in pairs]
    deltas = [a - t for a, t in zip(ai_vals, teacher_vals)]
    abs_deltas = [abs(d) for d in deltas]

    exact = sum(1 for ad in abs_deltas if ad < 1e-6)
    within_half = sum(1 for ad in abs_deltas if ad <= 0.5 + 1e-6)
    within_one = sum(1 for ad in abs_deltas if ad <= 1.0 + 1e-6)

    return {
        "sample_count": n,
        "ai_mean": round(sum(ai_vals) / n, 3),
        "teacher_mean": round(sum(teacher_vals) / n, 3),
        "mae": round(sum(abs_deltas) / n, 3),
        "rmse": round(math.sqrt(sum(d * d for d in deltas) / n), 3),
        "mean_signed_bias": round(sum(deltas) / n, 3),
        "exact_agreement_rate": round((exact / n) * 100.0, 1),
        "within_half_band_rate": round((within_half / n) * 100.0, 1),
        "within_one_band_rate": round((within_one / n) * 100.0, 1),
        "pearson_r": compute_pearson_r(ai_vals, teacher_vals),
        "qwk": compute_qwk(ai_vals, teacher_vals),
    }


def _delta_bucket(delta: float) -> str:
    if delta <= -1.25:
        return "<= -1.5"
    if delta <= -0.75:
        return "-1.0"
    if delta <= -0.25:
        return "-0.5"
    if delta < 0.25:
        return "0.0"
    if delta < 0.75:
        return "+0.5"
    if delta < 1.25:
        return "+1.0"
    return ">= +1.5"


def get_ai_teacher_calibration(
    db: Session,
    *,
    skill: Optional[str] = None,
    test_id: Optional[UUID] = None,
    class_id: Optional[UUID] = None,
    date_from: Optional[datetime] = None,
    date_to: Optional[datetime] = None,
    scope_user_id: Optional[UUID] = None,
    managed_class_ids: Optional[List[UUID]] = None,
) -> Dict[str, Any]:
    """Compute AI vs. Teacher calibration metrics across paired Writing/Speaking responses."""
    query = (
        db.query(
            TestResponse,
            TestAttempt,
            Test,
            QuestionBank,
            User.first_name,
            User.last_name,
        )
        .join(TestAttempt, TestAttempt.id == TestResponse.attempt_id)
        .join(Test, Test.id == TestAttempt.test_id)
        .join(QuestionBank, QuestionBank.id == TestResponse.question_id)
        .outerjoin(User, User.id == TestAttempt.student_id)
        .filter(
            TestAttempt.deleted_at.is_(None),
            Test.deleted_at.is_(None),
            TestResponse.ai_band_score.isnot(None),
            TestResponse.teacher_band_score.isnot(None),
            QuestionBank.question_type.in_(list(_WRITING_TYPES) + list(_SPEAKING_TYPES)),
        )
    )

    if skill == "writing":
        query = query.filter(QuestionBank.question_type.in_(list(_WRITING_TYPES)))
    elif skill == "speaking":
        query = query.filter(QuestionBank.question_type.in_(list(_SPEAKING_TYPES)))

    if test_id:
        query = query.filter(Test.id == test_id)
    if class_id:
        query = query.filter(Test.class_id == class_id)
    if date_from:
        query = query.filter(TestAttempt.graded_at >= date_from)
    if date_to:
        query = query.filter(TestAttempt.graded_at <= date_to)

    if scope_user_id:
        if managed_class_ids:
            query = query.filter(
                or_(Test.created_by == scope_user_id, Test.class_id.in_(managed_class_ids))
            )
        else:
            query = query.filter(Test.created_by == scope_user_id)

    rows = query.order_by(TestAttempt.graded_at.desc().nullslast()).all()

    overall_pairs: List[Tuple[float, float]] = []
    skill_pairs: Dict[str, List[Tuple[float, float]]] = {"writing": [], "speaking": []}
    criterion_pairs: Dict[str, Dict[str, List[Tuple[float, float]]]] = {
        "writing": {key: [] for key, _, _ in _WRITING_CRITERIA},
        "speaking": {key: [] for key, _, _ in _SPEAKING_CRITERIA},
    }
    bucket_order = ["<= -1.5", "-1.0", "-0.5", "0.0", "+0.5", "+1.0", ">= +1.5"]
    delta_buckets: Dict[str, int] = {b: 0 for b in bucket_order}

    outliers: List[Dict[str, Any]] = []
    records: List[Dict[str, Any]] = []

    for resp, att, test_obj, qb, first_name, last_name in rows:
        q_type_val = qb.question_type.value if hasattr(qb.question_type, "value") else str(qb.question_type)
        row_skill = "writing" if qb.question_type in _WRITING_TYPES else "speaking"
        ai_band = float(resp.ai_band_score)
        teacher_band = float(resp.teacher_band_score)
        delta = round(ai_band - teacher_band, 2)

        overall_pairs.append((ai_band, teacher_band))
        skill_pairs[row_skill].append((ai_band, teacher_band))
        delta_buckets[_delta_bucket(delta)] += 1

        specs = _WRITING_CRITERIA if row_skill == "writing" else _SPEAKING_CRITERIA
        ai_rubric_clean: Dict[str, float] = {}
        teacher_rubric_clean: Dict[str, float] = {}
        for c_key, _, aliases in specs:
            a_c = _extract_criterion(resp.ai_rubric_scores, aliases)
            t_c = _extract_criterion(resp.teacher_rubric_scores, aliases)
            if a_c is not None:
                ai_rubric_clean[c_key] = a_c
            if t_c is not None:
                teacher_rubric_clean[c_key] = t_c
            if a_c is not None and t_c is not None:
                criterion_pairs[row_skill][c_key].append((a_c, t_c))

        student_name = f"{first_name or ''} {last_name or ''}".strip() or "N/A"
        graded_at_iso = att.graded_at.isoformat() if att.graded_at else None

        if abs(delta) >= 1.0 - 1e-6:
            outliers.append({
                "attempt_id": str(att.id),
                "test_id": str(test_obj.id),
                "test_title": test_obj.title,
                "question_id": str(qb.id),
                "student_name": student_name,
                "skill": row_skill,
                "question_type": q_type_val,
                "ai_band": ai_band,
                "teacher_band": teacher_band,
                "delta": delta,
                "graded_at": graded_at_iso,
            })

        if len(records) < 500:
            records.append({
                "attempt_id": str(att.id),
                "test_id": str(test_obj.id),
                "test_title": test_obj.title,
                "question_id": str(qb.id),
                "student_name": student_name,
                "skill": row_skill,
                "question_type": q_type_val,
                "ai_band": ai_band,
                "teacher_band": teacher_band,
                "delta": delta,
                "ai_rubric": ai_rubric_clean,
                "teacher_rubric": teacher_rubric_clean,
                "graded_at": graded_at_iso,
            })

    outliers.sort(key=lambda item: abs(item["delta"]), reverse=True)

    by_criterion: Dict[str, List[Dict[str, Any]]] = {"writing": [], "speaking": []}
    for sk, specs in (("writing", _WRITING_CRITERIA), ("speaking", _SPEAKING_CRITERIA)):
        for c_key, c_label, _ in specs:
            metrics = compute_pair_metrics(criterion_pairs[sk][c_key])
            by_criterion[sk].append({
                "criterion_key": c_key,
                "label": c_label,
                **metrics,
            })

    return {
        "overall": compute_pair_metrics(overall_pairs),
        "by_skill": {
            "writing": compute_pair_metrics(skill_pairs["writing"]),
            "speaking": compute_pair_metrics(skill_pairs["speaking"]),
        },
        "by_criterion": by_criterion,
        "delta_distribution": [
            {"bucket": b, "count": delta_buckets[b]} for b in bucket_order
        ],
        "outliers": outliers[:50],
        "records": records,
    }
