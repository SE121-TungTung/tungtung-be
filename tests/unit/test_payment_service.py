"""Comprehensive unit tests for PaymentService (finance core)."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.models.academic import PaymentStatus as AcademicPaymentStatus
from app.models.finance import (
    InvoiceStatus,
    PaymentGateway,
    PaymentStatus,
    TransactionType,
)
from app.models.user import UserRole
from app.schemas.finance.payment import PaymentCreate
from app.services.finance.payment_service import PaymentService
from app.services.infra.supabase_storage import SupabaseObjectNotFoundError


def _make_query(first_val=None, all_val=None, count_val=0):
    q = MagicMock()
    q.filter.return_value = q
    q.with_for_update.return_value = q
    q.order_by.return_value = q
    q.offset.return_value = q
    q.limit.return_value = q
    q.first.return_value = first_val
    q.all.return_value = all_val if all_val is not None else []
    q.count.return_value = count_val
    return q


def _make_payment_obj(**overrides):
    now = datetime.now(timezone.utc)
    defaults = dict(
        id=uuid4(),
        invoice_id=uuid4(),
        student_id=uuid4(),
        amount=Decimal("5000000.00"),
        gateway=PaymentGateway.VNPAY,
        status=PaymentStatus.PENDING,
        idempotency_key="idem-key-1",
        gateway_transaction_id="tx-123",
        gateway_webhook_payload=None,
        receipt_url=None,
        paid_at=None,
        created_at=now,
        updated_at=now,
    )
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


class TestProcessPayment:
    def setup_method(self):
        self.svc = PaymentService()

    def test_idempotency_returns_existing_payment(self):
        existing = _make_payment_obj(status=PaymentStatus.SUCCESS)
        db = MagicMock()
        db.query.return_value = _make_query(first_val=existing)

        payload = PaymentCreate(
            invoice_id=existing.invoice_id,
            amount=existing.amount,
            gateway=PaymentGateway.VNPAY,
        )
        res = self.svc.process_payment(db, payload, "idem-key-1", existing.student_id)
        assert res.id == existing.id
        assert res.status == PaymentStatus.SUCCESS
        db.add.assert_not_called()

    def test_invoice_validation_errors(self):
        sid, inv_id = uuid4(), uuid4()
        payload = PaymentCreate(invoice_id=inv_id, amount=Decimal("1000"), gateway=PaymentGateway.CASH)

        # 404: invoice missing
        db = MagicMock()
        db.query.side_effect = [_make_query(first_val=None), _make_query(first_val=None)]
        with pytest.raises(HTTPException) as exc:
            self.svc.process_payment(db, payload, "k1", sid)
        assert exc.value.status_code == 404

        # 400: invoice not PENDING
        paid_inv = SimpleNamespace(id=inv_id, status=InvoiceStatus.PAID, student_id=sid, final_amount=Decimal("1000"))
        db.query.side_effect = [_make_query(first_val=None), _make_query(first_val=paid_inv)]
        with pytest.raises(HTTPException) as exc:
            self.svc.process_payment(db, payload, "k2", sid)
        assert exc.value.status_code == 400

        # 403: wrong student
        other_inv = SimpleNamespace(id=inv_id, status=InvoiceStatus.PENDING, student_id=uuid4(), final_amount=Decimal("1000"))
        db.query.side_effect = [_make_query(first_val=None), _make_query(first_val=other_inv)]
        with pytest.raises(HTTPException) as exc:
            self.svc.process_payment(db, payload, "k3", sid)
        assert exc.value.status_code == 403

        # 400: amount mismatch
        wrong_amt_inv = SimpleNamespace(id=inv_id, status=InvoiceStatus.PENDING, student_id=sid, final_amount=Decimal("2000"))
        db.query.side_effect = [_make_query(first_val=None), _make_query(first_val=wrong_amt_inv)]
        with pytest.raises(HTTPException) as exc:
            self.svc.process_payment(db, payload, "k4", sid)
        assert exc.value.status_code == 400

    def test_internal_wallet_errors_and_success(self):
        sid, inv_id, enr_id = uuid4(), uuid4(), uuid4()
        invoice = SimpleNamespace(
            id=inv_id, enrollment_id=enr_id, status=InvoiceStatus.PENDING,
            student_id=sid, final_amount=Decimal("3000000.00"),
        )
        payload = PaymentCreate(
            invoice_id=inv_id,
            amount=Decimal("3000000.00"),
            gateway=PaymentGateway.INTERNAL_WALLET,
        )

        # 404: student missing
        db = MagicMock()
        db.query.side_effect = [_make_query(None), _make_query(invoice), _make_query(None)]
        with pytest.raises(HTTPException) as exc:
            self.svc.process_payment(db, payload, "wk1", sid)
        assert exc.value.status_code == 404

        # 400: insufficient balance
        poor_student = SimpleNamespace(id=sid, wallet_balance=Decimal("1000000.00"))
        db.query.side_effect = [_make_query(None), _make_query(invoice), _make_query(poor_student)]
        with pytest.raises(HTTPException) as exc:
            self.svc.process_payment(db, payload, "wk2", sid)
        assert exc.value.status_code == 400

        # Success path
        rich_student = SimpleNamespace(id=sid, wallet_balance=Decimal("5000000.00"))
        enrollment = SimpleNamespace(id=enr_id, payment_status=AcademicPaymentStatus.PENDING, fee_paid=Decimal("0"))
        db_ok = MagicMock()
        db_ok.query.side_effect = [
            _make_query(None),
            _make_query(invoice),
            _make_query(rich_student),
            _make_query(enrollment),
        ]

        def _refresh(obj):
            if getattr(obj, "id", None) is None:
                obj.id = uuid4()
            if getattr(obj, "created_at", None) is None:
                obj.created_at = datetime.now(timezone.utc)
            if getattr(obj, "updated_at", None) is None:
                obj.updated_at = datetime.now(timezone.utc)

        db_ok.refresh.side_effect = _refresh
        res = self.svc.process_payment(db_ok, payload, "wk3", sid)

        assert res.status == PaymentStatus.SUCCESS
        assert res.payment_url == ""
        assert rich_student.wallet_balance == Decimal("2000000.00")
        assert invoice.status == InvoiceStatus.PAID
        assert enrollment.payment_status == AcademicPaymentStatus.PAID
        assert enrollment.fee_paid == Decimal("3000000.00")
        assert db_ok.commit.called
        tx_added = db_ok.add.call_args_list[0][0][0]
        assert tx_added.type == TransactionType.DEBIT

    def test_external_gateway_and_cash_payment(self):
        sid, inv_id = uuid4(), uuid4()
        invoice = SimpleNamespace(
            id=inv_id, enrollment_id=uuid4(), status=InvoiceStatus.PENDING,
            student_id=sid, final_amount=Decimal("1500000.00"),
        )

        def _refresh(obj):
            obj.id = uuid4()
            obj.created_at = datetime.now(timezone.utc)
            obj.updated_at = datetime.now(timezone.utc)

        # VNPAY
        db_vnp = MagicMock()
        db_vnp.query.side_effect = [_make_query(None), _make_query(invoice)]
        db_vnp.refresh.side_effect = _refresh
        res_vnp = self.svc.process_payment(
            db_vnp,
            PaymentCreate(invoice_id=inv_id, amount=Decimal("1500000.00"), gateway=PaymentGateway.VNPAY),
            "ek1",
            sid,
        )
        assert res_vnp.status == PaymentStatus.PENDING
        assert res_vnp.payment_url.startswith("https://pay.example.com/checkout/")

        # CASH
        db_cash = MagicMock()
        db_cash.query.side_effect = [_make_query(None), _make_query(invoice)]
        db_cash.refresh.side_effect = _refresh
        res_cash = self.svc.process_payment(
            db_cash,
            PaymentCreate(invoice_id=inv_id, amount=Decimal("1500000.00"), gateway=PaymentGateway.CASH),
            "ek2",
            sid,
        )
        assert res_cash.payment_url == ""


class TestWebhookReceiptAndList:
    def setup_method(self):
        self.svc = PaymentService()

    def test_handle_webhook_not_found_success_failed_and_bad_json(self):
        # Not found
        db_nf = MagicMock()
        db_nf.query.return_value = _make_query(first_val=None)
        out = self.svc.handle_webhook(db_nf, PaymentGateway.VNPAY, b"not-json", {})
        assert out["RspCode"] == "01"

        # Success updates payment, invoice, enrollment
        payment = _make_payment_obj(status=PaymentStatus.PENDING)
        invoice = SimpleNamespace(
            id=payment.invoice_id,
            enrollment_id=uuid4(),
            student_id=payment.student_id,
            status=InvoiceStatus.PENDING,
            final_amount=payment.amount,
        )
        enrollment = SimpleNamespace(id=invoice.enrollment_id, payment_status=AcademicPaymentStatus.PENDING, fee_paid=Decimal("0"))
        db_ok = MagicMock()
        db_ok.query.side_effect = [
            _make_query(payment),
            _make_query(invoice),
            _make_query(enrollment),
            _make_query(None),
        ]
        body = json.dumps({"transaction_id": payment.gateway_transaction_id, "status": "success"}).encode("utf-8")
        res_ok = self.svc.handle_webhook(db_ok, PaymentGateway.VNPAY, body, {})
        assert res_ok["RspCode"] == "00"
        assert payment.status == PaymentStatus.SUCCESS
        assert invoice.status == InvoiceStatus.PAID
        assert enrollment.payment_status == AcademicPaymentStatus.PAID
        assert enrollment.fee_paid == payment.amount

        # Failed webhook
        payment_fail = _make_payment_obj(status=PaymentStatus.PENDING)
        db_fail = MagicMock()
        db_fail.query.return_value = _make_query(payment_fail)
        body_fail = json.dumps({"transaction_id": payment_fail.gateway_transaction_id, "status": "failed"}).encode("utf-8")
        res_fail = self.svc.handle_webhook(db_fail, PaymentGateway.MOMO, body_fail, {})
        assert res_fail["RspCode"] == "00"
        assert payment_fail.status == PaymentStatus.FAILED

    def test_internal_wallet_promotes_guest_student_and_converts_leads(self):
        from app.models.lead import LeadStatus

        sid, inv_id, enr_id = uuid4(), uuid4(), uuid4()
        invoice = SimpleNamespace(
            id=inv_id,
            enrollment_id=enr_id,
            status=InvoiceStatus.PENDING,
            student_id=sid,
            final_amount=Decimal("2000000.00"),
        )
        guest_student = SimpleNamespace(
            id=sid,
            email="learner@example.com",
            role=UserRole.GUEST_STUDENT,
            wallet_balance=Decimal("3000000.00"),
        )
        enrollment = SimpleNamespace(
            id=enr_id,
            payment_status=AcademicPaymentStatus.PENDING,
            fee_paid=Decimal("0"),
        )
        open_lead = SimpleNamespace(id=uuid4(), status=LeadStatus.NEW, user_id=None)

        db = MagicMock()
        db.query.side_effect = [
            _make_query(None),          # idempotency payment
            _make_query(invoice),       # invoice
            _make_query(guest_student), # locked user
            _make_query(enrollment),    # enrollment
            _make_query(all_val=[open_lead]),  # open leads
        ]

        def _refresh(obj):
            if getattr(obj, "id", None) is None:
                obj.id = uuid4()
            if getattr(obj, "created_at", None) is None:
                obj.created_at = datetime.now(timezone.utc)
            if getattr(obj, "updated_at", None) is None:
                obj.updated_at = datetime.now(timezone.utc)

        db.refresh.side_effect = _refresh
        with patch.object(self.svc, "_notify_student_upgraded") as notify_mock:
            res = self.svc.process_payment(
                db,
                PaymentCreate(
                    invoice_id=inv_id,
                    amount=Decimal("2000000.00"),
                    gateway=PaymentGateway.INTERNAL_WALLET,
                ),
                "promote-wallet-1",
                sid,
            )

        assert res.status == PaymentStatus.SUCCESS
        assert guest_student.role == UserRole.STUDENT
        assert open_lead.status == LeadStatus.CONVERTED
        assert open_lead.user_id == sid
        notify_mock.assert_called_once_with(db, sid)

    def test_handle_webhook_promotes_guest_student(self):
        from app.models.lead import LeadStatus

        payment = _make_payment_obj(status=PaymentStatus.PENDING)
        invoice = SimpleNamespace(
            id=payment.invoice_id,
            enrollment_id=uuid4(),
            student_id=payment.student_id,
            status=InvoiceStatus.PENDING,
            final_amount=payment.amount,
        )
        enrollment = SimpleNamespace(
            id=invoice.enrollment_id,
            payment_status=AcademicPaymentStatus.PENDING,
            fee_paid=Decimal("0"),
        )
        payer = SimpleNamespace(
            id=payment.student_id,
            email="hook@example.com",
            role=UserRole.GUEST_STUDENT,
        )
        open_lead = SimpleNamespace(id=uuid4(), status=LeadStatus.CONTACTED, user_id=payer.id)

        db = MagicMock()
        db.query.side_effect = [
            _make_query(payment),
            _make_query(invoice),
            _make_query(enrollment),
            _make_query(payer),
            _make_query(all_val=[open_lead]),
        ]
        body = json.dumps(
            {"transaction_id": payment.gateway_transaction_id, "status": "success"}
        ).encode("utf-8")

        with patch.object(self.svc, "_notify_student_upgraded") as notify_mock:
            res = self.svc.handle_webhook(db, PaymentGateway.VNPAY, body, {})

        assert res["RspCode"] == "00"
        assert payer.role == UserRole.STUDENT
        assert open_lead.status == LeadStatus.CONVERTED
        notify_mock.assert_called_once_with(db, payer.id)

    def test_guest_student_rbac_scoping_for_receipt_and_payments(self):
        other_user_id = uuid4()
        guest_user = SimpleNamespace(id=uuid4(), role=UserRole.GUEST_STUDENT)
        payment = _make_payment_obj(
            student_id=other_user_id,
            status=PaymentStatus.SUCCESS,
        )
        db = MagicMock()
        db.query.return_value = _make_query(first_val=payment)

        with pytest.raises(HTTPException) as exc:
            self.svc.get_receipt(db, payment.id, guest_user)
        assert exc.value.status_code == 403

        list_q = _make_query(all_val=[], count_val=0)
        db_list = MagicMock()
        db_list.query.return_value = list_q
        self.svc.list_payments(db_list, other_user_id, None, 1, 20, guest_user)
        assert list_q.filter.called

    def test_build_receipt_pdf_bytes_valid_structure(self):
        p = _make_payment_obj(paid_at=datetime(2026, 9, 25, 14, 30, 0), amount=Decimal("2500000"))
        pdf = self.svc._build_receipt_pdf_bytes(p)
        assert pdf.startswith(b"%PDF-1.4")
        assert b"2,500,000 VND" in pdf
        assert str(p.id).encode("utf-8") in pdf
        assert pdf.strip().endswith(b"%%EOF")

        # paid_at=None still builds valid PDF
        p2 = _make_payment_obj(paid_at=None)
        pdf2 = self.svc._build_receipt_pdf_bytes(p2)
        assert pdf2.startswith(b"%PDF-1.4")

    def test_get_receipt_errors_upload_and_recovery(self):
        sid = uuid4()
        student_user = SimpleNamespace(id=sid, role=UserRole.STUDENT)
        other_student = SimpleNamespace(id=uuid4(), role=UserRole.STUDENT)
        admin_user = SimpleNamespace(id=uuid4(), role=UserRole.CENTER_ADMIN)

        # 404
        db = MagicMock()
        db.query.return_value = _make_query(first_val=None)
        with pytest.raises(HTTPException) as exc:
            self.svc.get_receipt(db, uuid4(), student_user)
        assert exc.value.status_code == 404

        # 400: not SUCCESS
        pending_p = _make_payment_obj(student_id=sid, status=PaymentStatus.PENDING)
        db.query.return_value = _make_query(first_val=pending_p)
        with pytest.raises(HTTPException) as exc:
            self.svc.get_receipt(db, pending_p.id, student_user)
        assert exc.value.status_code == 400

        # 403: another student
        ok_p = _make_payment_obj(student_id=sid, status=PaymentStatus.SUCCESS, paid_at=datetime.now(timezone.utc))
        db.query.return_value = _make_query(first_val=ok_p)
        with pytest.raises(HTTPException) as exc:
            self.svc.get_receipt(db, ok_p.id, other_student)
        assert exc.value.status_code == 403

        # Upload new PDF & create signed URL
        expires = datetime.now(timezone.utc) + timedelta(minutes=15)
        with (
            patch("app.services.finance.payment_service.supabase_storage.is_supabase_ref", return_value=False),
            patch("app.services.finance.payment_service.supabase_storage.upload_bytes", return_value="supabase://bucket/receipt.pdf") as m_up,
            patch("app.services.finance.payment_service.supabase_storage.create_signed_url", return_value=("https://signed.url/r.pdf", expires)),
        ):
            r = self.svc.get_receipt(db, ok_p.id, admin_user)
        assert r.receipt_url == "https://signed.url/r.pdf"
        assert m_up.called

        # Existing ref raises SupabaseObjectNotFoundError -> re-upload recovery
        ok_p2 = _make_payment_obj(student_id=sid, status=PaymentStatus.SUCCESS, receipt_url="supabase://bucket/old.pdf")
        db.query.return_value = _make_query(first_val=ok_p2)
        with (
            patch("app.services.finance.payment_service.supabase_storage.is_supabase_ref", return_value=True),
            patch("app.services.finance.payment_service.supabase_storage.create_signed_url", side_effect=[SupabaseObjectNotFoundError("gone"), ("https://signed.url/new.pdf", expires)]),
            patch("app.services.finance.payment_service.supabase_storage.upload_bytes", return_value="supabase://bucket/new.pdf") as m_reup,
        ):
            r2 = self.svc.get_receipt(db, ok_p2.id, student_user)
        assert r2.receipt_url == "https://signed.url/new.pdf"
        assert m_reup.called

    def test_list_payments_and_to_response_hides_internal_ref(self):
        sid = uuid4()
        student_user = SimpleNamespace(id=sid, role=UserRole.STUDENT)
        admin_user = SimpleNamespace(id=uuid4(), role=UserRole.CENTER_ADMIN)
        p = _make_payment_obj(student_id=sid, status=PaymentStatus.SUCCESS, receipt_url="supabase://private/r.pdf")

        db_s = MagicMock()
        db_s.query.return_value = _make_query(all_val=[p], count_val=1)
        with patch("app.services.finance.payment_service.supabase_storage.is_supabase_ref", return_value=True):
            items, total = self.svc.list_payments(db_s, student_id=None, status=PaymentStatus.SUCCESS, page=1, limit=10, current_user=student_user)
        assert total == 1
        assert items[0].receipt_url is None  # internal ref stripped

        db_a = MagicMock()
        db_a.query.return_value = _make_query(all_val=[p], count_val=1)
        with patch("app.services.finance.payment_service.supabase_storage.is_supabase_ref", return_value=False):
            items_a, total_a = self.svc.list_payments(db_a, student_id=sid, status=None, page=1, limit=10, current_user=admin_user)
        assert total_a == 1
        assert items_a[0].receipt_url == "supabase://private/r.pdf"
