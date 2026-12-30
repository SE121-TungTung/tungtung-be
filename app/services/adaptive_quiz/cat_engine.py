"""Computerized Adaptive Testing (CAT) Engine with 3PL Item Response Theory (IRT).

Implements:
1. 3-Parameter Logistic (3PL) model with standard scaling constant D = 1.702
   (normal-ogive approximation, Lord & Novick) for probability and Fisher information.
2. Bayesian Expected A Posteriori (EAP) estimation for early items and edge cases
   (all correct / all wrong).
3. Maximum Likelihood Estimation (MLE) via Newton-Raphson with step-limiting
   and domain clamping.
4. Fisher Information selection with Randomesque Exposure Control (top-k weighted)
   and Content Balancing penalties (question type, passage, skill area).
5. Blueprint-driven skill balancing for mixed/placement sessions and per-skill
   ability breakdown via EAP.
6. Conversion from theta logit scale to estimated IELTS Band.
7. Stopping condition verification (SE threshold or max items).
"""

import math
import random
from typing import Dict, List, Optional, Set, Tuple, Any


# Default configuration
IRT_D: float = 1.702
DEFAULT_CLAMP_RANGE: Tuple[float, float] = (-4.0, 4.0)
DEFAULT_SE_THRESHOLD: float = 0.30
DEFAULT_MAX_ITEMS: int = 20
DEFAULT_MIN_ITEMS: int = 5
EAP_THRESHOLD_ITEMS: int = 5
CONTENT_BALANCE_PENALTY: float = 0.55
EXPOSURE_RELATIVE_FLOOR: float = 0.70

VALID_SINGLE_SKILLS: Tuple[str, ...] = ("reading", "listening", "grammar", "vocabulary")
VALID_SESSION_SKILLS: Tuple[str, ...] = VALID_SINGLE_SKILLS + ("mixed",)

PLACEMENT_BLUEPRINT: Dict[str, float] = {
    "reading": 0.3,
    "listening": 0.3,
    "grammar": 0.2,
    "vocabulary": 0.2,
}


def _item_attr(item: Any, *keys: str, default: Any = None) -> Any:
    """Safely read the first available attribute/key from a dict or ORM object."""
    if isinstance(item, dict):
        for key in keys:
            if key in item and item[key] is not None:
                return item[key]
        return default
    for key in keys:
        val = getattr(item, key, None)
        if val is not None:
            return val
    return default


def _enum_str(val: Any) -> Optional[str]:
    if val is None:
        return None
    return str(val.value if hasattr(val, "value") else val).strip().lower() or None


def extract_passage_key(item: Any) -> Optional[str]:
    """Derive a stable passage/stimulus key for content balancing."""
    direct = _item_attr(item, "passage_key", "passage_title")
    if direct:
        return str(direct).strip().lower()
    meta = _item_attr(item, "extra_metadata")
    if isinstance(meta, dict):
        title = meta.get("passage_title") or meta.get("topic")
        if title:
            return str(title).strip().lower()
    test_questions = _item_attr(item, "test_questions")
    if test_questions:
        try:
            tq = test_questions[0]
            group = getattr(tq, "group", None)
            part = getattr(group, "part", None) if group else None
            passage = getattr(part, "passage", None) if part else None
            if passage is not None:
                return str(getattr(passage, "id", None) or getattr(passage, "title", "")) or None
        except Exception:
            return None
    return None


def p_correct(theta: float, a: float, b: float, c: float) -> float:
    """Calculate probability of a correct response under the 3PL IRT model.

    P(theta) = c + (1 - c) / (1 + exp(-D * a * (theta - b)))
    with D = 1.702 (normal-ogive scaling constant).
    """
    z = IRT_D * a * (theta - b)
    if z < -40.0:
        return float(c)
    if z > 40.0:
        return 1.0
    exp_term = math.exp(-z)
    return float(c + (1.0 - c) / (1.0 + exp_term))


