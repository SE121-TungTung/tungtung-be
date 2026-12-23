from types import SimpleNamespace

from uuid import uuid4

from app.services.test.test import (
    _extract_unique_skills,
    compute_can_manage,
    compute_pass_rate,
    normalize_test_list_sort,
)


def test_normalize_test_list_sort_defaults_and_whitelist():
    assert normalize_test_list_sort(None, None) == ("created_at", True)
    assert normalize_test_list_sort("invalid_col", "asc") == ("created_at", False)
    assert normalize_test_list_sort("total_attempts", "desc") == ("total_attempts", True)
    assert normalize_test_list_sort("TITLE", "ASC") == ("title", False)
    assert normalize_test_list_sort("avg_score", "invalid") == ("avg_score", True)


def test_compute_pass_rate():
    assert compute_pass_rate(0, 0) is None
    assert compute_pass_rate(4, 3) == 75.0
    assert compute_pass_rate(3, 1) == 33.3
    assert compute_pass_rate(5, 0) == 0.0


def test_extract_unique_skills_preserves_order_and_dedupes():
    class FakeEnum:
        def __init__(self, value):
            self.value = value

    sections = [
        SimpleNamespace(order_number=2, skill_area=FakeEnum("writing")),
        SimpleNamespace(order_number=1, skill_area=FakeEnum("reading")),
        SimpleNamespace(order_number=3, skill_area=FakeEnum("reading")),
        SimpleNamespace(order_number=4, skill_area="speaking"),
    ]
    assert _extract_unique_skills(sections) == ["reading", "writing", "speaking"]


def test_compute_can_manage():
    me = uuid4()
    other = uuid4()
    my_class = uuid4()
    other_class = uuid4()

    # Admin (not limited) always true
    assert compute_can_manage(other, other_class, me, [], False) is True
    # Owner
    assert compute_can_manage(me, None, me, [], True) is True
    # Managed class
    assert compute_can_manage(other, my_class, me, [my_class], True) is True
    # Another teacher's free practice test
    assert compute_can_manage(other, None, me, [my_class], True) is False
    # Another teacher's unmanaged class test
    assert compute_can_manage(other, other_class, me, [my_class], True) is False
