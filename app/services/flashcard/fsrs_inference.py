"""FSRS Phase 3: Exposure-only telemetry, Quick Check stratified sampling,
logistic recall inference (never infers Easy), implicit grading, and
plain-Vietnamese student UX formatters.

Zero database dependencies — pure deterministic logic for easy unit testing.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence
from uuid import UUID

from app.models.flashcard import Rating, ReviewState
from app.services.flashcard.fsrs_engine import FSRSEngine

_fsrs = FSRSEngine()

# Logistic regression prior weights for recall probability P(remember)
# calibrated for Vietnamese EFL learners in FlipCard exposure mode.
W0_INTERCEPT = 0.65
W1_LOG_DWELL = 0.22        # slight positive for thoughtful reading (saturates via log1p)
W2_RETRIEVABILITY = 1.65   # strong positive when current FSRS R is high
W3_DIFFICULTY = -0.28      # harder card lowers recall probability
W4_REPLAYS = -0.22         # many audio replays signal uncertainty
W5_HINT_OPENED = -0.85     # opening hint strongly signals hesitation
W6_WENT_BACK = -0.55       # going back to re-check signals weaker recall

EASY_INFER_THRESHOLD_FORBIDDEN = True  # Documented safety invariant: NEVER infer Rating.EASY
GOOD_PROB_THRESHOLD = 0.85
HARD_PROB_THRESHOLD = 0.60


@dataclass(frozen=True)
class ExposureSignal:
    card_id: UUID
    dwell_ms: int = 0
    audio_replays: int = 0
    hint_opened: bool = False
    went_back: bool = False


@dataclass(frozen=True)
class QuickCheckOutcome:
    card_id: UUID
    is_correct: bool
    response_ms: int
    hint_opened: bool = False


@dataclass(frozen=True)
class CardStateSnapshot:
    state: ReviewState = ReviewState.NEW
    stability: float = 0.0
    difficulty: float = 5.0
    last_review_date: Optional[datetime] = None
    lapses: int = 0
    reps: int = 0


@dataclass(frozen=True)
class InferredDecision:
    card_id: UUID
    predicted_prob: float
    rating: Optional[Rating]
    should_advance_fsrs: bool
    short_term_requeue: bool


def _sigmoid(x: float) -> float:
    x_clamped = max(-20.0, min(20.0, x))
    return 1.0 / (1.0 + math.exp(-x_clamped))


def estimate_current_retrievability(
    snapshot: CardStateSnapshot,
    now: Optional[datetime] = None,
) -> float:
    """Compute current FSRS retrievability R in [0, 1]."""
    if snapshot.state == ReviewState.NEW or snapshot.stability <= 0:
        return 0.50
    ref_now = now or datetime.now(timezone.utc)
    if snapshot.last_review_date is None:
        return 0.85
    last_dt = snapshot.last_review_date
    if last_dt.tzinfo is None and ref_now.tzinfo is not None:
        last_dt = last_dt.replace(tzinfo=timezone.utc)
    elif last_dt.tzinfo is not None and ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)
    elapsed_days = max(0.0, (ref_now - last_dt).total_seconds() / 86400.0)
    return max(0.0, min(1.0, _fsrs._forgetting_curve(elapsed_days, snapshot.stability)))


def grade_implicit_attempt(
    is_correct: bool,
    response_ms: int,
    hint_opened: bool = False,
) -> Rating:
    """Map objective answer outcome + response latency + hint usage to FSRS Rating.

    - wrong                          -> Rating.AGAIN
    - correct, slow (>8s) or hint    -> Rating.HARD
    - correct, fast (<3s) & no hint  -> Rating.EASY
    - otherwise                      -> Rating.GOOD
    """
    if not is_correct:
        return Rating.AGAIN
    if response_ms > 8000 or hint_opened:
        return Rating.HARD
    if response_ms < 3000 and not hint_opened:
        return Rating.EASY
    return Rating.GOOD


def select_quick_check_cards(
    exposures: Sequence[ExposureSignal],
    card_states: Mapping[UUID, CardStateSnapshot],
) -> List[UUID]:
    """Select ~20% stratified sample (min 3, max 6, bounded by session size).

    Stratified priority:
      1. New cards (never reviewed or state == NEW)
      2. Hesitant cards (hint_opened, audio_replays >= 2, went_back, or highest dwell_ms)
      3. At least 1 'looks easy' calibration anchor (review card with lowest dwell & no hint)
      4. Fill remaining slots up to target k
    """
    if not exposures:
        return []

    # Deduplicate preserving last exposure per card_id
    by_id: Dict[UUID, ExposureSignal] = {}
    for sig in exposures:
        by_id[sig.card_id] = sig
    unique_sigs = list(by_id.values())
    total = len(unique_sigs)
    target_k = min(total, max(3, min(6, round(total * 0.20))))

    selected: List[UUID] = []
    selected_set: set[UUID] = set()

    def _add(card_id: UUID) -> None:
        if len(selected) < target_k and card_id not in selected_set:
            selected.append(card_id)
            selected_set.add(card_id)

    def _is_new(sig: ExposureSignal) -> bool:
        snap = card_states.get(sig.card_id)
        return snap is None or snap.state == ReviewState.NEW or snap.reps == 0

    def _hesitation_score(sig: ExposureSignal) -> float:
        return (
            (3.0 if sig.hint_opened else 0.0)
            + (2.0 if sig.went_back else 0.0)
            + (1.5 if sig.audio_replays >= 2 else 0.0)
            + min(sig.dwell_ms, 20000) / 5000.0
        )

    # Stratum 3 anchor reserved early when we have room so we calibrate easy items too
    easy_candidates = [
        sig
        for sig in unique_sigs
        if not _is_new(sig)
        and not sig.hint_opened
        and not sig.went_back
        and sig.audio_replays < 2
    ]
    easy_anchor: Optional[ExposureSignal] = None
    if easy_candidates and target_k >= 3:
        easy_anchor = min(easy_candidates, key=lambda s: s.dwell_ms)

    # Stratum 1: New cards (prefer higher dwell/hesitation within new cards)
    new_cards = sorted(
        [s for s in unique_sigs if _is_new(s)],
        key=_hesitation_score,
        reverse=True,
    )
    new_quota = max(1, target_k // 2) if easy_anchor else target_k
    for sig in new_cards[:new_quota]:
        _add(sig.card_id)

    # Stratum 2: Hesitant / slow cards
    hesitant_cards = sorted(
        [
            s
            for s in unique_sigs
            if s.card_id not in selected_set
            and (easy_anchor is None or s.card_id != easy_anchor.card_id)
            and (s.hint_opened or s.went_back or s.audio_replays >= 2 or s.dwell_ms >= 4000)
        ],
        key=_hesitation_score,
        reverse=True,
    )
    hesitant_limit = target_k - (1 if easy_anchor else 0)
    for sig in hesitant_cards:
        if len(selected) >= hesitant_limit:
            break
        _add(sig.card_id)

    # Stratum 3: Easy anchor for session calibration
    if easy_anchor is not None:
        _add(easy_anchor.card_id)

    # Fill any remaining slots (prefer highest hesitation first)
    remaining = sorted(
        [s for s in unique_sigs if s.card_id not in selected_set],
        key=_hesitation_score,
        reverse=True,
    )
    for sig in remaining:
        _add(sig.card_id)

    return selected


def predict_recall_probability(
    dwell_ms: int,
    current_r: float,
    difficulty: float,
    replays: int,
    hint_opened: bool,
    went_back: bool,
    session_offset: float = 0.0,
) -> float:
    """Logistic model predicting P(remember) in (0, 1)."""
    dwell_sec = max(0.0, min(dwell_ms, 60000) / 1000.0)
    # Very brief glance (< 0.8s) slightly reduces confidence unless R is already high
    dwell_term = math.log1p(dwell_sec) if dwell_sec >= 0.8 else -0.45
    logit = (
        W0_INTERCEPT
        + W1_LOG_DWELL * dwell_term
        + W2_RETRIEVABILITY * max(0.0, min(1.0, current_r))
        + W3_DIFFICULTY * (max(1.0, min(10.0, difficulty)) - 5.0)
        + W4_REPLAYS * max(0, min(replays, 6))
        + W5_HINT_OPENED * (1.0 if hint_opened else 0.0)
        + W6_WENT_BACK * (1.0 if went_back else 0.0)
        + session_offset
    )
    return round(_sigmoid(logit), 4)


def compute_session_offset(
    exposures_by_id: Mapping[UUID, ExposureSignal],
    outcomes: Sequence[QuickCheckOutcome],
    card_states: Mapping[UUID, CardStateSnapshot],
    now: Optional[datetime] = None,
) -> float:
    """Calibrate learner session offset from residuals of asked Quick Check cards."""
    if not outcomes:
        return 0.0

    residuals: List[float] = []
    for out in outcomes:
        sig = exposures_by_id.get(out.card_id) or ExposureSignal(card_id=out.card_id)
        snap = card_states.get(out.card_id) or CardStateSnapshot()
        current_r = estimate_current_retrievability(snap, now=now)
        p_base = predict_recall_probability(
            dwell_ms=sig.dwell_ms,
            current_r=current_r,
            difficulty=snap.difficulty,
            replays=sig.audio_replays,
            hint_opened=sig.hint_opened,
            went_back=sig.went_back,
            session_offset=0.0,
        )
        if not out.is_correct:
            observed = 0.0
        elif out.response_ms > 8000 or out.hint_opened:
            observed = 0.7
        else:
            observed = 1.0
        residuals.append(observed - p_base)

    avg_residual = sum(residuals) / len(residuals)
    return round(max(-1.5, min(1.5, avg_residual * 2.5)), 4)


def infer_unasked_cards(
    unasked_exposures: Sequence[ExposureSignal],
    card_states: Mapping[UUID, CardStateSnapshot],
    session_offset: float,
    now: Optional[datetime] = None,
) -> List[InferredDecision]:
    """Infer FSRS action for cards NOT asked in Quick Check.

    Safety invariants:
      - NEVER infers Rating.EASY.
      - p >= 0.85        -> Rating.GOOD (advance FSRS, no requeue)
      - 0.60 <= p < 0.85 -> Rating.HARD (conservative advance, no requeue)
      - p < 0.60         -> None (DO NOT advance stability/interval; short_term_requeue=True)
    """
    decisions: List[InferredDecision] = []
    for sig in unasked_exposures:
        snap = card_states.get(sig.card_id) or CardStateSnapshot()
        current_r = estimate_current_retrievability(snap, now=now)
        p = predict_recall_probability(
            dwell_ms=sig.dwell_ms,
            current_r=current_r,
            difficulty=snap.difficulty,
            replays=sig.audio_replays,
            hint_opened=sig.hint_opened,
            went_back=sig.went_back,
            session_offset=session_offset,
        )
        if p >= GOOD_PROB_THRESHOLD:
            decisions.append(
                InferredDecision(
                    card_id=sig.card_id,
                    predicted_prob=p,
                    rating=Rating.GOOD,
                    should_advance_fsrs=True,
                    short_term_requeue=False,
                )
            )
        elif p >= HARD_PROB_THRESHOLD:
            decisions.append(
                InferredDecision(
                    card_id=sig.card_id,
                    predicted_prob=p,
                    rating=Rating.HARD,
                    should_advance_fsrs=True,
                    short_term_requeue=False,
                )
            )
        else:
            decisions.append(
                InferredDecision(
                    card_id=sig.card_id,
                    predicted_prob=p,
                    rating=None,
                    should_advance_fsrs=False,
                    short_term_requeue=True,
                )
            )
    return decisions


def format_student_memory_summary(
    state: Optional[ReviewState | str],
    stability: float,
    difficulty: float,
    due_date: Optional[datetime],
    last_review_date: Optional[datetime],
    lapses: int = 0,
    short_term_requeue: bool = False,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Return plain-Vietnamese UX summary hiding FSRS jargon (S/D/R)."""
    ref_now = now or datetime.now(timezone.utc)
    state_val = state.value if hasattr(state, "value") else (str(state) if state else "new")

    snap = CardStateSnapshot(
        state=ReviewState(state_val) if state_val in {e.value for e in ReviewState} else ReviewState.NEW,
        stability=stability or 0.0,
        difficulty=difficulty if difficulty and difficulty > 0 else 5.0,
        last_review_date=last_review_date,
        lapses=lapses or 0,
    )
    retention = estimate_current_retrievability(snap, now=ref_now)
    retention_pct = int(round(retention * 100)) if state_val != "new" else None
    is_difficult = (difficulty >= 7.0) or (lapses >= 2)

    interval_days = 0
    if due_date is not None:
        d_dt = due_date if due_date.tzinfo is not None else due_date.replace(tzinfo=timezone.utc)
        r_dt = ref_now if ref_now.tzinfo is not None else ref_now.replace(tzinfo=timezone.utc)
        diff_sec = (d_dt - r_dt).total_seconds()
        interval_days = max(0, int(round(diff_sec / 86400.0)))
        date_str = d_dt.strftime("%d/%m")
    else:
        date_str = ""

    if short_term_requeue:
        status_label_vi = "Cần ôn lại sớm"
        next_review_label_vi = "Sẽ đưa lại vào phiên ôn tiếp theo để bạn nhớ chắc hơn"
    elif state_val == "new":
        status_label_vi = "Từ mới"
        next_review_label_vi = "Chưa có lịch ôn — làm kiểm tra nhanh để xếp lịch"
    elif state_val == "relearning":
        status_label_vi = "Đang ôn lại"
        next_review_label_vi = (
            f"Sẽ nhắc ôn lại vào {date_str} (sau {max(1, interval_days)} ngày)"
            if date_str
            else "Sẽ nhắc ôn lại sớm"
        )
    elif state_val == "learning":
        status_label_vi = "Đang làm quen"
        next_review_label_vi = (
            f"Sẽ nhắc ôn lại vào {date_str} (sau {max(1, interval_days)} ngày)"
            if date_str
            else "Sẽ nhắc ôn lại sớm"
        )
    else:
        status_label_vi = "Từ khó với bạn" if is_difficult else "Đã nhớ"
        if date_str and interval_days > 0:
            next_review_label_vi = f"Đã nhớ — sẽ nhắc ôn lại vào {date_str} (sau {interval_days} ngày)"
        elif date_str:
            next_review_label_vi = f"Đến hạn ôn hôm nay ({date_str})"
        else:
            next_review_label_vi = "Sẽ nhắc ôn định kỳ để bạn không quên"

    return {
        "retention_pct": retention_pct,
        "status_label_vi": status_label_vi,
        "next_review_label_vi": next_review_label_vi,
        "is_difficult": is_difficult,
        "interval_days": interval_days,
    }
