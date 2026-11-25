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
        db.execute(
            text(
                "DELETE FROM recommendation_logs WHERE student_id = '7c51f4a2-cfd4-4329-acd9-c0b4f9df6301'"
            )
        )
        db.commit()
        print("Cleared recommendation logs for student.minh@gmail.com successfully.")
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


if __name__ == "__main__":
    main()
