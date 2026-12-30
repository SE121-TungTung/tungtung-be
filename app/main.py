from fastapi import FastAPI, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
import app.core.database as database
from app.core.config import settings
from app.core.logging_config import RequestObservabilityMiddleware, configure_logging
from app.core.metrics import setup_prometheus_endpoint
from app.core.exceptions import APIException, api_exception_handler, http_exception_handler, global_exception_handler, validation_exception_handler
from app.routers import (
    auth, users, room, course, classes, enrollment, class_session,
    attendance, schedule, ga_schedule, auto_schedule, message, test,
    notification, kpi, invoice, payment, report, refund,
    chatbot, audit_log, recommendation, substitution, certificate, vocabulary, public,
    lead, class_posts, class_post_comments, wallet, pronunciation, dictionary, schedule_runs, self_study,
    system_config,
    system_health,
    analytics,
    roadmap,
)
from app.routers import flashcard, adaptive_quiz, streak, content_bank
from fastapi.middleware.cors import CORSMiddleware
from fastapi import APIRouter
from contextlib import asynccontextmanager
import asyncio
import logging
import os
import time
import anyio
from sqlalchemy import text
from app.core.redis import redis_manager
from app.services.ai.chatbot_service import chatbot_service
from app.services.infra.websocket import manager as websocket_manager
from app.services.streak import streak_service
from app.services.academic.attendance_service import attendance_service
from app.services.flashcard.fsrs_reminder_service import send_daily_fsrs_reminders_async
from app.services.roadmap.roadmap_service import roadmap_service
from app.services.schedule.ga_service import ga_schedule_service
from app.tasks.ga_tasks import dispatch_ga_task_standalone

configure_logging()
logger = logging.getLogger("tungtung.main")
_WORKER_ID = f"pid-{os.getpid()}"


async def _acquire_bg_lock(job_name: str, ttl_seconds: int) -> bool:
    """Acquire a Redis leader lock so multi-worker deployments run periodic jobs once."""
    client = redis_manager.redis_client
    if client is None:
        return True
    try:
        acquired = await client.set(f"lock:bg:{job_name}", _WORKER_ID, nx=True, ex=ttl_seconds)
        return bool(acquired)
    except Exception as exc:
        logger.warning("Background lock error for %s: %s", job_name, exc)
        return True


def _run_sync_db_job(fn) -> None:
    db_session = database.SessionLocal()
    try:
        fn(db_session)
    finally:
        db_session.close()


