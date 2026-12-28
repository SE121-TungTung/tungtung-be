"""Unit tests for Flashcard AI Study Quiz and Card Insight (with deterministic fallback)."""
from types import SimpleNamespace
from uuid import uuid4
import pytest

from app.services.flashcard.flashcard_ai_service import flashcard_ai_service
from app.schemas.flashcard.flashcard import (
    AIStudyQuizRequest,
    AIStudyQuizResponse,
    AICardInsightResponse,
)


def _make_sample_cards():
    return [
        SimpleNamespace(
            id=uuid4(),
            word="contemplate",
            ipa="ˈkɒntəmpleɪt",
            word_type="verb",
            definition_vi="suy ngẫm, cân nhắc kỹ lưỡng",
            definition_en="to look thoughtfully for a long time at",
            example_sentence="She paused to contemplate the breathtaking view.",
        ),
        SimpleNamespace(
            id=uuid4(),
            word="sustainable",
            ipa="səˈsteɪnəbl",
            word_type="adjective",
            definition_vi="bền vững, có thể duy trì lâu dài",
            definition_en="able to be maintained at a certain rate or level",
            example_sentence="Cities need sustainable energy sources for the future.",
        ),
        SimpleNamespace(
            id=uuid4(),
            word="collaborate",
            ipa="kəˈlæbəreɪt",
            word_type="verb",
            definition_vi="hợp tác, cộng tác",
            definition_en="to work jointly on an activity or project",
            example_sentence="Engineers collaborate closely with designers.",
        ),
        SimpleNamespace(
            id=uuid4(),
            word="resilient",
            ipa="rɪˈzɪliənt",
            word_type="adjective",
            definition_vi="kiên cường, hồi phục nhanh",
            definition_en="able to withstand or recover quickly from difficult conditions",
            example_sentence="The community remained resilient after the storm.",
        ),
    ]


@pytest.mark.asyncio
async def test_study_quiz_deterministic_fallback_valid_structure():
    cards = _make_sample_cards()
    source, questions = await flashcard_ai_service.generate_study_quiz(
        cards=cards, question_count=6, prefer_ai=False
    )
    assert source == "smart_local"
    assert len(questions) == 6

    resp = AIStudyQuizResponse(source=source, questions=questions)
    assert len(resp.questions) == 6
    for q in resp.questions:
        assert len(q.options) == 4
        assert len(set(q.options)) == 4
        assert 0 <= q.correct_index < 4
        assert q.prompt
        assert q.explanation_vi


@pytest.mark.asyncio
async def test_study_quiz_single_card_still_produces_4_options():
    cards = [_make_sample_cards()[0]]
    source, questions = await flashcard_ai_service.generate_study_quiz(
        cards=cards, question_count=3, prefer_ai=False
    )
    assert source == "smart_local"
    resp = AIStudyQuizResponse(source=source, questions=questions)
    assert len(resp.questions) >= 1
    for q in resp.questions:
        assert len(q.options) == 4
        assert 0 <= q.correct_index < 4


@pytest.mark.asyncio
async def test_card_insight_fallback_valid(monkeypatch):
    monkeypatch.setattr("app.core.config.settings.GEMINI_API_KEY", None)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    card = _make_sample_cards()[0]
    insight = await flashcard_ai_service.generate_card_insight(card=card)
    model = AICardInsightResponse(**insight)
    assert model.source == "smart_local"
    assert model.word == "contemplate"
    assert len(model.collocations) >= 1
    assert model.memory_tip_vi


def test_ai_study_quiz_request_bounds():
    req = AIStudyQuizRequest(question_count=8, use_ai=True)
    assert req.question_count == 8
    with pytest.raises(ValueError):
        AIStudyQuizRequest(question_count=2)
