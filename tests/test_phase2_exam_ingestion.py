"""Phase 2 unit tests: DOCX table extraction, confidence/review flags, async ingestion jobs, and float points/dict tags."""

from __future__ import annotations

import io
import uuid
import zipfile
from unittest.mock import AsyncMock, patch

import pytest

from app.schemas.test.test_read import QuestionResponse
from app.services.test import exam_ingestion_agent as agent


def _build_minimal_docx_with_table() -> bytes:
    """Create an in-memory .docx containing a paragraph, a 2x2 table, and a closing paragraph."""
    doc_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:body>
    <w:p><w:r><w:t>Complete the table below.</w:t></w:r></w:p>
    <w:tbl>
      <w:tr>
        <w:tc><w:p><w:r><w:t>Year</w:t></w:r></w:p></w:tc>
        <w:tc><w:p><w:r><w:t>Event</w:t></w:r></w:p></w:tc>
      </w:tr>
      <w:tr>
        <w:tc><w:p><w:r><w:t>1995</w:t></w:r></w:p></w:tc>
        <w:tc><w:p><w:r><w:t>Founded in {{1}}</w:t></w:r></w:p></w:tc>
      </w:tr>
    </w:tbl>
    <w:p><w:r><w:t>End of section.</w:t></w:r></w:p>
  </w:body>
</w:document>"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", doc_xml)
    return buf.getvalue()


def test_extract_docx_text_preserves_tables_as_markdown() -> None:
    raw = _build_minimal_docx_with_table()
    text = agent._extract_docx_text(raw)

    assert "Complete the table below." in text
    assert "| Year | Event |" in text
    assert "| --- | --- |" in text
    assert "| 1995 | Founded in {{1}} |" in text
    assert "End of section." in text
    assert text.index("Complete the table below.") < text.index("| Year | Event |") < text.index("End of section.")


def test_normalize_extracted_test_metadata_and_review_flags() -> None:
    raw_ai_payload = {
        "title": "Sample IELTS Test",
        "time_limit_minutes": 60,
        "sections": [
            {
                "name": "Reading",
                "skill_area": "reading",
                "parts": [
                    {
                        "name": "Passage 1",
                        "passage": {"title": "Solar Energy", "content": "Paragraph A talks about solar cells."},
                        "question_groups": [
                            {
                                "name": "Questions 1-2",
                                "question_type": "matching_headings",
                                "group_metadata": {
                                    "template": "Summary {{1}}",
                                    "headings": [{"key": "i", "text": "Early solar tech"}],
                                    "options": [{"key": "A", "text": "Paragraph A"}],
                                    "allow_multiple": True,
                                },
                                "questions": [
                                    {
                                        "question_number": 1,
                                        "question_type": "multiple_choice",
                                        "question_text": "Only one option here",
                                        "options": [{"key": "A", "text": "Only A"}],
                                        "correct_answer": "",
                                        "confidence": 0.9,
                                    },
                                    {
                                        "question_number": 3,  # jumps 1 -> 3 => NUMBERING_GAP
                                        "question_type": "bogus_unknown_type",  # coerced => TYPE_UNCERTAIN + LOW_CONFIDENCE
                                        "question_text": "Uncertain type question",
                                        "correct_answer": "TRUE",
                                        "confidence": 0.95,
                                    },
                                ],
                            },
                            {
                                "name": "Task 1",
                                "question_type": "writing_task_1",
                                "questions": [
                                    {
                                        "question_number": 4,
                                        "question_type": "writing_task_1",
                                        "question_text": "Describe the chart below.",
                                        "confidence": 0.6,  # LOW_CONFIDENCE + MISSING_VISUAL
                                    }
                                ],
                            },
                        ],
                    }
                ],
            }
        ],
    }

    normalized = agent._normalize_extracted_test(raw_ai_payload, fallback_title="Fallback", skill_hint="reading")
    grp0 = normalized["sections"][0]["parts"][0]["question_groups"][0]
    assert grp0["group_metadata"]["template"] == "Summary {{1}}"
    assert grp0["group_metadata"]["headings"] == [{"key": "i", "text": "Early solar tech"}]
    assert grp0["group_metadata"]["options"] == [{"key": "A", "text": "Paragraph A"}]
    assert grp0["group_metadata"]["allow_multiple"] is True

    q1, q2 = grp0["questions"]
    assert "MISSING_ANSWER" in q1["ai_review_meta"]["review_flags"]
    assert "MISSING_OPTIONS" in q1["ai_review_meta"]["review_flags"]
    assert q1["ai_review_meta"]["answer_source"] == "missing"

    assert "NUMBERING_GAP" in q2["ai_review_meta"]["review_flags"]
    assert "TYPE_UNCERTAIN" in q2["ai_review_meta"]["review_flags"]
    assert "LOW_CONFIDENCE" in q2["ai_review_meta"]["review_flags"]
    assert q2["ai_review_meta"]["confidence"] <= 0.55

    q3 = normalized["sections"][0]["parts"][0]["question_groups"][1]["questions"][0]
    assert "MISSING_VISUAL" in q3["ai_review_meta"]["review_flags"]
    assert "LOW_CONFIDENCE" in q3["ai_review_meta"]["review_flags"]
    assert q3["ai_review_meta"]["answer_source"] == "subjective"

    summary = normalized["summary"]
    assert summary["questions_count"] == 3
    assert summary["missing_answers_count"] == 1
    assert summary["missing_visuals_count"] == 1
    assert summary["uncertain_type_count"] == 1
    assert summary["low_confidence_count"] == 2
    assert summary["needs_review_count"] == 3


