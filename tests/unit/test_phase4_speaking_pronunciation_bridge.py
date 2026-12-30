"""
Unit & DB-rollback integration tests for Phase 4:
2-Way Speaking <-> Pronunciation Bridge.
"""

from __future__ import annotations

from uuid import uuid4

import pytest

from app.core.database import SessionLocal
from app.models.pronunciation import PronunciationPhonemeMastery
from app.models.test import QuestionType, SkillArea, TestVisibility
from app.models.user import User, UserRole
from app.repositories.phoneme_mastery import (
    parse_ipa_phonemes,
    phoneme_mastery_repository,
)
from app.schemas.test.content_bank import PracticeGenerateRequest
from app.services.test.dynamic_practice_service import dynamic_practice_service


class TestParseIpaPhonemes:
    def test_parses_multi_char_tokens_first(self):
        # /tʃeɪndʒ/ -> ['tʃ', 'eɪ', 'n', 'dʒ'] (NOT ['t', 'ʃ', 'e', 'ɪ', 'n', 'd', 'ʒ'])
        assert parse_ipa_phonemes("/tʃeɪndʒ/") == ["tʃ", "eɪ", "n", "dʒ"]

    def test_strips_stress_marks_slashes_brackets_and_normalizes_colon(self):
        assert parse_ipa_phonemes("[ˈθri: ˈʃi:p]") == ["θ", "r", "iː", "ʃ", "iː", "p"]

    def test_parses_diphthongs_and_long_vowels(self):
        assert parse_ipa_phonemes("əˈbaʊt") == ["ə", "b", "aʊ", "t"]
        assert parse_ipa_phonemes("dɪˈsɪʒən") == ["d", "ɪ", "s", "ɪ", "ʒ", "ə", "n"]

    def test_handles_empty_or_invalid_inputs(self):
        assert parse_ipa_phonemes("") == []
        assert parse_ipa_phonemes(None) == []
        assert parse_ipa_phonemes(["not-a-str"]) == []  # type: ignore[arg-type]
        assert parse_ipa_phonemes("///   ˈˌ.") == []


class TestSyncFromSpeakingBreakdown:
    def test_sync_handles_legacy_0_10_and_modern_0_100_scores_without_committing(
        self, monkeypatch
    ):
        db = SessionLocal()
        try:
            def _forbid_commit():
                raise AssertionError("sync_from_speaking_breakdown must not commit!")

            monkeypatch.setattr(db, "commit", _forbid_commit)
            student = (
                db.query(User)
                .filter(User.role == UserRole.STUDENT, User.deleted_at.is_(None))
                .first()
            )
            if not student:
                pytest.skip("No active student user in DB")

            # Use a fresh unique phoneme marker? No, use real IPA phonemes inside a rolled-back txn
            before_th = (
                db.query(PronunciationPhonemeMastery)
                .filter(
                    PronunciationPhonemeMastery.student_id == student.id,
                    PronunciationPhonemeMastery.phoneme == "θ",
                    PronunciationPhonemeMastery.deleted_at.is_(None),
                )
                .first()
            )
            prev_attempts = before_th.total_attempts if before_th else 0

            breakdown = [
                # Legacy 0-10 scale: 4.5 -> 45.0 (weak)
                {
                    "word": "think",
                    "score": 4.5,
                    "is_correct": False,
                    "phonemes_expected": "/θɪŋk/",
                },
                # Modern 0-100 scale: 90.0 (strong)
                {
                    "word": "change",
                    "score": 90,
                    "is_correct": True,
                    "phonemes_expected": "/tʃeɪndʒ/",
                },
            ]

            updated = phoneme_mastery_repository.sync_from_speaking_breakdown(
                db=db,
                student_id=student.id,
                pronunciation_breakdown=breakdown,
            )
            by_ph = {m.phoneme: m for m in updated}

            assert "θ" in by_ph
            assert "tʃ" in by_ph
            assert "eɪ" in by_ph
            assert "dʒ" in by_ph
            assert by_ph["θ"].total_attempts == prev_attempts + 1
            assert float(by_ph["θ"].last_score) == pytest.approx(45.0, abs=0.01)
            assert float(by_ph["tʃ"].last_score) == pytest.approx(90.0, abs=0.01)
            assert by_ph["θ"].mastery_level in (1, 2, 3, 4)
        finally:
            db.rollback()
            db.close()

    def test_sync_empty_breakdown_returns_empty_list(self):
        db = SessionLocal()
        try:
            assert (
                phoneme_mastery_repository.sync_from_speaking_breakdown(
                    db=db,
                    student_id=uuid4(),
                    pronunciation_breakdown=[],
                )
                == []
            )
        finally:
            db.rollback()
            db.close()

    def test_sync_clamps_scores_handles_none_and_averages_shared_phonemes(
        self, monkeypatch
    ):
        db = SessionLocal()
        try:
            monkeypatch.setattr(
                db,
                "commit",
                lambda: (_ for _ in ()).throw(AssertionError("must not commit")),
            )
            student = (
                db.query(User)
                .filter(User.role == UserRole.STUDENT, User.deleted_at.is_(None))
                .first()
            )
            if not student:
                pytest.skip("No active student user in DB")

            breakdown = [
                # score=0 -> clamped 0.0
                {"word": "pat", "score": 0, "is_correct": False, "phonemes_expected": "/p/"},
                # score=150 -> clamped 100.0 (averaged with 0.0 => 50.0)
                {"word": "pan", "score": 150, "is_correct": True, "phonemes_expected": "/p/"},
                # score=None, is_correct=False -> 40.0
                {"word": "b", "score": None, "is_correct": False, "phonemes_expected": "/b/"},
                # invalid string score, is_correct=True -> 85.0
                {"word": "d", "score": "bad", "is_correct": True, "phonemes_expected": "/d/"},
            ]
            updated = phoneme_mastery_repository.sync_from_speaking_breakdown(
                db=db, student_id=student.id, pronunciation_breakdown=breakdown
            )
            by_ph = {m.phoneme: m for m in updated}
            assert float(by_ph["p"].last_score) == pytest.approx(50.0, abs=0.01)
            assert float(by_ph["b"].last_score) == pytest.approx(40.0, abs=0.01)
            assert float(by_ph["d"].last_score) == pytest.approx(85.0, abs=0.01)
        finally:
            db.rollback()
            db.close()


class TestDynamicPracticeWeakPhonemes:
    def test_generate_speaking_focus_weak_phonemes_succeeds(self, monkeypatch):
        db = SessionLocal()
        try:
            # Keep generate_practice strictly inside a rolled-back transaction
            monkeypatch.setattr(db, "commit", db.flush)

            student = (
                db.query(User)
                .filter(User.role == UserRole.STUDENT, User.deleted_at.is_(None))
                .first()
            )
            if not student:
                pytest.skip("No active student user in DB")

            # Seed weak phoneme inside transaction (rolled back at end)
            phoneme_mastery_repository.update_after_practice(db, student.id, "θ", 42.0)

            req = PracticeGenerateRequest(
                skill=SkillArea.SPEAKING,
                mode="only_part_1",
                part1_topic_count=1,
                questions_per_p1_topic=3,
                focus_weak_phonemes=True,
                unseen_only=True,
            )
            res = dynamic_practice_service.generate_practice(db, student, req)

            assert res.test_id is not None
            assert res.attempt_id is not None
            assert res.total_questions > 0
            assert res.redirect_url == f"/student/tests/{res.test_id}/take/{res.attempt_id}"
        finally:
            db.rollback()
            db.close()
