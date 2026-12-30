"""Dual-sink Custom Metrics (Prometheus /metrics + Datadog DogStatsD).

Design rules:
- Strictly low-cardinality tags only (service, method, route_group, status_class,
  resource, role, downstream, algorithm). NEVER pass user_id, request_id, or raw UUIDs.
- Fail-silent if optional libraries (`prometheus_client`, `datadog`) or Datadog Agent
  are unavailable (safe for local dev and unit tests).
"""

from __future__ import annotations

import logging
import os
from typing import Any, Optional

logger = logging.getLogger(__name__)

# ── Optional Prometheus metrics ───────────────────────────────────────────
try:
    from prometheus_client import Counter, Gauge, Histogram  # type: ignore

    PROM_HTTP_REQUESTS = Counter(
        "tungtung_http_requests_total",
        "Total HTTP requests grouped by route prefix and status class",
        ["method", "route_group", "status_class"],
    )
    PROM_HTTP_LATENCY_MS = Histogram(
        "tungtung_http_request_duration_ms",
        "HTTP request duration in milliseconds",
        ["route_group"],
        buckets=(10, 25, 50, 100, 200, 400, 750, 1500, 3000, 10000),
    )
    PROM_RATE_LIMIT_REJECTED = Counter(
        "tungtung_rate_limit_rejected_total",
        "Total requests rejected with HTTP 429 by RateLimiter",
        ["resource", "role"],
    )
    PROM_CIRCUIT_BREAKER_STATE = Gauge(
        "tungtung_circuit_breaker_open",
        "Circuit breaker state (0=closed, 1=open)",
        ["downstream"],
    )
    PROM_DB_POOL_CHECKEDOUT = Gauge(
        "tungtung_db_pool_checkedout",
        "Number of SQLAlchemy pool connections currently checked out",
    )
    PROM_DB_POOL_OVERFLOW = Gauge(
        "tungtung_db_pool_overflow",
        "Number of SQLAlchemy overflow connections",
    )
    PROM_SCHEDULE_SOLVE_MS = Histogram(
        "tungtung_schedule_solve_duration_ms",
        "Scheduling solver execution duration in milliseconds",
        ["algorithm"],
        buckets=(100, 500, 1000, 2500, 5000, 10000, 30000, 60000),
    )
    PROM_SCHEDULE_RUNS = Counter(
        "tungtung_schedule_runs_total",
        "Total scheduling solver runs",
        ["algorithm", "status"],
    )
    PROM_AI_REQUESTS = Counter(
        "tungtung_ai_requests_total",
        "Total downstream AI service calls",
        ["ai_service", "operation", "status"],
    )
    PROM_AI_LATENCY_MS = Histogram(
        "tungtung_ai_request_duration_ms",
        "Downstream AI call duration in milliseconds",
        ["ai_service", "operation"],
        buckets=(50, 150, 300, 750, 1500, 3000, 6000, 15000, 30000, 60000),
    )
    PROM_CELERY_TASKS = Counter(
        "tungtung_celery_tasks_total",
        "Total Celery task executions",
        ["task", "status"],
    )
    PROM_CELERY_DURATION_MS = Histogram(
        "tungtung_celery_task_duration_ms",
        "Celery task execution duration in milliseconds",
        ["task"],
        buckets=(50, 200, 500, 1000, 5000, 15000, 60000, 300000),
    )
    PROM_AUTH_EVENTS = Counter(
        "tungtung_auth_events_total",
        "Authentication events by action and outcome",
        ["action", "outcome"],
    )
    PROM_PAYMENT_EVENTS = Counter(
        "tungtung_payment_events_total",
        "Payment checkout and webhook events",
        ["gateway", "stage", "outcome"],
    )
    _PROM_AVAILABLE = True
except Exception:
    _PROM_AVAILABLE = False


# ── Optional Datadog DogStatsD ────────────────────────────────────────────
_STATSD = None


