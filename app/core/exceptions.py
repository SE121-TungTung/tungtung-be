from typing import Any
from fastapi import Request, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from app.schemas.base_schema import ErrorResponse, ErrorDetail
import logging

logger = logging.getLogger(__name__)

class APIException(Exception):
    def __init__(self, status_code: int, code: str, message: str, details: Any = None):
        super().__init__(message)

        self.status_code: int = status_code
        self.code: str = code
        self.message: str = message
        self.details: Any = details

class AIServiceException(APIException):
    def __init__(self, message: str, code: str = "AI_SERVICE_ERROR", status_code: int = 500, details: Any = None):
        super().__init__(status_code=status_code, code=code, message=message, details=details)

class AIConfigurationException(AIServiceException):
    def __init__(self, message: str, details: Any = None):
        super().__init__(message=message, code="AI_CONFIG_ERROR", status_code=500, details=details)

class AIRequestException(AIServiceException):
    def __init__(self, message: str, status_code: int = 500, details: Any = None):
        super().__init__(message=message, code="AI_REQUEST_ERROR", status_code=status_code, details=details)

async def api_exception_handler(request: Request, exc: APIException):
    error_content = ErrorResponse(
        success=False,
        error=ErrorDetail(
            code=exc.code,
            message=exc.message,
            details=exc.details
        )
    )
    headers = {}
    if exc.status_code == 429 and isinstance(exc.details, dict):
        if "limit" in exc.details:
            headers["X-RateLimit-Limit"] = str(exc.details["limit"])
        headers["X-RateLimit-Remaining"] = str(exc.details.get("remaining", 0))
        if exc.details.get("retry_after") is not None:
            headers["Retry-After"] = str(exc.details["retry_after"])
    return JSONResponse(
        status_code=exc.status_code,
        content=error_content.model_dump(),
        headers=headers,
    )

async def http_exception_handler(request: Request, exc: HTTPException):
    if isinstance(exc.detail, dict):
        code = str(exc.detail.get("code") or "HTTP_ERROR")
        message = str(exc.detail.get("message") or exc.detail)
        details = exc.detail.get("diff") if "diff" in exc.detail else exc.detail
    else:
        code = "HTTP_ERROR"
        message = str(exc.detail)
        details = None

    error_content = ErrorResponse(
        error=ErrorDetail(
            code=code,
            message=message,
            details=details,
        )
    )

    return JSONResponse(
        status_code=exc.status_code,
        content=error_content.model_dump()
    )

async def validation_exception_handler(request: Request, exc: RequestValidationError):
    """Bắt lỗi 422 khi Pydantic/FastAPI validate data đầu vào thất bại"""
    # Lấy chi tiết lỗi đầu tiên để báo cho user
    errors = exc.errors()
    error_msg = f"Invalid input: {errors[0]['msg']} (Location: {errors[0]['loc'][-1]})" if errors else "Validation Error"

    error_content = ErrorResponse(
        success=False,
        error=ErrorDetail(
            code="VALIDATION_ERROR",
            message=error_msg,
            details=errors # Trả về toàn bộ chi tiết mảng lỗi cho Frontend dễ debug
        )
    )
    return JSONResponse(
        status_code=422,
        content=error_content.model_dump()
    )

async def global_exception_handler(request: Request, exc: Exception):
    logger.exception("Unexpected error", exc_info=exc)

    error_content = ErrorResponse(
        error=ErrorDetail(
            code="INTERNAL_SERVER_ERROR",
            message="Unexpected server error",
            details=None
        )
    )

    headers = {}
    origin = request.headers.get("origin")
    if origin:
        from app.core.config import settings
        allowed = [str(o).rstrip("/") for o in (settings.BACKEND_CORS_ORIGINS or [])]
        if origin.rstrip("/") in allowed or "*" in allowed:
            headers = {
                "Access-Control-Allow-Origin": origin,
                "Access-Control-Allow-Credentials": "true",
                "Vary": "Origin",
            }

    return JSONResponse(
        status_code=500,
        content=error_content.model_dump(),
        headers=headers,
    )