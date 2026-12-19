"""Supabase Storage service for private finance documents (receipts, exports)."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import quote

import httpx

from app.core.config import settings
from app.core.exceptions import APIException

logger = logging.getLogger(__name__)

SUPABASE_URI_PREFIX = "supabase://"


class SupabaseObjectNotFoundError(Exception):
    """Raised when a referenced object does not exist in Supabase Storage."""


class SupabaseStorageService:
    """Thin REST client around Supabase Storage for private buckets and signed URLs."""

    def __init__(self) -> None:
        self._ensured_buckets: set[str] = set()

    @staticmethod
    def is_supabase_ref(ref: Optional[str]) -> bool:
        return bool(ref and ref.startswith(SUPABASE_URI_PREFIX))

    @staticmethod
    def parse_ref(ref: str) -> tuple[str, str]:
        if not ref or not ref.startswith(SUPABASE_URI_PREFIX):
            raise ValueError(f"Invalid Supabase storage reference: {ref!r}")
        remainder = ref[len(SUPABASE_URI_PREFIX):].lstrip("/")
        if "/" not in remainder:
            raise ValueError(f"Malformed Supabase storage reference (missing object path): {ref!r}")
        bucket, object_path = remainder.split("/", 1)
        if not bucket or not object_path:
            raise ValueError(f"Malformed Supabase storage reference: {ref!r}")
        return bucket, object_path

    @staticmethod
    def is_configured() -> bool:
        return bool(settings.SUPABASE_URL and settings.SUPABASE_SERVICE_ROLE_KEY)

    def _require_config(self) -> tuple[str, str]:
        if not self.is_configured():
            raise APIException(
                status_code=503,
                code="STORAGE_NOT_CONFIGURED",
                message="Supabase Storage chưa được cấu hình (thiếu SUPABASE_URL hoặc SUPABASE_SERVICE_ROLE_KEY).",
            )
        return settings.SUPABASE_URL.rstrip("/"), settings.SUPABASE_SERVICE_ROLE_KEY  # type: ignore[union-attr, return-value]

    def _headers(self, extra: Optional[dict[str, str]] = None) -> dict[str, str]:
        _, key = self._require_config()
        headers = {
            "apikey": key,
            "Authorization": f"Bearer {key}",
        }
        if extra:
            headers.update(extra)
        return headers

    def ensure_private_bucket(self, bucket: Optional[str] = None) -> None:
        target_bucket = bucket or settings.SUPABASE_FINANCE_BUCKET
        if target_bucket in self._ensured_buckets:
            return

        base, _ = self._require_config()
        url = f"{base}/storage/v1/bucket"
        payload = {
            "id": target_bucket,
            "name": target_bucket,
            "public": False,
        }
        try:
            resp = httpx.post(
                url,
                headers=self._headers({"Content-Type": "application/json"}),
                json=payload,
                timeout=15.0,
            )
        except httpx.HTTPError as exc:
            logger.error("Failed to ensure Supabase bucket '%s': %s", target_bucket, exc)
            raise APIException(
                status_code=502,
                code="STORAGE_BUCKET_ERROR",
                message=f"Không thể kết nối Supabase Storage để kiểm tra bucket '{target_bucket}'.",
            )

        body_lower = resp.text.lower()
        if resp.status_code in (200, 201, 409) or (
            resp.status_code == 400 and ("already exists" in body_lower or "duplicate" in body_lower)
        ):
            self._ensured_buckets.add(target_bucket)
            return

        logger.error(
            "Failed to create/ensure Supabase bucket '%s': status=%s body=%s",
            target_bucket,
            resp.status_code,
            resp.text,
        )
        raise APIException(
            status_code=502,
            code="STORAGE_BUCKET_ERROR",
            message=f"Không thể khởi tạo private bucket '{target_bucket}' trên Supabase Storage.",
        )

    def upload_bytes(
        self,
        object_path: str,
        content: bytes,
        content_type: str,
        bucket: Optional[str] = None,
        upsert: bool = True,
    ) -> str:
        target_bucket = bucket or settings.SUPABASE_FINANCE_BUCKET
        self.ensure_private_bucket(target_bucket)

        base, _ = self._require_config()
        clean_path = object_path.lstrip("/")
        url = f"{base}/storage/v1/object/{target_bucket}/{clean_path}"
        headers = self._headers(
            {
                "Content-Type": content_type,
                "x-upsert": "true" if upsert else "false",
            }
        )
        try:
            resp = httpx.post(url, headers=headers, content=content, timeout=30.0)
        except httpx.HTTPError as exc:
            logger.error("Supabase upload error for %s/%s: %s", target_bucket, clean_path, exc)
            raise APIException(
                status_code=502,
                code="STORAGE_UPLOAD_FAILED",
                message="Không thể tải tệp lên Supabase Storage.",
            )

        if not (200 <= resp.status_code < 300):
            logger.error(
                "Supabase upload failed for %s/%s: status=%s body=%s",
                target_bucket,
                clean_path,
                resp.status_code,
                resp.text,
            )
            raise APIException(
                status_code=502,
                code="STORAGE_UPLOAD_FAILED",
                message="Tải tệp lên Supabase Storage thất bại.",
            )

        return f"{SUPABASE_URI_PREFIX}{target_bucket}/{clean_path}"

    def create_signed_url(
        self,
        storage_ref: str,
        expires_in: Optional[int] = None,
        download_filename: Optional[str] = None,
    ) -> tuple[str, datetime]:
        if self.is_supabase_ref(storage_ref):
            bucket, object_path = self.parse_ref(storage_ref)
        else:
            bucket, object_path = settings.SUPABASE_FINANCE_BUCKET, storage_ref.lstrip("/")

        ttl = expires_in if expires_in is not None else settings.SUPABASE_SIGNED_URL_EXPIRE_SECONDS
        base, _ = self._require_config()
        url = f"{base}/storage/v1/object/sign/{bucket}/{object_path}"
        try:
            resp = httpx.post(
                url,
                headers=self._headers({"Content-Type": "application/json"}),
                json={"expiresIn": ttl},
                timeout=15.0,
            )
        except httpx.HTTPError as exc:
            logger.error("Supabase sign error for %s/%s: %s", bucket, object_path, exc)
            raise APIException(
                status_code=502,
                code="STORAGE_SIGN_FAILED",
                message="Không thể tạo đường dẫn ký tạm thời từ Supabase Storage.",
            )

        if resp.status_code == 404 or (
            resp.status_code == 400 and "not found" in resp.text.lower()
        ):
            raise SupabaseObjectNotFoundError(storage_ref)

        if not (200 <= resp.status_code < 300):
            logger.error(
                "Supabase sign failed for %s/%s: status=%s body=%s",
                bucket,
                object_path,
                resp.status_code,
                resp.text,
            )
            raise APIException(
                status_code=502,
                code="STORAGE_SIGN_FAILED",
                message="Không thể ký đường dẫn tải tệp từ Supabase Storage.",
            )

        try:
            data = resp.json()
        except ValueError:
            raise APIException(
                status_code=502,
                code="STORAGE_SIGN_FAILED",
                message="Phản hồi không hợp lệ từ Supabase Storage khi ký URL.",
            )

        raw_signed = data.get("signedURL") or data.get("signedUrl")
        if not raw_signed:
            raise APIException(
                status_code=502,
                code="STORAGE_SIGN_FAILED",
                message="Supabase Storage không trả về signedURL.",
            )

        if raw_signed.startswith(("http://", "https://")):
            full_url = raw_signed
        elif raw_signed.startswith("/storage/v1/"):
            full_url = f"{base}{raw_signed}"
        else:
            full_url = f"{base}/storage/v1/{raw_signed.lstrip('/')}"

        if download_filename:
            sep = "&" if "?" in full_url else "?"
            full_url = f"{full_url}{sep}download={quote(download_filename)}"

        expires_at = datetime.now(timezone.utc) + timedelta(seconds=ttl)
        return full_url, expires_at

    def delete_object(self, storage_ref: str) -> None:
        if self.is_supabase_ref(storage_ref):
            bucket, object_path = self.parse_ref(storage_ref)
        else:
            bucket, object_path = settings.SUPABASE_FINANCE_BUCKET, storage_ref.lstrip("/")

        base, _ = self._require_config()
        url = f"{base}/storage/v1/object/{bucket}"
        try:
            resp = httpx.request(
                "DELETE",
                url,
                headers=self._headers({"Content-Type": "application/json"}),
                json={"prefixes": [object_path]},
                timeout=15.0,
            )
            if not (200 <= resp.status_code < 300):
                logger.warning(
                    "Supabase delete failed for %s/%s: status=%s body=%s",
                    bucket,
                    object_path,
                    resp.status_code,
                    resp.text,
                )
        except httpx.HTTPError as exc:
            logger.warning("Supabase delete error for %s/%s: %s", bucket, object_path, exc)


supabase_storage = SupabaseStorageService()