def _get_statsd():
    global _STATSD
    if _STATSD is not None:
        return _STATSD
    host = os.getenv("DD_AGENT_HOST", "").strip()
    if not host:
        return None
    try:
        from datadog import DogStatsd  # type: ignore

        port = int(os.getenv("DD_DOGSTATSD_PORT", "8125"))
        env_name = os.getenv("DD_ENV", "production")
        service_name = os.getenv("DD_SERVICE", "tungtung-be")
        _STATSD = DogStatsd(
            host=host,
            port=port,
            namespace="tungtung",
            constant_tags=[f"env:{env_name}", f"service:{service_name}"],
        )
        return _STATSD
    except Exception as exc:
        logger.debug("DogStatsD unavailable: %s", exc)
        return None


def _safe_tag(val: Optional[str], default: str = "unknown") -> str:
    if not val:
        return default
    cleaned = "".join(ch if ch.isalnum() or ch in "_-/" else "_" for ch in str(val).lower())
    return cleaned[:48] or default


def record_http_request(method: str, route_group: str, status_code: int, latency_ms: float) -> None:
    status_class = f"{int(status_code) // 100}xx"
    m_tag = _safe_tag(method)
    r_tag = _safe_tag(route_group)

    if _PROM_AVAILABLE:
        try:
            PROM_HTTP_REQUESTS.labels(method=m_tag, route_group=r_tag, status_class=status_class).inc()
            PROM_HTTP_LATENCY_MS.labels(route_group=r_tag).observe(latency_ms)
        except Exception:
            pass

    sd = _get_statsd()
    if sd is not None:
        try:
            tags = [f"method:{m_tag}", f"route_group:{r_tag}", f"status_class:{status_class}"]
            sd.increment("http.requests", tags=tags)
            sd.distribution("http.latency_ms", latency_ms, tags=tags)
        except Exception:
            pass


def record_rate_limit_rejected(resource: str, role: Optional[str] = None) -> None:
    res_tag = _safe_tag(resource)
    role_tag = _safe_tag(role, default="anonymous")

    if _PROM_AVAILABLE:
        try:
            PROM_RATE_LIMIT_REJECTED.labels(resource=res_tag, role=role_tag).inc()
        except Exception:
            pass

    sd = _get_statsd()
    if sd is not None:
        try:
            sd.increment("rate_limit.rejected", tags=[f"resource:{res_tag}", f"role:{role_tag}"])
        except Exception:
            pass


def set_circuit_breaker_state(downstream: str, is_open: bool) -> None:
    ds_tag = _safe_tag(downstream)
    val = 1 if is_open else 0

    if _PROM_AVAILABLE:
        try:
            PROM_CIRCUIT_BREAKER_STATE.labels(downstream=ds_tag).set(val)
        except Exception:
            pass

    sd = _get_statsd()
    if sd is not None:
        try:
            sd.gauge("circuit_breaker.open", val, tags=[f"downstream:{ds_tag}"])
        except Exception:
            pass


def update_db_pool_metrics(engine: Any) -> None:
    try:
        pool = getattr(engine, "pool", None)
        if pool is None or not hasattr(pool, "checkedout"):
            return
        checkedout = int(pool.checkedout())
        overflow = max(0, int(pool.overflow())) if hasattr(pool, "overflow") else 0
    except Exception:
        return

    if _PROM_AVAILABLE:
        try:
            PROM_DB_POOL_CHECKEDOUT.set(checkedout)
            PROM_DB_POOL_OVERFLOW.set(overflow)
        except Exception:
            pass

    sd = _get_statsd()
    if sd is not None:
        try:
            sd.gauge("db.pool.checkedout", checkedout)
            sd.gauge("db.pool.overflow", overflow)
        except Exception:
            pass


def record_schedule_solve_ms(algorithm: str, duration_ms: float, status: str = "completed") -> None:
    alg_tag = _safe_tag(algorithm)
    status_tag = _safe_tag(status)

    if _PROM_AVAILABLE:
        try:
            PROM_SCHEDULE_SOLVE_MS.labels(algorithm=alg_tag).observe(duration_ms)
            PROM_SCHEDULE_RUNS.labels(algorithm=alg_tag, status=status_tag).inc()
        except Exception:
            pass

    sd = _get_statsd()
    if sd is not None:
        try:
            tags = [f"algorithm:{alg_tag}", f"status:{status_tag}"]
            sd.distribution("schedule.solve_ms", duration_ms, tags=tags)
            sd.increment("schedule.runs", tags=tags)
        except Exception:
            pass


