"""
Gemini client dùng chung cho các tính năng AI (tra từ điển, giải thích đáp án, pronunciation).
Ưu tiên các model ổn định, phản hồi nhanh (tắt thinking mặc định với tác vụ JSON ngắn)
và có cooldown circuit-breaker theo từng model khi gặp lỗi tạm thời (503/429/timeout/404).
"""
import json
import logging
import os
import time
from typing import Any, Optional

import httpx

from app.core.config import settings
from app.core.exceptions import APIException

logger = logging.getLogger(__name__)

AI_ERROR_MESSAGE = "AI server đang lỗi, hãy thử lại sau."

# Cooldown theo model khi gặp lỗi tạm thời (503/429/timeout) hoặc 404 để tránh lặp lại hàng chục giây ở request kế tiếp.
_MODEL_COOLDOWN_UNTIL: dict[str, float] = {}
_TRANSIENT_COOLDOWN_SEC = 60.0
_NOT_FOUND_COOLDOWN_SEC = 300.0


def reset_model_cooldowns() -> None:
    """Xóa trạng thái cooldown của các model Gemini (phục vụ kiểm thử hoặc khôi phục thủ công)."""
    _MODEL_COOLDOWN_UNTIL.clear()


def _ai_error(code: str = "AI_UNAVAILABLE", status_code: int = 503) -> APIException:
    return APIException(status_code=status_code, code=code, message=AI_ERROR_MESSAGE)


def _select_candidate_models(max_models: Optional[int] = None) -> list[str]:
    """Lọc danh sách candidate ưu tiên model chưa bị cooldown; nếu tất cả đang cooldown thì thử 1 model sớm hết hạn nhất."""
    raw_candidates = [
        settings.GEMINI_MODEL,
        "gemini-2.5-flash",
        "gemini-3.1-flash-lite",
        "gemini-3.5-flash-lite",
    ]
    deduped: list[str] = []
    for model_name in raw_candidates:
        if model_name and model_name not in deduped:
            deduped.append(model_name)

    now = time.monotonic()
    healthy = [m for m in deduped if now >= _MODEL_COOLDOWN_UNTIL.get(m, 0.0)]
    if healthy:
        selected = healthy
    elif deduped:
        selected = [min(deduped, key=lambda m: _MODEL_COOLDOWN_UNTIL.get(m, 0.0))]
    else:
        selected = []

    if max_models is not None and max_models > 0:
        return selected[:max_models]
    return selected


def _build_generation_config(
    model_name: str,
    temperature: float,
    thinking_budget: Optional[int],
    include_thinking: bool = True,
    max_output_tokens: Optional[int] = None,
) -> dict[str, Any]:
    config: dict[str, Any] = {
        "temperature": temperature,
        "responseMimeType": "application/json",
    }
    if max_output_tokens is not None and max_output_tokens > 0:
        config["maxOutputTokens"] = max_output_tokens
    if (
        include_thinking
        and thinking_budget is not None
        and model_name.startswith("gemini-2.5")
    ):
        config["thinkingConfig"] = {"thinkingBudget": thinking_budget}
    return config


async def call_gemini_multimodal_json(
    prompt: str,
    inline_parts: Optional[list[dict[str, Any]]] = None,
    *,
    temperature: float = 0.2,
    timeout: float = 90.0,
    max_models: Optional[int] = None,
    thinking_budget: Optional[int] = 0,
    max_output_tokens: Optional[int] = None,
) -> Any:
    """Gọi Gemini hỗ trợ multimodal (PDF/ảnh dạng inlineData) và trả về JSON đã parse."""
    api_key = settings.GEMINI_API_KEY or os.environ.get("GEMINI_API_KEY")
    if not api_key:
        logger.error("GEMINI_API_KEY is not configured")
        raise _ai_error("AI_NOT_CONFIGURED")

    parts: list[dict[str, Any]] = [{"text": prompt}]
    if inline_parts:
        parts.extend(inline_parts)

    models_to_try = _select_candidate_models(max_models=max_models)
    base = settings.GEMINI_API_URL.rstrip("/").replace("v1beta1", "v1beta")

    last_resp = None
    for model_name in models_to_try:
        endpoint = f"{base}/models/{model_name}:generateContent"
        use_thinking_cfg = thinking_budget is not None and model_name.startswith("gemini-2.5")

        for attempt in range(2 if use_thinking_cfg else 1):
            payload = {
                "contents": [{"role": "user", "parts": parts}],
                "generationConfig": _build_generation_config(
                    model_name=model_name,
                    temperature=temperature,
                    thinking_budget=thinking_budget,
                    include_thinking=(attempt == 0 and use_thinking_cfg),
                    max_output_tokens=max_output_tokens,
                ),
            }
            try:
                async with httpx.AsyncClient() as client:
                    resp = await client.post(endpoint, params={"key": api_key}, json=payload, timeout=timeout)
                    last_resp = resp
            except httpx.HTTPError as e:
                detail = str(e) or repr(e)
                logger.error("Gemini multimodal connection error with %s (%s): %s", model_name, type(e).__name__, detail)
                last_resp = None
                _MODEL_COOLDOWN_UNTIL[model_name] = time.monotonic() + _TRANSIENT_COOLDOWN_SEC
                break

            if resp is not None and resp.status_code == 200:
                _MODEL_COOLDOWN_UNTIL.pop(model_name, None)
                try:
                    data = resp.json()
                    text_result = data["candidates"][0]["content"]["parts"][0]["text"].strip()
                    if text_result.startswith("```"):
                        text_result = text_result.strip("`")
                        if text_result.lower().startswith("json"):
                            text_result = text_result[4:]
                    return json.loads(text_result.strip())
                except (KeyError, IndexError, ValueError) as e:
                    logger.error("Gemini multimodal parse error with %s: %s", model_name, e)
                    break

            if resp is not None and resp.status_code == 400 and attempt == 0 and use_thinking_cfg:
                logger.warning("Gemini model %s rejected thinkingConfig (400), retrying without it...", model_name)
                continue

            if resp is not None and resp.status_code == 404:
                _MODEL_COOLDOWN_UNTIL[model_name] = time.monotonic() + _NOT_FOUND_COOLDOWN_SEC
                break

            if resp is not None and resp.status_code in (429, 500, 502, 503, 504):
                _MODEL_COOLDOWN_UNTIL[model_name] = time.monotonic() + _TRANSIENT_COOLDOWN_SEC
                break

            break

    if last_resp is not None and last_resp.status_code != 200:
        logger.error("All Gemini multimodal models failed. Last status %s: %s", last_resp.status_code, last_resp.text[:300])
    raise _ai_error("AI_FAILED")


