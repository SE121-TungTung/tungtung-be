"""Unit tests for dual-sink custom metrics (Prometheus + Datadog DogStatsD) and Celery hooks."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app.core import celery_app as celery_module
from app.core import metrics


def _make_fake_statsd() -> MagicMock:
    sd = MagicMock()
    sd.increment = MagicMock()
    sd.gauge = MagicMock()
    sd.distribution = MagicMock()
    sd.histogram = MagicMock()
    return sd


def test_safe_tag_sanitizes_and_truncates():
    assert metrics._safe_tag(None) == "unknown"
    assert metrics._safe_tag("", default="anonymous") == "anonymous"
    assert metrics._safe_tag("GET /api/v1/auth!") == "get_/api/v1/auth_"
    assert len(metrics._safe_tag("a" * 100)) == 48


def test_all_metrics_helpers_emit_low_cardinality_dogstatsd_metrics():
    fake_sd = _make_fake_statsd()
    with patch.object(metrics, "_get_statsd", return_value=fake_sd):
        metrics.record_http_request("GET", "/api/v1/tests", 200, 123.4)
        metrics.record_rate_limit_rejected("public_lead", "guest")
        metrics.set_circuit_breaker_state("chatbot", True)

        fake_pool = SimpleNamespace(checkedout=lambda: 7, overflow=lambda: 2)
        fake_engine = SimpleNamespace(pool=fake_pool)
        metrics.update_db_pool_metrics(fake_engine)

        metrics.record_schedule_solve_ms("CP_SAT", 420.5, status="completed")
        metrics.record_ai_call("chatbot", "ask", "success", 310.2)
        metrics.record_celery_task("app.tasks.cleanup_guest.cleanup_expired_guests", "success", 88.0)
        metrics.record_auth_event("login_json", "failed")
        metrics.record_payment_event("INTERNAL_WALLET", "checkout", "success", 2500000)
        metrics.record_payment_event("VNPAY", "webhook", "failed", 2500000)

    inc_calls = [(c.args[0], c.kwargs.get("tags")) for c in fake_sd.increment.call_args_list]
    dist_calls = [(c.args[0], c.args[1], c.kwargs.get("tags")) for c in fake_sd.distribution.call_args_list]
    gauge_calls = [(c.args[0], c.args[1], c.kwargs.get("tags")) for c in fake_sd.gauge.call_args_list]

    assert ("http.requests", ["method:get", "route_group:/api/v1/tests", "status_class:2xx"]) in inc_calls
    assert ("rate_limit.rejected", ["resource:public_lead", "role:guest"]) in inc_calls
    assert ("schedule.runs", ["algorithm:cp_sat", "status:completed"]) in inc_calls
    assert ("ai.requests", ["ai_service:chatbot", "operation:ask", "status:success"]) in inc_calls
    assert ("celery.tasks", ["task:cleanup_expired_guests", "status:success"]) in inc_calls
    assert ("auth.events", ["action:login_json", "outcome:failed"]) in inc_calls
    assert ("payment.events", ["gateway:internal_wallet", "stage:checkout", "outcome:success"]) in inc_calls
    assert ("payment.events", ["gateway:vnpay", "stage:webhook", "outcome:failed"]) in inc_calls

    assert ("circuit_breaker.open", 1, ["downstream:chatbot"]) in gauge_calls
    assert ("db.pool.checkedout", 7, None) in gauge_calls
    assert ("db.pool.overflow", 2, None) in gauge_calls

    dist_names = [d[0] for d in dist_calls]
    assert "http.latency_ms" in dist_names
    assert "schedule.solve_ms" in dist_names
    assert "ai.latency_ms" in dist_names
    assert "celery.duration_ms" in dist_names
    # Only successful payments with positive amount should record payment.amount_vnd
    payment_dists = [d for d in dist_calls if d[0] == "payment.amount_vnd"]
    assert len(payment_dists) == 1
    assert payment_dists[0][1] == 2500000.0
    assert payment_dists[0][2] == ["gateway:internal_wallet", "stage:checkout"]


def test_metrics_helpers_are_fail_silent_when_statsd_raises_or_none():
    with patch.object(metrics, "_get_statsd", return_value=None):
        metrics.record_ai_call("grader", "writing", "fallback", 1200.0)
        metrics.record_celery_task("app.tasks.ga_tasks.run_ga", "failure", 500.0)
        metrics.record_auth_event("login", "success")
        metrics.record_payment_event("MOMO", "checkout", "pending")
        metrics.record_schedule_solve_ms("HYBRID", 900.0, status="no_feasible")

    broken_sd = _make_fake_statsd()
    broken_sd.increment.side_effect = RuntimeError("udp error")
    broken_sd.distribution.side_effect = RuntimeError("udp error")
    with patch.object(metrics, "_get_statsd", return_value=broken_sd):
        metrics.record_ai_call("recommendation", "recommend", "timeout", 12000.0)
        metrics.record_auth_event("refresh", "revoked")
        metrics.record_payment_event("VNPAY", "webhook", "success", 100000.0)


def test_celery_signals_track_duration_and_emit_once_per_task():
    celery_module._TASK_START_TIMES.clear()
    fake_task = SimpleNamespace(name="app.tasks.class_status_tasks.sync_class_statuses_daily")

    with patch.object(celery_module, "record_celery_task") as mock_rec:
        celery_module._on_task_prerun(task_id="task-123")
        celery_module._on_task_postrun(task_id="task-123", task=fake_task, state="FAILURE")

    assert "task-123" not in celery_module._TASK_START_TIMES
    mock_rec.assert_called_once()
    kwargs = mock_rec.call_args.kwargs
    assert kwargs["task_name"] == "app.tasks.class_status_tasks.sync_class_statuses_daily"
    assert kwargs["status"] == "failure"
    assert isinstance(kwargs["duration_ms"], float)
    assert kwargs["duration_ms"] >= 0.0