def fisher_information(theta: float, a: float, b: float, c: float) -> float:
    """Calculate Fisher Information I(theta) for a single item under 3PL.

    I(theta) = (P'(theta))^2 / (P(theta) * (1 - P(theta)))
    where P'(theta) = D * a * (P - c) * (1 - P) / (1 - c).
    """
    p = p_correct(theta, a, b, c)
    q = 1.0 - p
    denom_c = 1.0 - c
    if denom_c <= 0.0 or p * q <= 1e-12:
        return 0.0

    p_prime = IRT_D * a * (p - c) * q / denom_c
    info = (p_prime ** 2) / (p * q)
    return max(0.0, float(info))


def estimate_theta_eap(
    responses: List[Dict[str, Any]],
    prior_mean: float = 0.0,
    prior_sd: float = 1.0,
    quad_points: int = 41,
    clamp_range: Tuple[float, float] = DEFAULT_CLAMP_RANGE,
) -> Tuple[float, float]:
    """Bayesian Expected A Posteriori (EAP) ability estimation.

    Numerically stable against all-correct or all-wrong response vectors.
    Uses standard normal prior over the quadrature grid.
    """
    if not responses:
        return prior_mean, prior_sd

    lower, upper = clamp_range
    step = (upper - lower) / (quad_points - 1)
    grid = [lower + i * step for i in range(quad_points)]

    log_priors = [
        -0.5 * ((theta - prior_mean) / prior_sd) ** 2
        for theta in grid
    ]

    log_posteriors = []
    for theta, log_prior in zip(grid, log_priors):
        log_lik = 0.0
        for r in responses:
            p = p_correct(theta, float(r["a"]), float(r["b"]), float(r["c"]))
            p = min(max(p, 1e-10), 1.0 - 1e-10)
            if r["is_correct"]:
                log_lik += math.log(p)
            else:
                log_lik += math.log(1.0 - p)
        log_posteriors.append(log_prior + log_lik)

    max_log_post = max(log_posteriors)
    weights = [math.exp(lp - max_log_post) for lp in log_posteriors]
    total_weight = sum(weights)

    if total_weight <= 0.0:
        return prior_mean, prior_sd

    normalized_weights = [w / total_weight for w in weights]
    theta_eap = sum(theta * w for theta, w in zip(grid, normalized_weights))
    variance = sum(((theta - theta_eap) ** 2) * w for theta, w in zip(grid, normalized_weights))
    se = math.sqrt(max(variance, 1e-6))

    theta_clamped = max(lower, min(upper, theta_eap))
    return round(theta_clamped, 4), round(se, 4)


def estimate_theta_mle(
    theta_init: float,
    responses: List[Dict[str, Any]],
    max_iter: int = 30,
    tol: float = 1e-5,
    clamp_range: Tuple[float, float] = DEFAULT_CLAMP_RANGE,
) -> Tuple[float, float]:
    """Maximum Likelihood Estimation (MLE) of theta via Newton-Raphson.

    Includes step-limiting (|delta| <= 1.0) and range clamping.
    """
    if not responses:
        return theta_init, 999.0

    lower, upper = clamp_range
    theta = max(lower, min(upper, theta_init))

    for _ in range(max_iter):
        l1 = 0.0
        l2 = 0.0

        for r in responses:
            a = float(r["a"])
            b = float(r["b"])
            c = float(r["c"])
            u = 1.0 if r["is_correct"] else 0.0

            p = p_correct(theta, a, b, c)
            q = 1.0 - p
            denom_c = 1.0 - c
            if denom_c <= 0.0 or p * q <= 1e-12:
                continue

            p_prime = IRT_D * a * (p - c) * q / denom_c
            l1 += p_prime * (u - p) / (p * q)
            l2 -= (p_prime ** 2) / (p * q)

        if abs(l1) < tol or abs(l2) < 1e-12:
            break

        delta = -l1 / l2
        delta = max(-1.0, min(1.0, delta))
        theta += delta
        theta = max(lower, min(upper, theta))

    total_info = sum(
        fisher_information(theta, float(r["a"]), float(r["b"]), float(r["c"]))
        for r in responses
    )
    posterior_precision = 1.0 + total_info
    se = 1.0 / math.sqrt(posterior_precision) if posterior_precision > 0.0 else 1.0

    return round(theta, 4), round(se, 4)


