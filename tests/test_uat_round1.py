"""UAT round 1 unit tests covering class effective status, Writing split, review_details, metadata privacy, and AI helpers."""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.models.academic import ClassStatus
from app.models.test import QuestionType, SkillArea, TestStatus
from app.services.academic.class_status import compute_effective_class_status
from app.services.test import exam_ingestion_agent as agent
from app.services.test import listening_transcript_service as lt_svc
from app.services.test.test import test_service


def test_compute_effective_class_status() -> None:
    today = date(2026, 12, 25)
    assert (
        compute_effective_class_status(
            ClassStatus.ACTIVE,
            today - timedelta(days=60),
            today - timedelta(days=1),
            today=today,
        )
        == "completed"
    )
    assert (
        compute_effective_class_status(
            ClassStatus.ACTIVE,
            today + timedelta(days=5),
            today + timedelta(days=60),
            today=today,
        )
        == "scheduled"
    )
    assert (
        compute_effective_class_status(
            ClassStatus.ACTIVE,
            today - timedelta(days=5),
            today + timedelta(days=30),
            today=today,
        )
        == "active"
    )
    assert (
        compute_effective_class_status(
            ClassStatus.CANCELLED,
            today - timedelta(days=60),
            today - timedelta(days=1),
            today=today,
        )
        == "cancelled"
    )


def test_normalize_splits_writing_tasks_and_generates_review_evidence() -> None:
    raw_payload = {
        "title": "UAT Exam",
        "sections": [
            {
                "name": "Listening",
                "skill_area": "listening",
                "parts": [
                    {
                        "name": "Section 1",
                        "question_groups": [
                            {
                                "name": "Questions 1-15",
                                "question_type": "short_answer",
                                "questions": [
                                    {
                                        "question_number": 13,
                                        "question_type": "short_answer",
                                        "question_text": "What time does the bus leave?",
                                        "correct_answer": "9:30",
                                    },
                                    {
                                        "question_number": 15,
                                        "question_type": "short_answer",
                                        "question_text": "Where is the ticket office?",
                                        "correct_answer": "",
                                    },
                                ],
                            }
                        ],
                    }
                ],
            },
            {
                "name": "Reading",
                "skill_area": "reading",
                "parts": [
                    {
                        "name": "Passage 1",
                        "passage": {"title": "Trees", "content": "Trees absorb CO2."},
                        "question_groups": [
                            {
                                "name": "Questions 1",
                                "question_type": "true_false_not_given",
                                "questions": [
                                    {
                                        "question_number": 1,  # resets in new section -> NO gap!
                                        "question_type": "true_false_not_given",
                                        "question_text": "Trees absorb carbon dioxide.",
                                        "correct_answer": "TRUE",
                                    }
                                ],
                            }
                        ],
                    }
                ],
            },
            {
                "name": "Writing",
                "skill_area": "writing",
                "parts": [
                    {
                        "name": "Writing Tasks",
                        "question_groups": [
                            {
                                "name": "Tasks",
                                "question_type": "writing_task_2",
                                "questions": [
                                    {
                                        "question_number": 1,
                                        "question_type": "essay",  # invalid -> auto-detected as writing_task_1
                                        "question_text": "The bar chart shows student expenditure. Write at least 150 words.",
                                    },
                                    {
                                        "question_number": 2,
                                        "question_type": "writing_task_2",
                                        "question_text": "Some people believe cyclists should pass a test. Agree or disagree?",
                                    },
                                ],
                            }
                        ],
                    }
                ],
            },
        ],
    }

    normalized = agent._normalize_extracted_test(
        raw_payload,
        fallback_title="Fallback",
        skill_hint=None,
        has_extracted_images=False,
    )

    writing_sec = normalized["sections"][2]
    assert len(writing_sec["parts"]) == 2
    assert writing_sec["parts"][0]["question_groups"][0]["question_type"] == "writing_task_1"
    assert writing_sec["parts"][1]["question_groups"][0]["question_type"] == "writing_task_2"

    details = normalized["review_details"]
    gap_items = [d for d in details if d["code"] == "NUMBERING_GAP"]
    assert len(gap_items) == 1
    assert "sau câu 13 là câu 15" in gap_items[0]["message"]
    assert "Listening › Section 1" in gap_items[0]["location_label"]

    audio_items = [d for d in details if d["code"] == "MISSING_AUDIO"]
    assert len(audio_items) == 1