def record_ai_call(
    ai_service: str,
    operation: str,
    status: str,
    latency_ms: Optional[float] = None,
) -> None:
    svc_tag = _safe_tag(ai_service)
    op_tag = _safe_tag(operation)
    st_tag = _safe_tag(status)

    if _PROM_AVAILABLE:
        try:
            PROM_AI_REQUESTS.labels(ai_service=svc_tag, operation=op_tag, status=st_tag).inc()
            if latency_ms is not None:
                PROM_AI_LATENCY_MS.labels(ai_service=svc_tag, operation=op_tag).observe(latency_ms)
        except Exception:
            pass

    sd = _get_statsd()
    if sd is not None:
        try:
            tags = [f"ai_service:{svc_tag}", f"operation:{op_tag}", f"status:{st_tag}"]
            sd.increment("ai.requests", tags=tags)
            if latency_ms is not None:
                sd.distribution("ai.latency_ms", latency_ms, tags=tags)
        except Exception:
            pass


def record_celery_task(
    task_name: str,
    status: str,
    duration_ms: Optional[float] = None,
) -> None:
    short_name = str(task_name or "unknown").rsplit(".", 1)[-1]
    t_tag = _safe_tag(short_name)
    st_tag = _safe_tag(status)

    if _PROM_AVAILABLE:
        try:
            PROM_CELERY_TASKS.labels(task=t_tag, status=st_tag).inc()
            if duration_ms is not None:
                PROM_CELERY_DURATION_MS.labels(task=t_tag).observe(duration_ms)
        except Exception:
            pass

    sd = _get_statsd()
    if sd is not None:
        try:
            tags = [f"task:{t_tag}", f"status:{st_tag}"]
            sd.increment("celery.tasks", tags=tags)
            if duration_ms is not None:
                sd.distribution("celery.duration_ms", duration_ms, tags=tags)
        except Exception:
            pass


def record_auth_event(action: str, outcome: str) -> None:
    a_tag = _safe_tag(action)
    o_tag = _safe_tag(outcome)

    if _PROM_AVAILABLE:
        try:
            PROM_AUTH_EVENTS.labels(action=a_tag, outcome=o_tag).inc()
        except Exception:
            pass

    sd = _get_statsd()
    if sd is not None:
        try:
            sd.increment("auth.events", tags=[f"action:{a_tag}", f"outcome:{o_tag}"])
        except Exception:
            pass


def record_payment_event(
    gateway: str,
    stage: str,
    outcome: str,
    amount_vnd: Optional[float] = None,
) -> None:
    gw_tag = _safe_tag(gateway)
    st_tag = _safe_tag(stage)
    o_tag = _safe_tag(outcome)

    if _PROM_AVAILABLE:
        try:
            PROM_PAYMENT_EVENTS.labels(gateway=gw_tag, stage=st_tag, outcome=o_tag).inc()
        except Exception:
            pass

    sd = _get_statsd()
    if sd is not None:
        try:
            tags = [f"gateway:{gw_tag}", f"stage:{st_tag}", f"outcome:{o_tag}"]
            sd.increment("payment.events", tags=tags)
            if outcome == "success" and amount_vnd is not None and amount_vnd > 0:
                sd.distribution("payment.amount_vnd", float(amount_vnd), tags=[f"gateway:{gw_tag}", f"stage:{st_tag}"])
        except Exception:
            pass


def setup_prometheus_endpoint(app: Any) -> None:
    """Expose /metrics endpoint if prometheus_fastapi_instrumentator is installed."""
    try:
        from prometheus_fastapi_instrumentator import Instrumentator  # type: ignore

        Instrumentator(
            should_group_status_codes=True,
            should_ignore_untemplated=True,
            excluded_handlers=["/metrics", "/health", "/health/live"],
        ).instrument(app).expose(app, endpoint="/metrics", include_in_schema=False)
        logger.info("Prometheus /metrics endpoint enabled")
    except Exception as exc:
        logger.info("Prometheus instrumentator not active: %s", exc)
