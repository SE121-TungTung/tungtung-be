import sys
from pathlib import Path
from sqlalchemy import text

BE_ROOT = Path(__file__).resolve().parents[2]
if str(BE_ROOT) not in sys.path:
    sys.path.insert(0, str(BE_ROOT))

from app.core.database import SessionLocal


def main():
    db = SessionLocal()
    try:
        print("Deleting refunds...")
        db.execute(text("DELETE FROM refunds;"))
        print("Deleting payments...")
        db.execute(text("DELETE FROM payments;"))
        print("Deleting invoices...")
        db.execute(text("DELETE FROM invoices;"))
        print("Deleting class_enrollments...")
        db.execute(text("DELETE FROM class_enrollments;"))
        print("Resetting current_students counts on classes...")
        db.execute(text("UPDATE classes SET current_students = 0;"))
        db.commit()
        print("All enrollment and payment data has been cleared successfully!")
    except Exception as e:
        db.rollback()
        print(f"Error occurred: {e}")
    finally:
        db.close()


if __name__ == "__main__":
    main()
