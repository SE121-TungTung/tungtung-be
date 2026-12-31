"""Unit tests for learner self-enrollment (pending_approval), placement gate, and admin approve/reject."""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

from fastapi.testclient import TestClient

from app.core.database import get_db
from app.dependencies import get_current_active_user
from app.main import app
from app.models.academic import ClassStatus, EnrollmentStatus, PaymentStatus
from app.models.user import UserRole, UserStatus

client = TestClient(app, base_url="http://testserver/api/v1")


def _make_query(first_val=None, all_val=None):
    q = MagicMock()
    q.filter.return_value = q
    q.with_for_update.return_value = q
    q.order_by.return_value = q
    q.first.return_value = first_val
    q.all.return_value = all_val if all_val is not None else []
    return q


def _make_user(role: UserRole):
    return SimpleNamespace(
        id=uuid4(),
        first_name="An",
        last_name="Nguyen",
        email="an@example.com",
        role=role,
        status=UserStatus.ACTIVE,
    )


def _make_class(status=ClassStatus.OPEN, current=5, max_students=20):
    return SimpleNamespace(
        id=uuid4(),
        name="IELTS 6.5 Evening",
        status=status,
        current_students=current,
        max_students=max_students,
        fee_amount=Decimal("4500000.00"),
        start_date=date(2027, 2, 1),
    )


def _setup_flush_refresh(db):
    def _flush():
        for call in db.add.call_args_list:
            obj = call[0][0]
            if getattr(obj, "id", None) is None:
                obj.id = uuid4()

    def _refresh(obj):
        now = datetime.now(timezone.utc)
        if getattr(obj, "id", None) is None:
            obj.id = uuid4()
        if getattr(obj, "created_at", None) is None:
            obj.created_at = now
        if getattr(obj, "updated_at", None) is None:
            obj.updated_at = now

    db.flush.side_effect = _flush
    db.refresh.side_effect = _refresh


def test_guest_student_without_placement_rejected():
    guest = _make_user(UserRole.GUEST_STUDENT)
    db = MagicMock()
    db.query.return_value = _make_query(first_val=None)

    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_active_user] = lambda: guest
    try:
        res = client.post(
            "/classenrollments/self-enroll",
            json={"class_id": str(uuid4())},
        )
    finally:
        app.dependency_overrides.clear()

    assert res.status_code == 400
    body = res.json()
    assert body["success"] is False
    assert body["error"]["code"] == "PLACEMENT_REQUIRED"


def test_guest_student_with_placement_creates_pending_approval_without_invoice():
    guest = _make_user(UserRole.GUEST_STUDENT)
    cls = _make_class()
    db = MagicMock()
    db.query.side_effect = [
        _make_query(first_val=(uuid4(),)),  # completed placement exists
        _make_query(first_val=cls),         # class exists & open
        _make_query(first_val=None),        # not already enrolled
        _make_query(first_val=SimpleNamespace(first_name="An", last_name="Nguyen", email="an@example.com")),
        _make_query(first_val=SimpleNamespace(name=cls.name)),
    ]
    _setup_flush_refresh(db)

    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_active_user] = lambda: guest
    try:
        with patch("app.routers.enrollment._notify_admins_self_enrollment") as notify_mock:
            res = client.post(
                "/classenrollments/self-enroll",
                json={"class_id": str(cls.id), "notes": "Chọn ca tối"},
            )
    finally:
        app.dependency_overrides.clear()

    assert res.status_code == 201
    data = res.json()["data"]
    assert data["enrollment"]["class_id"] == str(cls.id)
    assert data["enrollment"]["student_id"] == str(guest.id)
    assert data["enrollment"]["student_email"] == "an@example.com"
    assert data["enrollment"]["status"] == EnrollmentStatus.PENDING_APPROVAL.value
    assert data["enrollment"]["payment_status"] == PaymentStatus.PENDING.value
    assert data["invoice_id"] is None
    assert data["status"] == EnrollmentStatus.PENDING_APPROVAL.value
    # Seat count must NOT increase until Admin approves
    assert cls.current_students == 5
    notify_mock.assert_called_once()


