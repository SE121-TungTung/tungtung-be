import sys
import os
import uuid
from datetime import datetime, timezone, timedelta, date
from decimal import Decimal
from pathlib import Path
from sqlalchemy import text

# Add backend root to Python path
BE_ROOT = Path(__file__).resolve().parents[2]
if str(BE_ROOT) not in sys.path:
    sys.path.insert(0, str(BE_ROOT))

from app.core.database import SessionLocal
from app.models.academic import ClassEnrollment, Class, Course, PaymentStatus as AcademicPaymentStatus
from app.models.finance import Invoice, InvoiceStatus, Payment, PaymentStatus as FinancePaymentStatus, PaymentGateway, Refund, RefundStatus
from app.models.kpi import Salary, SalaryStatus, ContractType
from app.models.user import User, UserRole


def seed_finance_data():
    db = SessionLocal()
    try:
        print("Clearing old finance data...")
        db.execute(text("DELETE FROM refunds;"))
        db.execute(text("DELETE FROM payments;"))
        db.execute(text("DELETE FROM invoices;"))
        db.execute(text("DELETE FROM salary_adjustments;"))
        db.execute(text("DELETE FROM salaries;"))
        db.commit()

        # Query admin user for approvals
        admin_user = db.query(User).filter(User.role == UserRole.CENTER_ADMIN).first()
        if not admin_user:
            admin_user = db.query(User).first()
        admin_id = admin_user.id if admin_user else None

        # 1. Seed Salary for teachers (Expenses)
        teachers = db.query(User).filter(User.role == UserRole.TEACHER).all()
        print(f"Seeding salaries for {len(teachers)} teachers...")
        months = ["2026-03", "2026-04", "2026-05"]

        # Generate structured salary expenses
        for teacher in teachers:
            for month in months:
                base = Decimal("14000000.00") if teacher.email == "teacher.an@tungtung.edu.vn" else Decimal("12500000.00")
                kpi = Decimal("3500000.00")
                allowance = Decimal("1500000.00")
                net = base + kpi + allowance

                sal = Salary(
                    id=uuid.uuid4(),
                    teacher_id=teacher.id,
                    period=month,
                    contract_type=ContractType.FULL_TIME,
                    lesson_count=20,
                    base_salary_calc=base,
                    kpi_bonus_calc=kpi,
                    fixed_allowance=allowance,
                    total_adjustments=Decimal("0.00"),
                    net_salary=net,
                    status=SalaryStatus.APPROVED,
                    approved_by=admin_id,
                    approved_at=datetime.now(timezone.utc)
                )
                db.add(sal)
        db.flush()

        # 2. Seed Invoices and Payments (Revenue)
        print("Fetching enrollments...")
        enrollments = db.query(ClassEnrollment).all()
        print(f"Found {len(enrollments)} enrollments to link to invoices/payments.")

        # Distribute dates evenly across March, April, May, June 2026
        month_dates = [
            datetime(2026, 3, 10, 9, 0, tzinfo=timezone.utc),
            datetime(2026, 4, 12, 10, 0, tzinfo=timezone.utc),
            datetime(2026, 5, 8, 14, 0, tzinfo=timezone.utc),
            datetime(2026, 6, 2, 11, 0, tzinfo=timezone.utc)
        ]

        for idx, enroll in enumerate(enrollments):
            # Fetch class to get the fee_amount
            cls = db.query(Class).filter(Class.id == enroll.class_id).first()
            if not cls:
                print(f"Warning: Class not found for enrollment {enroll.id}")
                continue

            fee = cls.fee_amount
            enroll_date = month_dates[idx % len(month_dates)] + timedelta(days=(idx % 15))

            # Update enrollment date to match the history range
            enroll.enrollment_date = enroll_date

            is_paid = (enroll.payment_status == AcademicPaymentStatus.PAID)
            invoice_status = InvoiceStatus.PAID if is_paid else InvoiceStatus.PENDING
            due_date = enroll_date + timedelta(days=7)

            invoice = Invoice(
                id=uuid.uuid4(),
                student_id=enroll.student_id,
                enrollment_id=enroll.id,
                original_amount=fee,
                discount_amount=Decimal("0.0"),
                final_amount=fee,
                status=invoice_status,
                due_date=due_date,
                notes=f"Hóa đơn đăng ký lớp {cls.name}"
            )
            db.add(invoice)
            db.flush()

            if is_paid:
                payment = Payment(
                    id=uuid.uuid4(),
                    invoice_id=invoice.id,
                    student_id=enroll.student_id,
                    amount=fee,
                    gateway=PaymentGateway.BANK_TRANSFER,
                    status=FinancePaymentStatus.SUCCESS,
                    idempotency_key=f"seed_{uuid.uuid4()}",
                    gateway_transaction_id=f"TXN_{uuid.uuid4().hex[:8].upper()}",
                    paid_at=enroll_date + timedelta(hours=2),
                    receipt_url=f"/receipts/{invoice.id}.pdf"
                )
                db.add(payment)
                enroll.fee_paid = fee
                db.flush()

                # Seed a few refunds to test net revenue reduction
                if idx in [1, 5, 12]:
                    refund_amount = fee * Decimal("0.8")
                    refund = Refund(
                        id=uuid.uuid4(),
                        enrollment_id=enroll.id,
                        payment_id=payment.id,
                        student_id=enroll.student_id,
                        sessions_total=Decimal("40"),
                        sessions_attended=Decimal("8"),
                        sessions_remaining=Decimal("32"),
                        original_fee=fee,
                        requested_amount=refund_amount,
                        approved_amount=refund_amount,
                        status=RefundStatus.PROCESSED,
                        reason="Học viên trùng lịch học trên trường học chính khóa",
                        reviewed_by=admin_id,
                        reviewed_at=enroll_date + timedelta(days=5),
                        processed_at=enroll_date + timedelta(days=6)
                    )
                    db.add(refund)

        db.commit()
        print("Invoices, payments, refunds, and salaries seeded successfully!")
    except Exception as e:
        db.rollback()
        print(f"Error seeding finance data: {e}")
    finally:
        db.close()


if __name__ == "__main__":
    seed_finance_data()
