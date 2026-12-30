"""Structured JSON Logging & Pure-ASGI Request Observability Middleware.

Features:
- Thread/async-safe Correlation ID (`X-Request-ID`) via ContextVar
- Structured JSON logs compatible with Datadog Log Management (auto-injects
  `dd.trace_id` & `dd.span_id` when ddtrace is active)
- Pure ASGI middleware (avoids Starlette BaseHTTPMiddleware buffering issues
  on SSE / WebSocket streams)
- Attaches `X-Request-ID`, `X-Process-Time-Ms`, and `X-RateLimit-*` headers
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
import uuid
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Optional

from app.core.metrics import record_http_request

request_id_ctx: ContextVar[str] = ContextVar("request_id", default="-")


def get_request_id() -> str:
    return request_id_ctx.get()


def set_request_id(req_id: str) -> None:
    request_id_ctx.set(req_id)


def _get_dd_trace_context() -> Dict[str, str]:
    try:
        from ddtrace import tracer  # type: ignore

        span = tracer.current_span()
        if span is not None:
            return {
                "dd.trace_id": str(span.trace_id),
                "dd.span_id": str(span.span_id),
            }
    except Exception:
        pass
    return {}


class JsonLogFormatter(logging.Formatter):
    """Formats log records as single-line JSON for Datadog / stdout log collectors."""

    def __init__(self, service_name: str = "tungtung-be", env_name: str = "production") -> None:
        super().__init__()
        self.service_name = service_name
        self.env_name = env_name

    def format(self, record: logging.LogRecord) -> str:
        payload: Dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "service": self.service_name,
            "env": self.env_name,
            "request_id": get_request_id(),
            "message": record.getMessage(),
        }
        payload.update(_get_dd_trace_context())

        # Include structured fields passed via `extra={...}`
        for key in (
            "method",
            "path",
            "status_code",
            "latency_ms",
            "client_ip",
            "user_id",
            "role",
            "downstream",
            "event",
        ):
            val = getattr(record, key, None)
            if val is not None:
                payload[key] = val

        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)

        return json.dumps(payload, ensure_ascii=False, default=str)


def configure_logging() -> None:
    """Configure root logger once. Uses JSON format when LOG_FORMAT=json (default in prod)."""
    log_level_name = os.getenv("LOG_LEVEL", "INFO").upper()
    log_level = getattr(logging, log_level_name, logging.INFO)
    log_format = os.getenv("LOG_FORMAT", "json").strip().lower()
    service_name = os.getenv("DD_SERVICE", "tungtung-be")
    env_name = os.getenv("DD_ENV", os.getenv("APP_ENV", "production"))

    root = logging.getLogger()
    root.setLevel(log_level)

    # Avoid duplicating handlers if re-imported during tests
    for h in list(root.handlers):
        root.removeHandler(h)

    handler = logging.StreamHandler(sys.stdout)
    if log_format == "json":
        handler.setFormatter(JsonLogFormatter(service_name=service_name, env_name=env_name))
    else:
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s")
        )
    root.addHandler(handler)

    # Quiet noisy third-party loggers while keeping app logs crisp
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)


access_logger = logging.getLogger("tungtung.access")


def _extract_header(headers: list[tuple[bytes, bytes]], name: bytes) -> Optional[str]:
    lower = name.lower()
    for k, v in headers:
        if k.lower() == lower:
            return v.decode("latin-1", errors="ignore").strip()
    return None


def _normalize_route_group(path: str) -> str:
    """Low-cardinality route bucket for DogStatsD / Prometheus tags."""
    if path.startswith("/api/v1/"):
        parts = path.split("/")
        if len(parts) >= 4:
            return f"/api/v1/{parts[3]}"
    return path if path in ("/", "/health", "/health/live", "/health/ready", "/metrics") else "/other"


class RequestObservabilityMiddleware:
    """Pure ASGI middleware for Request-ID propagation, timing headers, JSON access logs & metrics."""

    def __init__(self, app: Callable) -> None:
        self.app = app

    async def __call__(self, scope: Dict[str, Any], receive: Callable, send: Callable) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        headers = scope.get("headers") or []
        req_id = _extract_header(headers, b"x-request-id") or uuid.uuid4().hex[:16]
        token = request_id_ctx.set(req_id)

        method = scope.get("method", "GET")
        path = scope.get("path", "/")
        forwarded_for = _extract_header(headers, b"x-forwarded-for")
        if forwarded_for:
            client_ip = forwarded_for.split(",")[0].strip()
        else:
            client = scope.get("client")
            client_ip = client[0] if client else "unknown"

        started = time.perf_counter()
        status_code = 500

        async def send_wrapper(message: Dict[str, Any]) -> None:
            nonlocal status_code
            if message.get("type") == "http.response.start":
                status_code = int(message.get("status", 500))
                elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
                resp_headers = list(message.get("headers") or [])
                existing_keys = {k.lower() for k, _ in resp_headers}
                if b"x-request-id" not in existing_keys:
                    resp_headers.append((b"x-request-id", req_id.encode("latin-1")))
                if b"x-process-time-ms" not in existing_keys:
                    resp_headers.append((b"x-process-time-ms", f"{elapsed_ms:.2f}".encode("latin-1")))

                # Attach rate-limit headers if set on FastAPI Request.state
                state = scope.get("state") or {}
                rl_info = state.get("rate_limit_info") if isinstance(state, dict) else None
                if isinstance(rl_info, dict):
                    if b"x-ratelimit-limit" not in existing_keys and "limit" in rl_info:
                        resp_headers.append((b"x-ratelimit-limit", str(rl_info["limit"]).encode("latin-1")))
                    if b"x-ratelimit-remaining" not in existing_keys and "remaining" in rl_info:
                        resp_headers.append((b"x-ratelimit-remaining", str(rl_info["remaining"]).encode("latin-1")))

                message["headers"] = resp_headers
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
            route_group = _normalize_route_group(path)
            record_http_request(method=method, route_group=route_group, status_code=status_code, latency_ms=elapsed_ms)

            # Skip noisy health/metrics probes from access logs unless they fail
            if path not in ("/health", "/health/live", "/metrics") or status_code >= 400:
                access_logger.info(
                    "%s %s -> %s (%.1f ms)",
                    method,
                    path,
                    status_code,
                    elapsed_ms,
                    extra={
                        "event": "http_access",
                        "method": method,
                        "path": path,
                        "status_code": status_code,
                        "latency_ms": elapsed_ms,
                        "client_ip": client_ip,
                    },
                )
            request_id_ctx.reset(token)
