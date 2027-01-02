from decimal import Decimal
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from app.services.roadmap.roadmap_service import _to_json_safe, roadmap_service


def test_to_json_safe_converts_decimal_and_uuid():
    practice_id = uuid4()
    result = _to_json_safe({"score": Decimal("87.50"), "practice_id": practice_id, "n": None})
    assert result["score"] == 87.5
    assert isinstance(result["score"], float)
    assert result["practice_id"] == str(practice_id)
    assert result["n"] is None
    assert _to_json_safe(None) == {}


def test_record_learning_event_rolls_back_and_reraises(monkeypatch):
    db = MagicMock()
    monkeypatch.setattr(
        roadmap_service,
        "get_or_create_student_roadmap",
        MagicMock(side_effect=RuntimeError("boom")),
    )

    with pytest.raises(RuntimeError, match="boom"):
        roadmap_service.record_learning_event(
            db, uuid4(), "pronunciation_completed", {"score": Decimal("80.00")}
        )

    db.rollback.assert_called_once()