def test_build_test_response_hides_sample_answer_and_ai_review_meta() -> None:
    qb = SimpleNamespace(
        id=uuid.uuid4(),
        title="Task 2",
        question_text="Discuss remote work.",
        question_type=QuestionType.WRITING_TASK_2,
        difficulty_level=None,
        skill_area=SkillArea.WRITING,
        options=None,
        image_url=None,
        audio_url=None,
        tags=None,
        status=TestStatus.PUBLISHED,
        correct_answer=None,
        rubric=None,
        explanation="Teacher note",
        extra_metadata={
            "word_limit": "250",
            "sample_answer": {"text": "Secret band 8 essay", "band": 8.0},
            "ai_review_meta": {"suggested_answer": "TRUE"},
            "structured_explanation": {"why_correct": "secret"},
        },
    )
    tq = SimpleNamespace(
        question=qb,
        points=10.0,
        order_number=1,
        group_order_number=1,
    )
    grp = SimpleNamespace(
        id=uuid.uuid4(),
        name="Task 2",
        order_number=1,
        question_type=QuestionType.WRITING_TASK_2,
        instructions="",
        image_url=None,
        test_questions=[tq],
    )
    part = SimpleNamespace(
        id=uuid.uuid4(),
        name="Part 1",
        order_number=1,
        passage=None,
        min_questions=None,
        max_questions=None,
        image_url=None,
        audio_url=None,
        instructions="",
        structure_part_id=None,
        question_groups=[grp],
    )
    sec = SimpleNamespace(
        id=uuid.uuid4(),
        name="Writing",
        order_number=1,
        skill_area=SkillArea.WRITING,
        time_limit_minutes=40,
        instructions="",
        structure_section_id=None,
        parts=[part],
    )
    test_obj = SimpleNamespace(
        id=uuid.uuid4(),
        title="Writing Test",
        description="",
        instructions="",
        test_type=None,
        time_limit_minutes=40,
        total_points=10.0,
        passing_score=60.0,
        max_attempts=1,
        randomize_questions=False,
        show_results_immediately=True,
        start_time=None,
        end_time=None,
        status=TestStatus.DRAFT,
        ai_grading_enabled=True,
        created_by=uuid.uuid4(),
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        class_id=None,
        course_id=None,
        exam_type_id=None,
        structure_id=None,
        sections=[sec],
    )

    built = test_service.build_test_response(test_obj)
    q_out = built["sections"][0]["parts"][0]["question_groups"][0]["questions"][0]
    assert q_out["visible_metadata"] == {"word_limit": "250"}
    assert "sample_answer" not in q_out["visible_metadata"]
    assert "ai_review_meta" not in q_out["visible_metadata"]
    assert "sample_answer" in q_out["internal_metadata"]


@pytest.mark.asyncio
async def test_transcribe_and_generate_sample_services() -> None:
    fake_transcript = {
        "transcript": "Man: Hello, can I book a room?\nWoman: Sure, for which date?",
        "speakers": ["Man", "Woman"],
        "language": "en",
        "duration_hint": "0:30",
    }
    fake_sample = {
        "sample_answer": "Remote work offers significant flexibility for modern professionals.",
        "band": 8.0,
        "outline": ["Mở bài", "Thân bài 1", "Thân bài 2", "Kết bài"],
        "key_vocabulary": ["flexibility — sự linh hoạt"],
    }

    with patch.object(
        lt_svc,
        "call_gemini_multimodal_json",
        new=AsyncMock(side_effect=[fake_transcript, fake_sample]),
    ):
        tr = await lt_svc.transcribe_listening_audio(
            audio_bytes=b"ID3fake-mp3-bytes",
            filename="part1.mp3",
            content_type="audio/mpeg",
        )
        assert tr["speakers"] == ["Man", "Woman"]
        assert "book a room" in tr["transcript"]

        sa = await lt_svc.generate_sample_answer(
            question_type="writing_task_2",
            question_text="Discuss remote work.",
            target_band=8.0,
        )
        assert sa["band"] == 8.0
        assert sa["word_count"] == 8
        assert len(sa["outline"]) == 4
