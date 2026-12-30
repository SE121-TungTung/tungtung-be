import threading
import time
from celery import Celery
from celery.schedules import crontab
from celery.signals import task_postrun, task_prerun
from app.core.config import settings
from app.core.metrics import record_celery_task

celery_app = Celery(
    "tungtung_tasks",
    broker=settings.REDIS_URL,
    backend=settings.REDIS_URL,
    include=[
        "app.tasks.ga_tasks",
        "app.tasks.cleanup_guest",  # Guest cleanup cron
        "app.tasks.class_status_tasks",  # Daily class status sync
    ]
)

celery_app.conf.update(
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    timezone="UTC",
    enable_utc=True,
    beat_schedule={
        # Chạy mỗi ngày lúc 3:00 AM UTC
        "cleanup-expired-guests-daily": {
            "task": "app.tasks.cleanup_guest.cleanup_expired_guests",
            "schedule": crontab(hour=3, minute=0),
        },
        "cleanup-guest-test-attempts-daily": {
            "task": "app.tasks.cleanup_guest.cleanup_guest_test_attempts",
            "schedule": crontab(hour=3, minute=10),
        },
        "sync-class-statuses-daily": {
            "task": "app.tasks.class_status_tasks.sync_class_statuses_daily",
            "schedule": crontab(hour=0, minute=5),
        },
    },
)

_TASK_START_LOCK = threading.Lock()
_TASK_START_TIMES: dict[str, float] = {}
_MAX_TRACKED_TASKS = 1000


@task_prerun.connect
def _on_task_prerun(task_id=None, **_kwargs) -> None:
    if not task_id:
        return
    with _TASK_START_LOCK:
        if len(_TASK_START_TIMES) >= _MAX_TRACKED_TASKS:
            oldest_key = next(iter(_TASK_START_TIMES))
            _TASK_START_TIMES.pop(oldest_key, None)
        _TASK_START_TIMES[str(task_id)] = time.perf_counter()


@task_postrun.connect
def _on_task_postrun(task_id=None, task=None, state=None, **_kwargs) -> None:
    duration_ms = None
    if task_id:
        with _TASK_START_LOCK:
            started = _TASK_START_TIMES.pop(str(task_id), None)
        if started is not None:
            duration_ms = (time.perf_counter() - started) * 1000.0
    task_name = getattr(task, "name", None) or "unknown"
    status = str(state or "unknown").lower()
    record_celery_task(task_name=task_name, status=status, duration_ms=duration_ms)