async def call_gemini_json(
    prompt: str,
    *,
    temperature: float = 0.4,
    timeout: float = 45.0,
    max_models: Optional[int] = None,
    thinking_budget: Optional[int] = 0,
    max_output_tokens: Optional[int] = None,
) -> Any:
    """Gọi Gemini, trả về JSON đã parse. Raise APIException(503) khi lỗi/thiếu key."""
    api_key = settings.GEMINI_API_KEY or os.environ.get("GEMINI_API_KEY")
    if not api_key:
        logger.error("GEMINI_API_KEY is not configured")
        raise _ai_error("AI_NOT_CONFIGURED")

    models_to_try = _select_candidate_models(max_models=max_models)
    base = settings.GEMINI_API_URL.rstrip("/").replace("v1beta1", "v1beta")

    last_resp = None
    for model_name in models_to_try:
        endpoint = f"{base}/models/{model_name}:generateContent"
        use_thinking_cfg = thinking_budget is not None and model_name.startswith("gemini-2.5")

        for attempt in range(2 if use_thinking_cfg else 1):
            payload = {
                "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                "generationConfig": _build_generation_config(
                    model_name=model_name,
                    temperature=temperature,
                    thinking_budget=thinking_budget,
                    include_thinking=(attempt == 0 and use_thinking_cfg),
                    max_output_tokens=max_output_tokens,
                ),
            }
            try:
                async with httpx.AsyncClient() as client:
                    resp = await client.post(endpoint, params={"key": api_key}, json=payload, timeout=timeout)
                    last_resp = resp
            except httpx.HTTPError as e:
                detail = str(e) or repr(e)
                logger.error("Gemini connection error with model %s (%s): %s", model_name, type(e).__name__, detail)
                last_resp = None
                _MODEL_COOLDOWN_UNTIL[model_name] = time.monotonic() + _TRANSIENT_COOLDOWN_SEC
                break  # Fail-fast sang model tiếp theo thay vì chờ lặp lại model vừa timeout

            if resp is not None and resp.status_code == 200:
                _MODEL_COOLDOWN_UNTIL.pop(model_name, None)
                try:
                    data = resp.json()
                    text_result = data["candidates"][0]["content"]["parts"][0]["text"].strip()
                    if text_result.startswith("```"):
                        text_result = text_result.strip("`")
                        if text_result.lower().startswith("json"):
                            text_result = text_result[4:]
                    return json.loads(text_result.strip())
                except (KeyError, IndexError, ValueError) as e:
                    logger.error("Gemini parse error with %s: %s", model_name, e)
                    break

            if resp is not None and resp.status_code == 400 and attempt == 0 and use_thinking_cfg:
                logger.warning("Gemini model %s rejected thinkingConfig (400), retrying without it...", model_name)
                continue

            if resp is not None and resp.status_code == 404:
                _MODEL_COOLDOWN_UNTIL[model_name] = time.monotonic() + _NOT_FOUND_COOLDOWN_SEC
                logger.warning("Gemini model %s returned status 404, attempting next candidate...", model_name)
                break

            if resp is not None and resp.status_code in (429, 500, 502, 503, 504):
                _MODEL_COOLDOWN_UNTIL[model_name] = time.monotonic() + _TRANSIENT_COOLDOWN_SEC
                logger.warning("Gemini model %s returned status %s, attempting next candidate...", model_name, resp.status_code)
                break

            break

    if last_resp is not None and last_resp.status_code != 200:
        logger.error("All Gemini candidate models failed. Last status %s: %s", last_resp.status_code, last_resp.text[:300])
    raise _ai_error("AI_FAILED")
