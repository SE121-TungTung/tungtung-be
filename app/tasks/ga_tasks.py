import logging
from uuid import UUID
from app.core.celery_app import celery_app
from app.schemas.schedule.ga_schedule import GAScheduleRequest
from app.services.schedule.ga_service import ga_schedule_service

logger = logging.getLogger(__name__)


@celery_app.task(name="execute_ga_task")
def execute_ga_task(run_id_str: str, request_dict: dict) -> None:
    """
    Celery task to run the schedule optimizer in the background.
    """
    logger.info(f"Starting Celery GA task for run_id: {run_id_str}")
    try:
        run_id = UUID(run_id_str)
        request = GAScheduleRequest(**request_dict)
        ga_schedule_service.execute_ga_background(run_id, request)
        logger.info(f"Celery GA task completed for run_id: {run_id_str}")
    except Exception as e:
        logger.exception(f"Error in Celery GA task for run_id {run_id_str}: {e}")
        raise


def dispatch_ga_task_standalone(run_id: UUID, request: GAScheduleRequest) -> str:
    """
    Dispatch scheduling job to Celery if at least one worker is online;
    otherwise submit to a tracked local worker thread managed by
    `ga_schedule_service` (supports graceful shutdown & startup recovery).
    """
    try:
        workers = celery_app.control.inspect(timeout=0.5).ping()
        if workers:
            execute_ga_task.delay(str(run_id), request.model_dump(mode="json"))
            return "celery"
        logger.info(
            f"No Celery workers online; running run_id {run_id} via tracked local thread"
        )
    except Exception as exc:
        logger.warning(
            f"Celery inspect/dispatch failed ({exc}); falling back to tracked local thread for run_id {run_id}"
        )

    ga_schedule_service.submit_local_run(run_id, request)
    return "local_thread"


def dispatch_ga_task(background_tasks, run_id: UUID, request: GAScheduleRequest) -> None:
    """Backward-compatible wrapper delegating to `dispatch_ga_task_standalone`."""
    _ = background_tasks
    dispatch_ga_task_standalone(run_id, request)
