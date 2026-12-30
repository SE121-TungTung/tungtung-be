"""Unit tests for Cluster B Phase 3: FSRS engine, inference, reminder worker,
flashcard service (exposure-only, quick check, implicit grading, mistake->card),
and CAT wrong-answer mistake persistence.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from app.core.exceptions import APIException
from app.models.flashcard import Rating, ReviewState
from app.schemas.flashcard.flashcard import (
    FlashcardCreate,
    FlashcardDeckCreate,
    FlashcardDeckUpdate,
    FlashcardUpdate,
    ImportFromVocabularyRequest,
    ReviewSubmitRequest,
)
from app.services.flashcard.flashcard_service import (
    FlashcardCardService,
    FlashcardDeckService,
    FlashcardReviewService,
    FlashcardStatsService,
)
from app.services.flashcard.fsrs_engine import DESIRED_RETENTION, FSRSEngine
from app.services.flashcard.fsrs_inference import (
    CardStateSnapshot,
    ExposureSignal,
    QuickCheckOutcome,
    compute_session_offset,
    estimate_current_retrievability,
    format_student_memory_summary,
    grade_implicit_attempt,
    infer_unasked_cards,
    predict_recall_probability,
    select_quick_check_cards,
)
from app.services.flashcard.fsrs_reminder_service import (
    _clear_memory_dedupe,
    get_reminder_slot,
    send_daily_fsrs_reminders,
    send_daily_fsrs_reminders_async,
)


# ---------------------------------------------------------------------------
# FSRSEngine tests
# ---------------------------------------------------------------------------


def test_fsrs_engine_desired_retention_and_new_cards():
    engine = FSRSEngine()
    now = datetime(2026, 12, 29, 8, 0, tzinfo=timezone.utc)
    assert DESIRED_RETENTION == 0.90

    intervals = {}
    for rating in (Rating.AGAIN, Rating.HARD, Rating.GOOD, Rating.EASY):
        state, s, d, r, lapses, reps, due = engine.calculate_next_review(
            rating=rating,
            state=ReviewState.NEW,
            stability=0.0,
            difficulty=0.0,
            retrievability=0.0,
            lapses=0,
            reps=0,
            last_review_date=None,
            now=now,
        )
        assert reps == 1
        assert s > 0
        assert 1.0 <= d <= 10.0
        assert r == 1.0
        intervals[rating] = (due - now).days

    assert intervals[Rating.AGAIN] <= intervals[Rating.HARD] <= intervals[Rating.GOOD] <= intervals[Rating.EASY]


def test_fsrs_engine_review_recall_and_forget():
    engine = FSRSEngine()
    now = datetime(2026, 12, 29, 8, 0, tzinfo=timezone.utc)
    last = now - timedelta(days=5)

    state_good, s_good, d_good, r_good, lapses_good, reps_good, due_good = engine.calculate_next_review(
        rating=Rating.GOOD,
        state=ReviewState.REVIEW,
        stability=4.14,
        difficulty=5.0,
        retrievability=0.9,
        lapses=0,
        reps=2,
        last_review_date=last,
        now=now,
    )
    assert state_good == ReviewState.REVIEW
    assert s_good > 4.14
    assert reps_good == 3
    assert lapses_good == 0
    assert due_good > now

    state_again, s_again, _, _, lapses_again, reps_again, _ = engine.calculate_next_review(
        rating=Rating.AGAIN,
        state=ReviewState.REVIEW,
        stability=10.0,
        difficulty=5.0,
        retrievability=0.9,
        lapses=0,
        reps=3,
        last_review_date=last,
        now=now,
    )
    assert state_again == ReviewState.RELEARNING
    assert s_again <= 10.0
    assert lapses_again == 1
    assert reps_again == 4
    assert engine._forgetting_curve(5, 0) == 0.0
    assert engine._rating_to_int(Rating.EASY) == 4


# ---------------------------------------------------------------------------
# FSRS Inference tests
# ---------------------------------------------------------------------------


def test_grade_implicit_attempt_all_branches():
    assert grade_implicit_attempt(False, 1000, False) == Rating.AGAIN
    assert grade_implicit_attempt(True, 9500, False) == Rating.HARD
    assert grade_implicit_attempt(True, 2000, True) == Rating.HARD
    assert grade_implicit_attempt(True, 2200, False) == Rating.EASY
    assert grade_implicit_attempt(True, 4500, False) == Rating.GOOD


def test_select_quick_check_cards_stratification():
    assert select_quick_check_cards([], {}) == []

    # Small deck (<3 cards) returns all
    small = [ExposureSignal(card_id=uuid4(), dwell_ms=2000), ExposureSignal(card_id=uuid4(), dwell_ms=3000)]
    assert len(select_quick_check_cards(small, {})) == 2

    # 15 cards -> 20% = 3 cards (includes new, hesitant, easy anchor)
    now = datetime(2026, 12, 29, 8, 0, tzinfo=timezone.utc)
    cards = [uuid4() for _ in range(15)]
    exposures = []
    states = {}
    for i, cid in enumerate(cards):
        if i < 4:
            states[cid] = CardStateSnapshot(state=ReviewState.NEW, reps=0)
            exposures.append(ExposureSignal(card_id=cid, dwell_ms=2000 + i * 500))
        elif i == 5:
            states[cid] = CardStateSnapshot(state=ReviewState.REVIEW, stability=5.0, reps=3, last_review_date=now)
            exposures.append(ExposureSignal(card_id=cid, dwell_ms=9000, hint_opened=True, audio_replays=3, went_back=True))
        elif i == 10:
            states[cid] = CardStateSnapshot(state=ReviewState.REVIEW, stability=8.0, reps=4, last_review_date=now)
            exposures.append(ExposureSignal(card_id=cid, dwell_ms=900))
        else:
            states[cid] = CardStateSnapshot(state=ReviewState.REVIEW, stability=6.0, reps=2, last_review_date=now)
            exposures.append(ExposureSignal(card_id=cid, dwell_ms=2500))

    picked = select_quick_check_cards(exposures, states)
    assert len(picked) == 3
    assert cards[10] in picked  # easy calibration anchor included

    # 40 cards capped at max 6
    big = [ExposureSignal(card_id=uuid4(), dwell_ms=2000) for _ in range(40)]
    assert len(select_quick_check_cards(big, {})) == 6


def test_predict_recall_probability_monotonic_and_offset():
    p_easy = predict_recall_probability(2500, 0.95, 3.0, 0, False, False, 0.0)
    p_hard = predict_recall_probability(2500, 0.45, 8.0, 3, True, True, 0.0)
    assert p_easy > p_hard
    assert 0.0 < p_hard < 1.0
    assert 0.0 < p_easy < 1.0

    c1, c2 = uuid4(), uuid4()
    exp = {
        c1: ExposureSignal(card_id=c1, dwell_ms=2000, hint_opened=True),
        c2: ExposureSignal(card_id=c2, dwell_ms=2000, hint_opened=False),
    }
    st = {c1: CardStateSnapshot(), c2: CardStateSnapshot()}
    pos = compute_session_offset(
        exp,
        [QuickCheckOutcome(c1, True, 1800, False), QuickCheckOutcome(c2, True, 2000, False)],
        st,
    )
    neg = compute_session_offset(
        exp,
        [QuickCheckOutcome(c1, False, 5000, True), QuickCheckOutcome(c2, False, 6000, False)],
        st,
    )
    assert pos > neg
    assert -1.5 <= neg <= 1.5
    assert compute_session_offset(exp, [], st) == 0.0


def test_infer_unasked_cards_never_infers_easy_and_requeues_low_prob():
    now = datetime(2026, 12, 29, 8, 0, tzinfo=timezone.utc)
    c_high, c_mid, c_low = uuid4(), uuid4(), uuid4()

    exposures = [
        ExposureSignal(card_id=c_high, dwell_ms=3000, audio_replays=0, hint_opened=False, went_back=False),
        ExposureSignal(card_id=c_mid, dwell_ms=2000, audio_replays=1, hint_opened=False, went_back=False),
        ExposureSignal(card_id=c_low, dwell_ms=500, audio_replays=4, hint_opened=True, went_back=True),
    ]
    states = {
        c_high: CardStateSnapshot(state=ReviewState.REVIEW, stability=20.0, difficulty=2.0, last_review_date=now, reps=5),
        c_mid: CardStateSnapshot(state=ReviewState.REVIEW, stability=5.0, difficulty=5.5, last_review_date=now - timedelta(days=3), reps=2),
        c_low: CardStateSnapshot(state=ReviewState.RELEARNING, stability=0.5, difficulty=9.0, last_review_date=now - timedelta(days=10), reps=1),
    }
    decisions = infer_unasked_cards(exposures, states, session_offset=0.0, now=now)
    by_id = {d.card_id: d for d in decisions}

    # NEVER infer Rating.EASY
    for dec in decisions:
        assert dec.rating != Rating.EASY

    assert by_id[c_high].rating == Rating.GOOD
    assert by_id[c_high].should_advance_fsrs is True
    assert by_id[c_high].short_term_requeue is False

    assert by_id[c_low].predicted_prob < 0.60
    assert by_id[c_low].rating is None
    assert by_id[c_low].should_advance_fsrs is False
    assert by_id[c_low].short_term_requeue is True

    # Mid card stays conservative (HARD or GOOD)
    assert by_id[c_mid].rating in (Rating.HARD, Rating.GOOD, None)


def test_format_student_memory_summary_plain_vietnamese():
    now = datetime(2026, 12, 29, 8, 0, tzinfo=timezone.utc)
    s_new = format_student_memory_summary(ReviewState.NEW, 0, 0, None, None, now=now)
    assert s_new["status_label_vi"] == "Từ mới"
    assert "Stability" not in s_new["next_review_label_vi"]

    s_requeue = format_student_memory_summary(ReviewState.LEARNING, 1.0, 6.0, now, now, short_term_requeue=True, now=now)
    assert s_requeue["status_label_vi"] == "Cần ôn lại sớm"

    s_mastered = format_student_memory_summary(
        ReviewState.REVIEW, 12.0, 4.0, now + timedelta(days=12), now, lapses=0, now=now
    )
    assert "sau 12 ngày" in s_mastered["next_review_label_vi"]
    assert "Đã nhớ" in s_mastered["status_label_vi"]

    s_diff = format_student_memory_summary(
        ReviewState.REVIEW, 2.0, 8.2, now + timedelta(days=2), now, lapses=3, now=now
    )
    assert s_diff["is_difficult"] is True
    assert s_diff["status_label_vi"] == "Từ khó với bạn"

    s_relearn = format_student_memory_summary(
        ReviewState.RELEARNING, 1.0, 6.0, now + timedelta(days=1), now, now=now
    )
    assert s_relearn["status_label_vi"] == "Đang ôn lại"


def test_estimate_current_retrievability_edge_cases():
    now = datetime(2026, 12, 29, 8, 0, tzinfo=timezone.utc)
    assert estimate_current_retrievability(CardStateSnapshot(state=ReviewState.NEW), now=now) == 0.50
    assert estimate_current_retrievability(CardStateSnapshot(state=ReviewState.REVIEW, stability=5.0, last_review_date=None), now=now) == 0.85
    # Naive datetime handling
    r = estimate_current_retrievability(
        CardStateSnapshot(state=ReviewState.REVIEW, stability=5.0, last_review_date=datetime(2026, 12, 24, 8, 0)),
        now=now,
    )
    assert 0.5 < r < 1.0


# ---------------------------------------------------------------------------
# FSRS Daily Reminder Worker tests
# ---------------------------------------------------------------------------


def test_reminder_slot_windows():
    assert get_reminder_slot(datetime(2026, 12, 29, 8, 15, tzinfo=timezone(timedelta(hours=7)))) == "08"
    assert get_reminder_slot(datetime(2026, 12, 29, 20, 30, tzinfo=timezone(timedelta(hours=7)))) == "20"
    assert get_reminder_slot(datetime(2026, 12, 29, 14, 0, tzinfo=timezone(timedelta(hours=7)))) is None
    assert get_reminder_slot(datetime(2026, 12, 29, 14, 0, tzinfo=timezone(timedelta(hours=7))), force=True) == "force-14"


def test_send_daily_fsrs_reminders_dedupe_sync_and_async():
    _clear_memory_dedupe()
    db = MagicMock()
    u1, u2 = uuid4(), uuid4()
    morning = datetime(2026, 12, 29, 8, 5, tzinfo=timezone(timedelta(hours=7)))
    afternoon = datetime(2026, 12, 29, 13, 0, tzinfo=timezone(timedelta(hours=7)))

    with (
        patch("app.services.flashcard.fsrs_reminder_service.flashcard_review_repo") as repo_mock,
        patch("app.services.flashcard.fsrs_reminder_service._dispatch_notification") as disp_mock,
        patch("app.services.flashcard.fsrs_reminder_service._get_redis_client", return_value=None),
    ):
        repo_mock.get_users_with_due_cards.return_value = [(u1, 5), (u2, 0)]

        # Outside window -> skipped
        out = send_daily_fsrs_reminders(db, now_vn=afternoon)
        assert out["notified_count"] == 0

        # First 08:00 run -> notifies u1 only
        r1 = send_daily_fsrs_reminders(db, now_vn=morning)
        assert r1["notified_count"] == 1
        assert disp_mock.call_count == 1

        # Second 08:00 run -> deduped
        r2 = send_daily_fsrs_reminders(db, now_vn=morning)
        assert r2["notified_count"] == 0
        assert r2["skipped_dedupe"] == 1

        # Evening 20:00 run -> different slot, notifies again
        evening = datetime(2026, 12, 29, 20, 10, tzinfo=timezone(timedelta(hours=7)))
        r3 = send_daily_fsrs_reminders(db, now_vn=evening)
        assert r3["notified_count"] == 1

    # Test _dispatch_notification (sync), _dispatch_notification_async (async), and real NotificationService contract
    from app.services.flashcard.fsrs_reminder_service import (
        _dispatch_notification,
        _dispatch_notification_async,
        _mark_if_not_sent,
    )
    from app.services.system.notification_service import notification_service as real_notification_service
    from app.schemas.system.notification import NotificationCreate
    from app.models.notification import NotificationPriority, NotificationType

    assert callable(getattr(real_notification_service, "send_notification", None))
    assert callable(getattr(real_notification_service, "send_notification_sync", None))

    fake_noti = NotificationCreate(
        user_id=u1,
        title="Test",
        content="Body",
        notification_type=NotificationType.SYSTEM_ALERT,
        priority=NotificationPriority.NORMAL,
    )
    created_obj = SimpleNamespace(
        id=uuid4(), title="Test", content="Body", priority=NotificationPriority.NORMAL, action_url="/", data={}
    )
    with patch("app.services.flashcard.fsrs_reminder_service.notification_service") as ns_mock:
        ns_mock.send_notification_sync.return_value = created_obj
        _dispatch_notification(db, fake_noti)
        ns_mock.send_notification_sync.assert_called_once_with(db=db, noti_info=fake_noti)

        ns_mock.send_notification = AsyncMock(return_value=created_obj)
        asyncio.run(_dispatch_notification_async(db, fake_noti))
        ns_mock.send_notification.assert_awaited_once_with(db=db, noti_info=fake_noti)

    sync_redis = MagicMock()
    sync_redis.set.side_effect = [True, RuntimeError("boom")]
    with patch("app.services.flashcard.fsrs_reminder_service._get_redis_client", return_value=sync_redis):
        assert _mark_if_not_sent("fsrs:test:1") is True
        assert _mark_if_not_sent("fsrs:test:2") is True  # falls back to memory cleanly

    # Async variant with mocked Redis client
    _clear_memory_dedupe()
    fake_redis = MagicMock()
    fake_redis.set.side_effect = [True, False]
    with (
        patch("app.services.flashcard.fsrs_reminder_service.flashcard_review_repo") as repo_mock,
        patch("app.services.flashcard.fsrs_reminder_service._dispatch_notification_async", new_callable=AsyncMock) as disp_mock,
        patch("app.services.flashcard.fsrs_reminder_service._get_redis_client", return_value=fake_redis),
    ):
        repo_mock.get_users_with_due_cards.return_value = [(u1, 3)]
        a1 = asyncio.run(send_daily_fsrs_reminders_async(db, now_vn=morning))
        a2 = asyncio.run(send_daily_fsrs_reminders_async(db, now_vn=morning))
        assert a1["notified_count"] == 1
        assert a2["skipped_dedupe"] == 1
        disp_mock.assert_awaited_once()


# ---------------------------------------------------------------------------
# FlashcardReviewService / QuickCheck / Mistake->Card / Stats / Deck / Card
# ---------------------------------------------------------------------------


def _make_card(card_id, deck_id, word, def_vi, audio_url=None):
    return SimpleNamespace(
        id=card_id,
        deck_id=deck_id,
        word=word,
        ipa="/test/",
        word_type="noun",
        definition_vi=def_vi,
        definition_en=f"en-{word}",
        example_sentence=f"I use {word} daily.",
        audio_url=audio_url,
    )


def _make_review(
    user_id,
    card_id,
    state=ReviewState.NEW,
    stability=0.0,
    difficulty=0.0,
    reps=0,
    repetition_count=None,
    retrievability=0.9,
    lapses=0,
    last_review_date=None,
    due_date=None,
    short_term_requeue=False,
    last_rating=None,
    grading_source="quiz",
    last_inferred_prob=None,
    **extra,
):
    return SimpleNamespace(
        user_id=user_id,
        card_id=card_id,
        state=state,
        stability=stability,
        difficulty=difficulty,
        retrievability=retrievability,
        repetition_count=repetition_count if repetition_count is not None else reps,
        lapses=lapses,
        last_review_date=last_review_date,
        due_date=due_date,
        last_rating=last_rating,
        grading_source=grading_source,
        short_term_requeue=short_term_requeue,
        last_inferred_prob=last_inferred_prob,
        is_starred=False,
        **extra,
    )


def test_prepare_and_complete_quick_check_flow():
    service = FlashcardReviewService()
    db = MagicMock()
    user_id = uuid4()
    deck_id = uuid4()
    cards = [
        _make_card(uuid4(), deck_id, f"word{i}", f"nghĩa {i}", audio_url=f"https://cdn/{i}.mp3" if i % 2 == 0 else None)
        for i in range(6)
    ]
    existing_map = {}

    def fake_upsert(_db, user_id, card_id, update_data):
        prev = existing_map.get(card_id) or _make_review(user_id, card_id)
        for k, v in update_data.items():
            setattr(prev, k, v)
        existing_map[card_id] = prev
        return prev

    exposures = [
        ExposureSignal(card_id=c.id, dwell_ms=2500 + idx * 500, audio_replays=0, hint_opened=(idx == 5), went_back=(idx == 5))
        for idx, c in enumerate(cards)
    ]

    with (
        patch("app.services.flashcard.flashcard_service.flashcard_deck_repo") as deck_repo,
        patch("app.services.flashcard.flashcard_service.flashcard_card_repo") as card_repo,
        patch("app.services.flashcard.flashcard_service.flashcard_review_repo") as rev_repo,
    ):
        deck_repo.get_by_id.return_value = SimpleNamespace(id=deck_id, is_public=True, created_by=user_id)
        card_repo.get_by_deck.return_value = (cards, len(cards))
        rev_repo.get_reviews_for_cards.side_effect = lambda _db, _u, ids: [existing_map[i] for i in ids if i in existing_map]
        rev_repo.upsert.side_effect = fake_upsert

        prep = asyncio.run(service.prepare_quick_check(db, user_id, deck_id, exposures))
        assert prep["selected_count"] == 3
        assert prep["total_exposed"] == 6
        # Exposure-only MUST NOT advance stability/due_date/reps
        for rev in existing_map.values():
            assert rev.stability == 0.0
            assert rev.repetition_count == 0
            assert rev.due_date is None

        asked_ids = [q["card_id"] for q in prep["questions"]]
        answers = [
            QuickCheckOutcome(card_id=asked_ids[0], is_correct=True, response_ms=2200, hint_opened=False),
            QuickCheckOutcome(card_id=asked_ids[1], is_correct=True, response_ms=9500, hint_opened=False),
            QuickCheckOutcome(card_id=asked_ids[2], is_correct=False, response_ms=5000, hint_opened=False),
        ]
        done = asyncio.run(service.complete_quick_check(db, user_id, deck_id, exposures, answers))
        assert done["asked_count"] == 3
        assert done["inferred_count"] == 3
        for item in done["inferred_results"]:
            assert item["rating"] != "easy"
            assert item["grading_source"] == "inferred"
        for item in done["asked_results"]:
            assert item["grading_source"] == "quiz"


def test_submit_implicit_review_and_legacy_review():
    service = FlashcardReviewService()
    db = MagicMock()
    user_id, card_id = uuid4(), uuid4()
    card = _make_card(card_id, uuid4(), "resilient", "kiên cường")

    with (
        patch("app.services.flashcard.flashcard_service.flashcard_deck_repo") as deck_repo,
        patch("app.services.flashcard.flashcard_service.flashcard_card_repo") as card_repo,
        patch("app.services.flashcard.flashcard_service.flashcard_review_repo") as rev_repo,
    ):
        deck_repo.get_by_id.return_value = SimpleNamespace(id=card.deck_id, is_public=True, created_by=user_id)
        card_repo.get_by_id.return_value = None
        with pytest.raises(APIException) as exc:
            asyncio.run(service.submit_implicit_review(db, user_id, card_id, True, 2000))
        assert exc.value.status_code == 404

        card_repo.get_by_id.return_value = card
        rev_repo.get_by_user_and_card.return_value = None
        rev_repo.upsert.side_effect = lambda _db, user_id, card_id, update_data: _make_review(user_id, card_id, **update_data)

        res = asyncio.run(service.submit_implicit_review(db, user_id, card_id, True, 2000, False))
        assert res.grading_source == "quiz"
        assert res.last_rating == Rating.EASY
        assert res.short_term_requeue is False

        legacy = asyncio.run(service.submit_review(db, user_id, ReviewSubmitRequest(card_id=card_id, rating=3)))
        assert legacy.grading_source == "manual_legacy"


def test_create_flashcard_from_mistake_new_and_idempotent():
    service = FlashcardReviewService()
    db = MagicMock()
    user_id = uuid4()
    mistake_id = uuid4()
    deck = SimpleNamespace(id=uuid4(), title="Sổ tay lỗi sai ôn tập", created_by=user_id, card_count=0)
    mistake = SimpleNamespace(
        id=mistake_id,
        user_id=user_id,
        correct_answer="mitigate",
        question_text="Choose the best word to ___ risk.",
        explanation="Giảm nhẹ rủi ro",
        flashcard_id=None,
        deleted_at=None,
    )

    q_mock = MagicMock()
    q_mock.filter.return_value = q_mock
    # 1st call: mistake lookup, 2nd: default deck lookup (None), 3rd: existing word check (None)
    q_mock.first.side_effect = [mistake, None, None]
    db.query.return_value = q_mock

    created_card = _make_card(uuid4(), deck.id, "mitigate", "Giảm nhẹ rủi ro")
    with (
        patch("app.services.flashcard.flashcard_service.flashcard_deck_repo") as deck_repo,
        patch("app.services.flashcard.flashcard_service.flashcard_card_repo") as card_repo,
        patch("app.services.flashcard.flashcard_service.flashcard_review_repo") as rev_repo,
    ):
        deck_repo.create.return_value = deck
        card_repo.create.return_value = created_card
        res = asyncio.run(service.create_flashcard_from_mistake(db, user_id, mistake_id=mistake_id))
        assert res["already_existed"] is False
        assert res["card_id"] == created_card.id
        assert mistake.flashcard_id == created_card.id
        rev_repo.upsert.assert_called_once()

        # Idempotent second call when mistake.flashcard_id already points to active card
        q_mock.first.side_effect = [mistake]
        card_repo.get_by_id.return_value = created_card
        deck_repo.get_by_id.return_value = deck
        res2 = asyncio.run(service.create_flashcard_from_mistake(db, user_id, mistake_id=mistake_id))
        assert res2["already_existed"] is True
        assert res2["card_id"] == created_card.id


def test_stats_and_deck_card_services_coverage():
    stats_svc = FlashcardStatsService()
    db = MagicMock()
    user_id = uuid4()
    with (
        patch("app.services.flashcard.flashcard_service.flashcard_review_repo") as rev_repo,
        patch("app.services.streak.streak_service") as streak_mock,
    ):
        streak_mock.get_user_streak.return_value = {"current_streak": 4}
        rev_repo.get_daily_activity.return_value = []
        rev_repo.get_total_reviews.return_value = 12
        rev_repo.get_total_mastered.return_value = 3
        rev_repo.get_due_cards.return_value = [1, 2]
        rev_repo.get_average_stability.return_value = 6.5
        rev_repo.get_grading_source_counts.return_value = {
            "quiz_graded_count": 5,
            "inferred_count": 4,
            "requeue_count": 1,
        }
        st = asyncio.run(stats_svc.get_stats(db, user_id))
        assert st["avg_stability"] == 6.5
        assert st["inferred_count"] == 4
        assert st["streak_days"] == 4

    from datetime import date as _d
    assert stats_svc._calculate_streak([]) == 0
    assert stats_svc._calculate_streak([{"date": _d.today()}, {"date": _d.today() - timedelta(days=1)}]) == 2
    deck_svc = FlashcardDeckService()
    card_svc = FlashcardCardService()
    rev_svc = FlashcardReviewService()
    deck = SimpleNamespace(id=uuid4(), title="My Deck", created_by=user_id, is_public=True, card_count=1, level=None, topic_tag=None)

    with patch("app.services.flashcard.flashcard_service.flashcard_deck_repo") as deck_repo:
        deck_repo.get_by_id.return_value = None
        with pytest.raises(APIException):
            asyncio.run(deck_svc.get_detail(db, deck.id))

        deck_repo.get_list.return_value = ([deck], 1)
        asyncio.run(deck_svc.get_list(db, user_id))

        deck_repo.count_by_user.return_value = 0
        deck_repo.create.return_value = deck
        asyncio.run(deck_svc.create_deck(db, user_id, FlashcardDeckCreate(title="T"), user_role="student"))

        deck_repo.get_by_id.return_value = deck
        deck_repo.update.return_value = deck
        asyncio.run(deck_svc.update_deck(db, deck.id, user_id, FlashcardDeckUpdate(title="T2")))
        asyncio.run(deck_svc.soft_delete_deck(db, deck.id, user_id))
        with pytest.raises(APIException):
            deck_svc._check_author(deck, uuid4())

        with patch("app.services.system.notification_service.notification_service"):
            asyncio.run(deck_svc.hide_deck(db, deck.id, uuid4(), user_role="teacher", reason="spam content"))

    with (
        patch("app.services.flashcard.flashcard_service.flashcard_deck_repo") as deck_repo,
        patch("app.services.flashcard.flashcard_service.flashcard_card_repo") as card_repo,
        patch("app.services.flashcard.flashcard_service.flashcard_review_repo") as rev_repo,
    ):
        deck_repo.get_by_id.return_value = deck
        deck_repo.get_list.return_value = ([deck], 1)
        card_repo.check_word_exists.return_value = False
        card = _make_card(uuid4(), deck.id, "alpha", "một")
        card_repo.create.return_value = card
        card_repo.get_by_id.return_value = card
        card_repo.get_by_deck.return_value = ([card], 1)
        card_repo.update.return_value = card

        asyncio.run(card_svc.get_cards(db, deck.id))
        asyncio.run(card_svc.create_card(db, deck.id, user_id, FlashcardCreate(word="alpha")))
        asyncio.run(card_svc.update_card(db, deck.id, card.id, user_id, FlashcardUpdate(word="beta")))
        asyncio.run(card_svc.soft_delete_card(db, deck.id, card.id, user_id))
        created, skipped = asyncio.run(card_svc.bulk_create_cards(db, deck.id, user_id, [FlashcardCreate(word="gamma"), FlashcardCreate(word="gamma")]))
        assert created == 1 and skipped == 1

        rev = _make_review(user_id, card.id, state=ReviewState.REVIEW, stability=4.0, difficulty=5.0)
        rev_repo.get_due_cards.return_value = [rev]
        rev_repo.get_new_cards_for_deck.return_value = [_make_card(uuid4(), deck.id, "new1", "mới")]
        due_list = asyncio.run(rev_svc.get_due_cards(db, user_id, deck_id=deck.id, limit=5))
        assert len(due_list) == 2

        q_mock = MagicMock()
        q_mock.filter.return_value = q_mock
        q_mock.all.return_value = [SimpleNamespace(id=uuid4(), word="vocab1", ipa="/v/", meaning_vi="nghĩa", example="ex", word_type="noun")]
        db.query.return_value = q_mock
        imp, skp = asyncio.run(card_svc.import_from_vocabulary(db, user_id, ImportFromVocabularyRequest(deck_id=deck.id, vocabulary_ids=[uuid4()])))
        assert imp == 1 and skp == 0


def test_cat_wrong_answer_persists_mistake():
    from app.services.adaptive_quiz.adaptive_quiz_service import AdaptiveQuizService

    svc = AdaptiveQuizService()
    db = MagicMock()
    user = SimpleNamespace(id=uuid4(), role="student")
    session = SimpleNamespace(
        id=uuid4(),
        user_id=user.id,
        status="in_progress",
        skill_area="reading",
        purpose="practice",
        theta_current=0.0,
        se_current=1.0,
        items_administered=0,
        max_items=20,
        theta_history=[],
    )
    question = SimpleNamespace(
        id=uuid4(),
        title="Q1",
        question_text="What is X?",
        question_type="multiple_choice",
        skill_area="reading",
        correct_answer="B",
        explanation="Because B",
        options=[{"id": "A", "text": "Opt A"}, {"id": "B", "text": "Opt B"}],
        extra_metadata={},
        audio_url=None,
        image_url=None,
        test_questions=[],
        irt_discrimination=1.2,
        irt_difficulty=0.0,
        irt_guessing=0.25,
    )

    q_mock = MagicMock()
    q_mock.filter.return_value = q_mock
    # question lookup -> existing response (None) -> existing mistake (None)
    q_mock.first.side_effect = [question, None, None]
    db.query.return_value = q_mock
    db.begin_nested.return_value.__enter__ = MagicMock(return_value=None)
    db.begin_nested.return_value.__exit__ = MagicMock(return_value=False)

    with (
        patch.object(svc, "get_session", return_value=session),
        patch.object(svc.response_repo, "list_by_session", return_value=[]),
    ):
        res = svc.submit_response(db, user, session.id, question.id, {"answer": "A"})
        assert res["is_correct"] is False
        # Verify StudentMistake was added alongside AdaptiveQuizResponse
        added_types = [type(call.args[0]).__name__ for call in db.add.call_args_list]
        assert "StudentMistake" in added_types