def update_theta(
    current_theta: float,
    responses: List[Dict[str, Any]],
    clamp_range: Tuple[float, float] = DEFAULT_CLAMP_RANGE,
) -> Tuple[float, float]:
    """Hybrid ability update: EAP for first 5 items or homogeneous responses, regularized MLE/EAP thereafter."""
    if not responses:
        return current_theta, 1.0

    correct_count = sum(1 for r in responses if r["is_correct"])
    total_count = len(responses)

    eap_theta, eap_se = estimate_theta_eap(
        responses, prior_mean=0.0, prior_sd=1.0, clamp_range=clamp_range
    )

    if total_count <= EAP_THRESHOLD_ITEMS or correct_count == 0 or correct_count == total_count:
        return eap_theta, eap_se

    mle_theta, mle_se = estimate_theta_mle(eap_theta, responses, clamp_range=clamp_range)

    if (
        mle_se >= 1.0
        or math.isnan(mle_se)
        or math.isnan(mle_theta)
        or abs(mle_theta - eap_theta) > 1.2
    ):
        return eap_theta, min(eap_se, mle_se)

    return mle_theta, min(mle_se, eap_se)


def _content_balance_multiplier(
    candidate_type: Optional[str],
    candidate_passage: Optional[str],
    candidate_skill: Optional[str],
    recent_items: List[Dict[str, Any]],
) -> float:
    """Apply multiplicative penalty (0.55) to discourage consecutive repeats."""
    if not recent_items:
        return 1.0

    multiplier = 1.0

    if candidate_type and len(recent_items) >= 2:
        last_two_types = [_enum_str(r.get("question_type")) for r in recent_items[-2:]]
        if all(t == candidate_type for t in last_two_types):
            multiplier *= CONTENT_BALANCE_PENALTY

    if candidate_passage:
        last_passage = recent_items[-1].get("passage_key")
        if last_passage and str(last_passage).strip().lower() == candidate_passage:
            multiplier *= CONTENT_BALANCE_PENALTY

    if candidate_skill and len(recent_items) >= 2:
        last_two_skills = [_enum_str(r.get("skill_area")) for r in recent_items[-2:]]
        if all(s == candidate_skill for s in last_two_skills):
            multiplier *= CONTENT_BALANCE_PENALTY

    return multiplier


def select_next_question(
    current_theta: float,
    candidates: List[Dict[str, Any]],
    used_question_ids: Optional[List[str]] = None,
    recent_items: Optional[List[Dict[str, Any]]] = None,
    top_k: int = 3,
    rng: Optional[random.Random] = None,
) -> Optional[Tuple[Any, float]]:
    """Select next question maximizing Fisher Information with Exposure Control & Content Balancing.

    1. Filter out used questions.
    2. Compute raw Fisher Information I(theta) for each candidate.
    3. Apply content balancing penalty (×0.55) based on `recent_items` (newest last):
       - Same `question_type` as both of the last 2 items
       - Same `passage_key` as the last item (non-null)
       - Same `skill_area` as both of the last 2 items
    4. Randomesque exposure control: take top-k candidates by effective info,
       drop candidates below 70% of the best effective info, and pick randomly
       with probability proportional to effective info.
    5. Return (selected_item, raw_fisher_info).
    """
    used_set = set(str(qid) for qid in (used_question_ids or []))
    recent = recent_items or []

    scored: List[Tuple[float, float, str, Any]] = []
    for item in candidates:
        item_id = str(_item_attr(item, "id"))
        if item_id in used_set:
            continue

        a = float(_item_attr(item, "irt_discrimination", "a", default=1.0))
        b = float(_item_attr(item, "irt_difficulty", "b", default=0.0))
        c = float(_item_attr(item, "irt_guessing", "c", default=0.25))

        raw_info = fisher_information(current_theta, a, b, c)
        cand_type = _enum_str(_item_attr(item, "question_type"))
        cand_passage = extract_passage_key(item)
        cand_skill = _enum_str(_item_attr(item, "skill_area"))

        mult = _content_balance_multiplier(cand_type, cand_passage, cand_skill, recent)
        eff_info = raw_info * mult
        scored.append((eff_info, raw_info, item_id, item))

    if not scored:
        return None

    # Sort descending by effective info; deterministic tie-break by smaller ID string
    scored.sort(key=lambda t: (-t[0], t[2]))

    k = max(1, int(top_k))
    top_candidates = scored[:k]
    best_eff = top_candidates[0][0]

    if best_eff <= 0.0 or k == 1 or len(top_candidates) == 1:
        _, raw_info, _, chosen = top_candidates[0]
        return chosen, round(raw_info, 6)

    floor = best_eff * EXPOSURE_RELATIVE_FLOOR
    eligible = [entry for entry in top_candidates if entry[0] >= floor]
    if len(eligible) == 1:
        _, raw_info, _, chosen = eligible[0]
        return chosen, round(raw_info, 6)

    generator = rng or random.Random()
    weights = [entry[0] for entry in eligible]
    chosen_entry = generator.choices(eligible, weights=weights, k=1)[0]
    _, raw_info, _, chosen = chosen_entry
    return chosen, round(raw_info, 6)


