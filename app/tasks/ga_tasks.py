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


def dispatch_ga_task(background_tasks, run_id: UUID, request: GAScheduleRequest) -> None:
    """
    Dispatch scheduling job to Celery only if at least one Celery worker is online;
    otherwise fall back to FastAPI BackgroundTasks so local/single-process servers
    never leave runs stuck in `pending`.
    """
    try:
        workers = celery_app.control.inspect(timeout=0.5).ping()
        if workers:
            execute_ga_task.delay(str(run_id), request.model_dump(mode="json"))
            return
        logger.info(f"No Celery workers online; running run_id {run_id} via FastAPI BackgroundTasks")
    except Exception as exc:
        logger.warning(f"Celery inspect/dispatch failed ({exc}); falling back to BackgroundTasks for run_id {run_id}")

    background_tasks.add_task(
        ga_schedule_service.execute_ga_background, run_id, request
    )
