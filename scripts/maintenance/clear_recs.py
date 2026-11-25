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
                "DELETE FROM recommendation_logs WHERE student_id = (SELECT id FROM users WHERE email = 'usr@example.com')"
            )
        )
        db.commit()
        print("Cleared recommendation logs for usr@example.com successfully.")
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


if __name__ == "__main__":
    main()