def choose_skill_by_blueprint(
    counts: Dict[str, int],
    blueprint: Dict[str, float],
    available: Set[str],
) -> str:
    """Choose the next skill with the largest deficit relative to blueprint quota.

    Only considers skills present in `available`. Deterministic tie-break by skill name.
    """
    candidates = [s for s in blueprint.keys() if s in available]
    if not candidates:
        candidates = sorted(available)
    if not candidates:
        raise ValueError("No available skills with non-empty question pool.")

    total_answered = sum(max(0, counts.get(s, 0)) for s in blueprint.keys())
    target_total = total_answered + 1

    # Largest deficit = (blueprint_share * target_total) - current_count
    def _sort_key(skill: str) -> Tuple[float, str]:
        deficit = blueprint.get(skill, 0.0) * target_total - counts.get(skill, 0)
        return (-deficit, skill)

    candidates.sort(key=_sort_key)
    return candidates[0]


def estimate_skill_breakdown(
    responses_with_skill: List[Dict[str, Any]],
) -> Dict[str, Dict[str, Any]]:
    """Compute per-skill ability estimate using EAP.

    Args:
        responses_with_skill: List of dicts with keys 'skill_area', 'a', 'b', 'c', 'is_correct'.

    Returns:
        Dict mapping skill_area -> {"theta": float, "se": float, "band": float, "n": int}.
    """
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for r in responses_with_skill:
        skill = _enum_str(r.get("skill_area")) or "unknown"
        grouped.setdefault(skill, []).append(r)

    breakdown: Dict[str, Dict[str, Any]] = {}
    for skill, items in sorted(grouped.items()):
        th, se = estimate_theta_eap(items)
        breakdown[skill] = {
            "theta": th,
            "se": se,
            "band": theta_to_band(th),
            "n": len(items),
        }
    return breakdown


def theta_to_band(theta: float) -> float:
    """Convert latent ability theta to estimated IELTS Band according to spec."""
    if theta < -2.5:
        return 3.5
    elif theta < -1.5:
        return 4.5
    elif theta < -0.5:
        return 5.5
    elif theta < 0.5:
        return 6.5
    elif theta < 1.5:
        return 7.5
    elif theta < 2.5:
        return 8.5
    else:
        return 9.0


def is_stopping_condition_met(
    se_current: float,
    items_administered: int,
    max_items: int = DEFAULT_MAX_ITEMS,
    min_items: int = DEFAULT_MIN_ITEMS,
    se_threshold: float = DEFAULT_SE_THRESHOLD,
) -> Tuple[bool, Optional[str]]:
    """Check if the adaptive testing session should terminate."""
    if items_administered >= max_items:
        return True, "max_items"

    if items_administered >= min_items and se_current < se_threshold:
        return True, "se_threshold"

    return False, None