@pytest.mark.asyncio
async def test_async_import_job_transitions_and_auto_suggests_answers() -> None:
    agent._LOCAL_IMPORT_JOBS.clear()
    recorded_stages: list[str] = []

    orig_save = agent._save_import_job

    async def _spy_save(snapshot: dict) -> None:
        stage = str(snapshot.get("stage"))
        if not recorded_stages or recorded_stages[-1] != stage:
            recorded_stages.append(stage)
        await orig_save(snapshot)

    fake_extract = {
        "title": "Reading Demo",
        "time_limit_minutes": 20,
        "sections": [
            {
                "name": "Reading",
                "skill_area": "reading",
                "parts": [
                    {
                        "name": "Passage 1",
                        "passage": {"title": "Ocean", "content": "The ocean covers over 70% of Earth."},
                        "question_groups": [
                            {
                                "name": "Questions 1",
                                "question_type": "true_false_not_given",
                                "questions": [
                                    {
                                        "question_number": 1,
                                        "question_type": "true_false_not_given",
                                        "question_text": "The ocean covers more than half of Earth.",
                                        "correct_answer": "",
                                        "confidence": 0.85,
                                    }
                                ],
                            }
                        ],
                    }
                ],
            }
        ],
    }

    fake_suggest = {
        "suggestions": [
            {
                "question_id": "1",
                "correct_answer": "TRUE",
                "confidence": 0.94,
                "evidence_quote": "The ocean covers over 70% of Earth.",
                "reasoning": "70% lớn hơn một nửa.",
            }
        ]
    }

    with (
        patch.object(agent, "_save_import_job", side_effect=_spy_save),
        patch.object(agent.redis_manager, "redis_client", None),
        patch.object(agent, "call_gemini_multimodal_json", new=AsyncMock(side_effect=[fake_extract, fake_suggest])),
    ):
        job = await agent.create_import_job(
            owner_id="teacher-1",
            file_name="demo.docx",
            skill_hint="reading",
            auto_explanations=True,
            auto_suggest_answers=True,
        )
        assert job["status"] == "queued"

        await agent.run_import_job(
            job_id=job["job_id"],
            raw_bytes=_build_minimal_docx_with_table(),
            file_name="demo.docx",
            skill_hint="reading",
            auto_explanations=True,
            auto_suggest_answers=True,
        )

        final = await agent.get_import_job(job["job_id"])

    assert final is not None
    assert final["status"] == "completed"
    assert final["progress_percent"] == 100
    assert recorded_stages == [
        "queued",
        "extracting_media",
        "parsing_structure",
        "inferring_answers",
        "completed",
    ]
    res = final["result"]
    assert res["summary"]["ai_suggested_count"] == 1
    assert res["summary"]["needs_review_count"] == 1
    q_meta = res["sections"][0]["parts"][0]["question_groups"][0]["questions"][0]["ai_review_meta"]
    assert q_meta["suggested_answer"] == "TRUE"
    assert q_meta["answer_source"] == "ai_inferred"
    assert q_meta["evidence_quote"] == "The ocean covers over 70% of Earth."


def test_question_response_accepts_float_points_and_dict_tags() -> None:
    resp = QuestionResponse(
        id=uuid.uuid4(),
        question_type="writing_task_1",
        points=0.5,
        tags={"task_type": "writing_task_1"},
        order_number=1,
        status="active",
    )
    assert resp.points == 0.5
    assert resp.tags == {"task_type": "writing_task_1"}
