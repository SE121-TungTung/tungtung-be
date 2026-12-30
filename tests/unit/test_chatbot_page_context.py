import json

from app.schemas.ai.chatbot import PageContext, sanitize_page_context


def test_sanitize_page_context_drops_exam_routes():
    for route in (
        "/student/tests/abc/take/def",
        "/student/adaptive-quiz/12345",
        "/student/placement-test/take",
    ):
        assert (
            sanitize_page_context(
                PageContext(route=route, page_name="Active Exam", summary="secret")
            )
            is None
        )


def test_sanitize_page_context_strips_html_and_enforces_cap():
    ctx = PageContext(
        route="/student/results/attempt-1",
        page_name="Kết quả <script>bad()</script> bài thi",
        entity_type="attempt",
        entity_id="attempt-1",
        active_tab="reading",
        summary="<b>Reading Band 6.5</b> " + ("X" * 560),
        metrics={f"k{i}": f"v{i}" for i in range(12)},
        highlights=[f"<div>Mục {i}</div> " + ("Y" * 160) for i in range(10)],
    )
    cleaned = sanitize_page_context(ctx)
    assert cleaned is not None
    assert "<script>" not in cleaned["page_name"]
    assert "<b>" not in cleaned.get("summary", "")
    assert len(cleaned.get("metrics", {})) <= 8
    assert len(cleaned.get("highlights", [])) <= 6
    assert len(json.dumps(cleaned, ensure_ascii=False)) <= 1500


def test_sanitize_page_context_preserves_valid_result_context():
    ctx = PageContext(
        route="/student/results/att-99",
        page_name="Kết quả bài thi",
        entity_type="attempt",
        entity_id="att-99",
        active_tab="listening",
        summary="Listening Band 7.0 (30/40)",
        metrics={"band": "7.0", "correct": "30/40"},
        highlights=["Đã hoàn tất chấm AI"],
    )
    cleaned = sanitize_page_context(ctx)
    assert cleaned == {
        "route": "/student/results/att-99",
        "page_name": "Kết quả bài thi",
        "entity_type": "attempt",
        "entity_id": "att-99",
        "active_tab": "listening",
        "summary": "Listening Band 7.0 (30/40)",
        "metrics": {"band": "7.0", "correct": "30/40"},
        "highlights": ["Đã hoàn tất chấm AI"],
    }
