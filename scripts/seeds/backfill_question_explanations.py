"""
Idempotent backfill script to pre-generate & store `extra_metadata["structured_explanation"]`
for all existing Reading & Listening objective questions across all active tests in PostgreSQL.

Safe to run repeatedly: skips questions that already have `structured_explanation.why_correct`
unless `--force` is passed. Preserves all existing `extra_metadata` keys such as `group_template`.
"""

import asyncio
import logging
import sys
from pathlib import Path

BE_ROOT = Path(__file__).resolve().parents[2]
if str(BE_ROOT) not in sys.path:
    sys.path.insert(0, str(BE_ROOT))

for logger_name in ("sqlalchemy", "sqlalchemy.engine", "sqlalchemy.engine.Engine"):
    logging.getLogger(logger_name).setLevel(logging.CRITICAL)

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

from app.core.database import SessionLocal, engine
from app.models.test import Test
from app.services.test.test import test_service

engine.echo = False


async def main() -> None:
    force = "--force" in sys.argv
    db = SessionLocal()
    try:
        tests = db.query(Test).filter(Test.deleted_at.is_(None)).order_by(Test.title).all()
        test_infos = [(t.id, t.title) for t in tests]
    finally:
        db.close()

    total_updated = 0
    for tid, title in test_infos:
        updated = await test_service.pregenerate_missing_explanations_for_test(tid, force=force)
        total_updated += updated
        print(f"[{'OK' if updated >= 0 else 'ERR'}] {title}: saved explanations for {updated} questions")

    print(f"\nDone. Total questions updated in this run: {total_updated}")


if __name__ == "__main__":
    asyncio.run(main())