def test_admin_approves_pending_enrollment_generates_invoice_and_increments_seats():
    admin = _make_user(UserRole.OFFICE_ADMIN)
    student_id = uuid4()
    cls = _make_class(current=5, max_students=20)
    enrollment = SimpleNamespace(
        id=uuid4(),
        class_id=cls.id,
        student_id=student_id,
        enrollment_date=datetime.now(timezone.utc),
        fee_paid=Decimal("0"),
        payment_status=PaymentStatus.PENDING,
        status=EnrollmentStatus.PENDING_APPROVAL,
        completion_date=None,
        final_grade=None,
        attendance_rate=Decimal("0"),
        notes="Đăng ký qua Dashboard",
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        updated_by=None,
    )
    db = MagicMock()
    db.query.side_effect = [
        _make_query(first_val=enrollment),
        _make_query(first_val=cls),
        _make_query(first_val=SimpleNamespace(first_name="Lan", last_name="Nguyen", email="lan@example.com")),
        _make_query(first_val=SimpleNamespace(name=cls.name)),
    ]
    _setup_flush_refresh(db)

    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_active_user] = lambda: admin
    try:
        with patch("app.routers.enrollment.cache_delete") as cache_del, patch(
            "app.routers.enrollment._notify_learner_enrollment_decision"
        ) as notify_mock:
            res = client.post(
                f"/classenrollments/{enrollment.id}/approve",
                json={"discount_amount": 500000, "notes": "Ưu đãi sớm"},
            )
    finally:
        app.dependency_overrides.clear()

    assert res.status_code == 200
    data = res.json()["data"]
    assert enrollment.status == EnrollmentStatus.ACTIVE
    assert data["invoice_id"] is not None
    assert Decimal(str(data["final_amount"])) == Decimal("4000000.00")
    assert cls.current_students == 6
    cache_del.assert_called_once_with("cache:public:open_classes")
    notify_mock.assert_called_once()


def test_admin_rejects_pending_enrollment_without_changing_seats():
    admin = _make_user(UserRole.OFFICE_ADMIN)
    enrollment = SimpleNamespace(
        id=uuid4(),
        class_id=uuid4(),
        student_id=uuid4(),
        enrollment_date=datetime.now(timezone.utc),
        fee_paid=Decimal("0"),
        payment_status=PaymentStatus.PENDING,
        status=EnrollmentStatus.PENDING_APPROVAL,
        completion_date=None,
        final_grade=None,
        attendance_rate=Decimal("0"),
        notes="Đăng ký qua Dashboard",
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        updated_by=None,
    )
    db = MagicMock()
    db.query.side_effect = [
        _make_query(first_val=enrollment),
        _make_query(first_val=SimpleNamespace(name="IELTS 6.5 Evening")),
        _make_query(first_val=SimpleNamespace(first_name="Lan", last_name="Nguyen", email="lan@example.com")),
        _make_query(first_val=SimpleNamespace(name="IELTS 6.5 Evening")),
    ]
    _setup_flush_refresh(db)

    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_active_user] = lambda: admin
    try:
        with patch("app.routers.enrollment._notify_learner_enrollment_decision") as notify_mock:
            res = client.post(
                f"/classenrollments/{enrollment.id}/reject",
                json={"reason": "Trình độ chưa phù hợp lớp nâng cao"},
            )
    finally:
        app.dependency_overrides.clear()

    assert res.status_code == 200
    assert enrollment.status == EnrollmentStatus.REJECTED
    assert "Trình độ chưa phù hợp lớp nâng cao" in enrollment.notes
    notify_mock.assert_called_once()


def test_self_enroll_rejects_full_closed_and_duplicate():
    student = _make_user(UserRole.STUDENT)
    app.dependency_overrides[get_current_active_user] = lambda: student
    try:
        # Full class
        full_cls = _make_class(current=20, max_students=20)
        db_full = MagicMock()
        db_full.query.return_value = _make_query(first_val=full_cls)
        app.dependency_overrides[get_db] = lambda: db_full
        res_full = client.post(
            "/classenrollments/self-enroll", json={"class_id": str(full_cls.id)}
        )
        assert res_full.status_code == 400

        # Non-OPEN class
        draft_cls = _make_class(status=ClassStatus.DRAFT)
        db_draft = MagicMock()
        db_draft.query.return_value = _make_query(first_val=draft_cls)
        app.dependency_overrides[get_db] = lambda: db_draft
        res_draft = client.post(
            "/classenrollments/self-enroll", json={"class_id": str(draft_cls.id)}
        )
        assert res_draft.status_code == 400

        # Duplicate pending_approval
        open_cls = _make_class()
        db_dup = MagicMock()
        db_dup.query.side_effect = [
            _make_query(first_val=open_cls),
            _make_query(first_val=SimpleNamespace(id=uuid4(), status=EnrollmentStatus.PENDING_APPROVAL)),
        ]
        app.dependency_overrides[get_db] = lambda: db_dup
        res_dup = client.post(
            "/classenrollments/self-enroll", json={"class_id": str(open_cls.id)}
        )
        assert res_dup.status_code == 400
    finally:
        app.dependency_overrides.clear()
