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


def record_schedule_solve_ms(algorithm: str, duration_ms: float) -> None:
    alg_tag = _safe_tag(algorithm)

    if _PROM_AVAILABLE:
        try:
            PROM_SCHEDULE_SOLVE_MS.labels(algorithm=alg_tag).observe(duration_ms)
        except Exception:
            pass

    sd = _get_statsd()
    if sd is not None:
        try:
            sd.histogram("schedule.solve_ms", duration_ms, tags=[f"algorithm:{alg_tag}"])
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
