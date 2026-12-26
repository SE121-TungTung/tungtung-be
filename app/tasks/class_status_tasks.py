"""Periodic Celery task syncing class statuses against start/end dates."""

from __future__ import annotations

import logging
from datetime import date

from app.core.celery_app import celery_app
from app.core.database import SessionLocal
from app.services.academic.class_status import sync_class_statuses

logger = logging.getLogger(__name__)


@celery_app.task(name="app.tasks.class_status_tasks.sync_class_statuses_daily")
def sync_class_statuses_daily() -> dict[str, int]:
    db = SessionLocal()
    try:
        result = sync_class_statuses(db, today=date.today())
        db.commit()
        logger.info("Synced class statuses: %s", result)
        return result
    except Exception:
        db.rollback()
        logger.exception("Failed to sync class statuses")
        raise
    finally:
        db.close()
