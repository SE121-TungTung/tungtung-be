"""Unit tests for Architecture A1 cloud storage migration (Cloudinary + Supabase Storage)."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

from app.core.exceptions import APIException
from app.models.finance import ExportJobStatus, PaymentGateway, PaymentStatus, ReportType
from app.models.user import UserRole
from app.services.academic.certificate_service import CertificateService
from app.services.finance.payment_service import PaymentService
from app.services.finance.report_service import ReportService
from app.services.infra.supabase_storage import (
    SupabaseObjectNotFoundError,
    SupabaseStorageService,
)


def _mock_response(status_code: int, json_data=None, text: str = "") -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = text
    resp.json.return_value = json_data if json_data is not None else {}
    return resp


class TestSupabaseStorageService:
    def test_is_supabase_ref_and_parse(self):
        assert SupabaseStorageService.is_supabase_ref("supabase://finance-private/receipts/abc.pdf")
        assert not SupabaseStorageService.is_supabase_ref("/receipts/abc.pdf")
        assert not SupabaseStorageService.is_supabase_ref(None)

        bucket, path = SupabaseStorageService.parse_ref("supabase://finance-private/receipts/abc.pdf")
        assert bucket == "finance-private"
        assert path == "receipts/abc.pdf"

        with pytest.raises(ValueError):
            SupabaseStorageService.parse_ref("supabase://only-bucket")

    def test_missing_service_role_key_raises_503(self):
        svc = SupabaseStorageService()
        with patch("app.services.infra.supabase_storage.settings") as mock_settings:
            mock_settings.SUPABASE_URL = "https://demo.supabase.co"
            mock_settings.SUPABASE_SERVICE_ROLE_KEY = None
            mock_settings.SUPABASE_FINANCE_BUCKET = "finance-private"

            with pytest.raises(APIException) as exc_info:
                svc.upload_bytes("receipts/1.pdf", b"%PDF-1.4", "application/pdf")

            assert exc_info.value.status_code == 503
            assert exc_info.value.code == "STORAGE_NOT_CONFIGURED"

    def test_upload_bytes_ensures_private_bucket_and_upserts(self):
        svc = SupabaseStorageService()
        with (
            patch("app.services.infra.supabase_storage.settings") as mock_settings,
            patch("app.services.infra.supabase_storage.httpx.post") as mock_post,
        ):
            mock_settings.SUPABASE_URL = "https://demo.supabase.co/"
            mock_settings.SUPABASE_SERVICE_ROLE_KEY = "service-role-secret"
            mock_settings.SUPABASE_FINANCE_BUCKET = "finance-private"

            mock_post.side_effect = [
                _mock_response(201, {"name": "finance-private"}),
                _mock_response(200, {"Key": "finance-private/receipts/1.pdf"}),
            ]

            ref = svc.upload_bytes("receipts/1.pdf", b"%PDF-1.4", "application/pdf")

            assert ref == "supabase://finance-private/receipts/1.pdf"
            assert mock_post.call_count == 2

            bucket_call = mock_post.call_args_list[0]
            assert bucket_call.args[0] == "https://demo.supabase.co/storage/v1/bucket"
            assert bucket_call.kwargs["json"] == {
                "id": "finance-private",
                "name": "finance-private",
                "public": False,
            }

            upload_call = mock_post.call_args_list[1]
            assert upload_call.args[0] == "https://demo.supabase.co/storage/v1/object/finance-private/receipts/1.pdf"
            assert upload_call.kwargs["headers"]["x-upsert"] == "true"
            assert upload_call.kwargs["headers"]["Content-Type"] == "application/pdf"
            assert upload_call.kwargs["content"] == b"%PDF-1.4"

            # Subsequent upload skips bucket check thanks to cache
            mock_post.reset_mock()
            mock_post.side_effect = None
            mock_post.return_value = _mock_response(200, {})
            ref2 = svc.upload_bytes("exports/2.xlsx", b"PK\x03\x04", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            assert ref2 == "supabase://finance-private/exports/2.xlsx"
            assert mock_post.call_count == 1

    @pytest.mark.parametrize(
        "raw_signed,download_filename,expected_prefix",
        [
            (
                "/object/sign/finance-private/receipts/a.pdf?token=tok1",
                None,
                "https://demo.supabase.co/storage/v1/object/sign/finance-private/receipts/a.pdf?token=tok1",
            ),
            (
                "/storage/v1/object/sign/finance-private/receipts/a.pdf?token=tok2",
                None,
                "https://demo.supabase.co/storage/v1/object/sign/finance-private/receipts/a.pdf?token=tok2",
            ),
            (
                "https://cdn.example.com/signed/a.xlsx?token=tok3",
                "bao_cao_revenue.xlsx",
                "https://cdn.example.com/signed/a.xlsx?token=tok3&download=bao_cao_revenue.xlsx",
            ),
        ],
    )
    def test_create_signed_url_normalization(self, raw_signed, download_filename, expected_prefix):
        svc = SupabaseStorageService()
        with (
            patch("app.services.infra.supabase_storage.settings") as mock_settings,
            patch("app.services.infra.supabase_storage.httpx.post") as mock_post,
        ):
            mock_settings.SUPABASE_URL = "https://demo.supabase.co"
            mock_settings.SUPABASE_SERVICE_ROLE_KEY = "service-role-secret"
            mock_settings.SUPABASE_FINANCE_BUCKET = "finance-private"
            mock_settings.SUPABASE_SIGNED_URL_EXPIRE_SECONDS = 600
            mock_post.return_value = _mock_response(200, {"signedURL": raw_signed})

            url, expires_at = svc.create_signed_url(
                "supabase://finance-private/receipts/a.pdf",
                download_filename=download_filename,
            )

            assert url == expected_prefix
            assert expires_at > datetime.now(timezone.utc)

    def test_create_signed_url_404_raises_not_found(self):
        svc = SupabaseStorageService()
        with (
            patch("app.services.infra.supabase_storage.settings") as mock_settings,
            patch("app.services.infra.supabase_storage.httpx.post") as mock_post,
        ):
            mock_settings.SUPABASE_URL = "https://demo.supabase.co"
            mock_settings.SUPABASE_SERVICE_ROLE_KEY = "service-role-secret"
            mock_settings.SUPABASE_FINANCE_BUCKET = "finance-private"
            mock_settings.SUPABASE_SIGNED_URL_EXPIRE_SECONDS = 600
            mock_post.return_value = _mock_response(404, text="Object not found")

            with pytest.raises(SupabaseObjectNotFoundError):
                svc.create_signed_url("supabase://finance-private/receipts/missing.pdf")


class TestCertificateCloudUpload:
    def test_generate_pdf_uploads_to_cloudinary_without_local_file(self):
        service = CertificateService()
        code = f"LOTUS-TEST-{uuid4().hex[:6]}"
        be_root = Path(__file__).resolve().parents[2]
        local_cert_path = be_root / "media" / "certificates" / f"cert_{code}.pdf"

        expected_url = f"https://res.cloudinary.com/demo/raw/upload/v1/certificates/cert_{code}.pdf"
        with patch(
            "app.services.academic.certificate_service.upload_bytes_to_cloudinary",
            return_value={
                "file_url": expected_url,
                "public_id": f"certificates/cert_{code}.pdf",
                "resource_type": "raw",
                "bytes": 1234,
            },
        ) as mock_upload:
            url = service._generate_pdf(
                student_name="Nguyễn Văn A",
                course_name="IELTS Foundation",
                issue_date="December 19, 2026",
                code=code,
            )

        assert url == expected_url
        assert not local_cert_path.exists()
        call_kwargs = mock_upload.call_args.kwargs
        assert call_kwargs["file_bytes"].startswith(b"%PDF-")
        assert call_kwargs["filename"] == f"cert_{code}.pdf"
        assert call_kwargs["folder_name"] == "certificates"
        assert call_kwargs["resource_type"] == "raw"


class TestPaymentReceiptSupabase:
    def _make_payment(self, receipt_url=None):
        return SimpleNamespace(
            id=uuid4(),
            invoice_id=uuid4(),
            student_id=uuid4(),
            amount=Decimal("2500000"),
            gateway=PaymentGateway.CASH,
            status=PaymentStatus.SUCCESS,
            idempotency_key=f"key-{uuid4().hex}",
            gateway_transaction_id=None,
            gateway_response=None,
            paid_at=datetime.now(timezone.utc),
            receipt_url=receipt_url,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )

    def test_get_receipt_migrates_legacy_or_missing_ref(self):
        service = PaymentService()
        payment = self._make_payment(receipt_url="/receipts/legacy.pdf")
        user = SimpleNamespace(id=payment.student_id, role=UserRole.STUDENT)

        db = MagicMock()
        db.query.return_value.filter.return_value.first.return_value = payment
        expires_at = datetime.now(timezone.utc)
        storage_ref = f"supabase://finance-private/receipts/{payment.id}.pdf"
        signed_url = f"https://demo.supabase.co/storage/v1/object/sign/finance-private/receipts/{payment.id}.pdf?token=abc"

        with (
            patch("app.services.finance.payment_service.supabase_storage.upload_bytes", return_value=storage_ref) as mock_upload,
            patch("app.services.finance.payment_service.supabase_storage.create_signed_url", return_value=(signed_url, expires_at)) as mock_sign,
        ):
            res = service.get_receipt(db, payment.id, user)

        assert res.payment_id == payment.id
        assert res.receipt_url == signed_url
        assert res.expires_at == expires_at
        assert payment.receipt_url == storage_ref
        assert mock_upload.call_count == 1
        assert mock_upload.call_args.kwargs["content"].startswith(b"%PDF-")
        assert mock_sign.call_count == 1
        db.commit.assert_called_once()

    def test_get_receipt_reuses_existing_supabase_ref(self):
        service = PaymentService()
        payment_id = uuid4()
        storage_ref = f"supabase://finance-private/receipts/{payment_id}.pdf"
        payment = self._make_payment(receipt_url=storage_ref)
        payment.id = payment_id
        user = SimpleNamespace(id=payment.student_id, role=UserRole.STUDENT)

        db = MagicMock()
        db.query.return_value.filter.return_value.first.return_value = payment
        expires_at = datetime.now(timezone.utc)
        signed_url = "https://demo.supabase.co/storage/v1/object/sign/finance-private/receipts/reused.pdf?token=xyz"

        with (
            patch("app.services.finance.payment_service.supabase_storage.upload_bytes") as mock_upload,
            patch("app.services.finance.payment_service.supabase_storage.create_signed_url", return_value=(signed_url, expires_at)),
        ):
            res = service.get_receipt(db, payment.id, user)

        assert res.receipt_url == signed_url
        mock_upload.assert_not_called()
        db.commit.assert_not_called()

    def test_get_receipt_regenerates_on_object_not_found(self):
        service = PaymentService()
        payment_id = uuid4()
        storage_ref = f"supabase://finance-private/receipts/{payment_id}.pdf"
        payment = self._make_payment(receipt_url=storage_ref)
        payment.id = payment_id
        user = SimpleNamespace(id=payment.student_id, role=UserRole.STUDENT)

        db = MagicMock()
        db.query.return_value.filter.return_value.first.return_value = payment
        expires_at = datetime.now(timezone.utc)
        signed_url = "https://demo.supabase.co/storage/v1/object/sign/finance-private/receipts/fixed.pdf?token=new"

        with (
            patch("app.services.finance.payment_service.supabase_storage.upload_bytes", return_value=storage_ref) as mock_upload,
            patch(
                "app.services.finance.payment_service.supabase_storage.create_signed_url",
                side_effect=[SupabaseObjectNotFoundError(storage_ref), (signed_url, expires_at)],
            ) as mock_sign,
        ):
            res = service.get_receipt(db, payment.id, user)

        assert res.receipt_url == signed_url
        assert mock_upload.call_count == 1
        assert mock_sign.call_count == 2
        db.commit.assert_called_once()

    def test_to_response_masks_internal_supabase_uri(self):
        service = PaymentService()
        payment = self._make_payment(receipt_url="supabase://finance-private/receipts/abc.pdf")
        resp = service._to_response(payment)
        assert resp.receipt_url is None


class TestReportExportSupabase:
    def test_process_export_uploads_xlsx_to_supabase_without_local_file(self):
        service = ReportService()
        job_id = uuid4()
        job = SimpleNamespace(
            id=job_id,
            report_type=ReportType.REVENUE,
            status=ExportJobStatus.PENDING,
            filters={},
            file_url=None,
            error_message=None,
            completed_at=None,
        )
        be_root = Path(__file__).resolve().parents[2]
        local_export_path = be_root / "media" / "exports" / f"{job_id}.xlsx"
        storage_ref = f"supabase://finance-private/exports/{job_id}.xlsx"

        from app.schemas.finance.report import RevenueReportResponse

        db = MagicMock()
        db.query.return_value.filter.return_value.first.return_value = job
        fake_report = RevenueReportResponse(
            total_revenue=Decimal("5000000"),
            total_invoices=2,
            avg_payment_value=Decimal("2500000"),
            breakdown_by_course=[],
        )

        with (
            patch("app.core.database.SessionLocal", return_value=db),
            patch.object(service, "get_revenue_report", return_value=fake_report),
            patch("app.services.finance.report_service.supabase_storage.upload_bytes", return_value=storage_ref) as mock_upload,
        ):
            service._process_export(job_id)

        assert job.status == ExportJobStatus.COMPLETED
        assert job.file_url == storage_ref
        assert not local_export_path.exists()
        assert mock_upload.call_count == 1
        assert mock_upload.call_args.kwargs["object_path"] == f"exports/{job_id}.xlsx"
        assert mock_upload.call_args.kwargs["content"].startswith(b"PK")

    def test_get_export_job_returns_signed_url_with_download_filename(self):
        service = ReportService()
        job_id = uuid4()
        storage_ref = f"supabase://finance-private/exports/{job_id}.xlsx"
        job = SimpleNamespace(
            id=job_id,
            report_type=ReportType.REVENUE,
            status=ExportJobStatus.COMPLETED,
            filters={},
            file_url=storage_ref,
            error_message=None,
            created_by=uuid4(),
            completed_at=datetime.now(timezone.utc),
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        db = MagicMock()
        db.query.return_value.filter.return_value.first.return_value = job
        expires_at = datetime.now(timezone.utc)
        signed_url = "https://demo.supabase.co/storage/v1/object/sign/finance-private/exports/job.xlsx?token=t&download=file.xlsx"

        with patch(
            "app.services.finance.report_service.supabase_storage.create_signed_url",
            return_value=(signed_url, expires_at),
        ) as mock_sign:
            resp = service.get_export_job(db, job_id)

        assert resp.file_url == signed_url
        assert resp.expires_at == expires_at
        assert mock_sign.call_args.kwargs["download_filename"] == f"bao_cao_revenue_{job_id}.xlsx"


class TestMainStaticMountsRemoved:
    def test_no_local_media_or_receipts_mount(self):
        from app.main import app

        paths = {getattr(route, "path", None) for route in app.routes}
        assert "/media" not in paths
        assert "/receipts" not in paths