async def _streak_reminder_loop():
    while True:
        try:
            if await _acquire_bg_lock("streak_reminder", 840):
                await asyncio.to_thread(
                    _run_sync_db_job,
                    lambda db_session: streak_service.send_daily_streak_reminders(db_session, force=False),
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Streak reminder loop error: %s", exc)
        await asyncio.sleep(900)


async def _fsrs_daily_reminder_loop():
    while True:
        try:
            if await _acquire_bg_lock("fsrs_daily_reminder", 840):
                db_session = database.SessionLocal()
                try:
                    await send_daily_fsrs_reminders_async(db_session, force=False)
                finally:
                    db_session.close()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("FSRS reminder loop error: %s", exc)
        await asyncio.sleep(900)


async def _roadmap_daily_session_loop():
    while True:
        try:
            if await _acquire_bg_lock("roadmap_daily_session", 840):
                await asyncio.to_thread(
                    _run_sync_db_job,
                    lambda db_session: roadmap_service.refresh_daily_sessions_for_active_roadmaps(db_session),
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Roadmap daily session loop error: %s", exc)
        await asyncio.sleep(900)


async def _session_auto_close_loop():
    while True:
        try:
            if await _acquire_bg_lock("session_auto_close", 540):
                await asyncio.to_thread(
                    _run_sync_db_job,
                    lambda db_session: attendance_service.auto_close_expired_sessions(db_session, grace_minutes=30),
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Session auto-close loop error: %s", exc)
        await asyncio.sleep(600)


async def _schedule_run_watchdog_loop():
    while True:
        try:
            if await _acquire_bg_lock("schedule_watchdog", 50):
                await asyncio.to_thread(
                    _run_sync_db_job,
                    lambda db_session: ga_schedule_service.reap_timed_out_runs(db_session),
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Schedule run watchdog loop error: %s", exc)
        await asyncio.sleep(60)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Expand AnyIO worker threadpool per Uvicorn worker to prevent thread starvation under load
    try:
        thread_tokens = int(os.getenv("ANYIO_THREAD_TOKENS", "60"))
        anyio.to_thread.current_default_thread_limiter().total_tokens = thread_tokens
        logger.info("Configured AnyIO threadpool tokens=%d worker=%s", thread_tokens, _WORKER_ID)
    except Exception as exc:
        logger.warning("Could not adjust AnyIO threadpool tokens: %s", exc)

    logger.info("Application startup: Starting WebSocket Heartbeat...")
    websocket_manager.start_heartbeat()
    await redis_manager.init_redis()
    try:
        if await _acquire_bg_lock("schedule_startup_recovery", 30):
            def _recover(recovery_db):
                return ga_schedule_service.recover_interrupted_runs(
                    recovery_db,
                    dispatch_fn=dispatch_ga_task_standalone,
                )
            recovery_stats = await asyncio.to_thread(
                lambda: _run_sync_db_job_with_return(_recover)
            )
            logger.info("Application startup: Schedule run recovery %s", recovery_stats)
    except Exception as exc:
        logger.exception("Schedule run startup recovery error: %s", exc)
    reminder_task = asyncio.create_task(_streak_reminder_loop())
    fsrs_reminder_task = asyncio.create_task(_fsrs_daily_reminder_loop())
    roadmap_daily_task = asyncio.create_task(_roadmap_daily_session_loop())
    auto_close_task = asyncio.create_task(_session_auto_close_loop())
    schedule_watchdog_task = asyncio.create_task(_schedule_run_watchdog_loop())
    yield
    logger.info("Application shutdown: Stopping background loops & WebSocket Heartbeat...")
    schedule_watchdog_task.cancel()
    reminder_task.cancel()
    fsrs_reminder_task.cancel()
    roadmap_daily_task.cancel()
    auto_close_task.cancel()
    await asyncio.to_thread(ga_schedule_service.shutdown_active_runs, 10.0)
    if websocket_manager._heartbeat_task:
        websocket_manager._heartbeat_task.cancel()
    await chatbot_service.close()
    await redis_manager.close_redis()


def _run_sync_db_job_with_return(fn):
    db_session = database.SessionLocal()
    try:
        return fn(db_session)
    finally:
        db_session.close()


app = FastAPI(
    title=settings.PROJECT_NAME,
    version=settings.VERSION,
    lifespan=lifespan,
)

app.add_exception_handler(APIException, api_exception_handler)
app.add_exception_handler(HTTPException, http_exception_handler)
app.add_exception_handler(RequestValidationError, validation_exception_handler)
app.add_exception_handler(Exception, global_exception_handler)

db = database.get_db()

# Set all CORS enabled origins
if settings.BACKEND_CORS_ORIGINS:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[str(origin) for origin in settings.BACKEND_CORS_ORIGINS],
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"],
        allow_headers=["*"],
    )

# Pure ASGI Request-ID + timing + JSON access logs + DogStatsD/Prometheus metrics
app.add_middleware(RequestObservabilityMiddleware)
setup_prometheus_endpoint(app)


@app.get("/")
async def root():
    return {
        "message": f"Welcome to {settings.PROJECT_NAME}",
        "version": settings.VERSION,
        "docs_url": "/docs"
    }

@app.get("/health")
@app.get("/health/live")
async def health_check():
    return {"status": "healthy"}


@app.get("/health/ready")
async def readiness_check():
    """Readiness probe verifying PostgreSQL and Redis connectivity with bounded latency."""
    def _probe_db() -> dict:
        t0 = time.perf_counter()
        s = database.SessionLocal()
        try:
            s.execute(text("SELECT 1"))
            return {"status": "healthy", "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2)}
        except Exception as exc:
            return {"status": "unhealthy", "error": type(exc).__name__}
        finally:
            s.close()

    db_res = await asyncio.to_thread(_probe_db)

    redis_res = {"status": "degraded", "latency_ms": None}
    if redis_manager.redis_client is not None:
        t0 = time.perf_counter()
        try:
            await redis_manager.redis_client.ping()
            redis_res = {"status": "healthy", "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2)}
        except Exception as exc:
            redis_res = {"status": "degraded", "error": type(exc).__name__}

    db_ok = db_res["status"] == "healthy"
    overall = "healthy" if (db_ok and redis_res["status"] == "healthy") else ("degraded" if db_ok else "unhealthy")
    status_code = 200 if db_ok else 503
    return JSONResponse(
        status_code=status_code,
        content={
            "status": overall,
            "checks": {"postgresql": db_res, "redis": redis_res},
        },
    )

api_router = APIRouter()

api_router.include_router(auth.router)
api_router.include_router(users.router)
api_router.include_router(room.router)
api_router.include_router(course.router) 
api_router.include_router(classes.router)
api_router.include_router(enrollment.router)
api_router.include_router(class_session.router)
api_router.include_router(attendance.router)
api_router.include_router(schedule.router)
api_router.include_router(ga_schedule.router)
api_router.include_router(auto_schedule.router)
api_router.include_router(schedule_runs.router)
api_router.include_router(message.router)
api_router.include_router(test.router)
api_router.include_router(notification.router)
api_router.include_router(kpi.router)
api_router.include_router(invoice.router)
api_router.include_router(payment.router)
api_router.include_router(report.router)
api_router.include_router(refund.router)
api_router.include_router(chatbot.router)
api_router.include_router(audit_log.router)
api_router.include_router(lead.router)
api_router.include_router(recommendation.router)
api_router.include_router(substitution.router)
api_router.include_router(certificate.router)
api_router.include_router(class_posts.router)
api_router.include_router(class_post_comments.router)
api_router.include_router(wallet.router)
api_router.include_router(vocabulary.router)
api_router.include_router(flashcard.router)
api_router.include_router(public.router)
api_router.include_router(pronunciation.router)
api_router.include_router(dictionary.router)
api_router.include_router(self_study.router)
api_router.include_router(adaptive_quiz.router)
api_router.include_router(streak.router)
api_router.include_router(system_config.router)
api_router.include_router(system_health.router)
api_router.include_router(analytics.router)
api_router.include_router(roadmap.router)
api_router.include_router(content_bank.bank_router)
api_router.include_router(content_bank.practice_router)

app.include_router(api_router, prefix="/api/v1")
