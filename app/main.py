from fastapi import FastAPI, HTTPException
from fastapi.exceptions import RequestValidationError
import app.core.database as database
from app.core.config import settings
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
)
from app.routers import flashcard, adaptive_quiz, streak
from fastapi.middleware.cors import CORSMiddleware
from fastapi import APIRouter
from contextlib import asynccontextmanager
import asyncio
from app.core.redis import redis_manager
from app.services.ai.chatbot_service import chatbot_service
from app.services.infra.websocket import manager as websocket_manager
from app.services.streak import streak_service
from app.services.academic.attendance_service import attendance_service
from app.services.schedule.ga_service import ga_schedule_service
from app.tasks.ga_tasks import dispatch_ga_task_standalone

async def _streak_reminder_loop():
    while True:
        try:
            db_session = database.SessionLocal()
            try:
                streak_service.send_daily_streak_reminders(db_session, force=False)
            finally:
                db_session.close()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"Streak reminder loop error: {exc}")
        await asyncio.sleep(900)


async def _session_auto_close_loop():
    while True:
        try:
            db_session = database.SessionLocal()
            try:
                attendance_service.auto_close_expired_sessions(db_session, grace_minutes=30)
            finally:
                db_session.close()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"Session auto-close loop error: {exc}")
        await asyncio.sleep(600)


async def _schedule_run_watchdog_loop():
    while True:
        try:
            db_session = database.SessionLocal()
            try:
                ga_schedule_service.reap_timed_out_runs(db_session)
            finally:
                db_session.close()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"Schedule run watchdog loop error: {exc}")
        await asyncio.sleep(60)


@asynccontextmanager
async def lifespan(app: FastAPI):
    print("Application startup: Starting WebSocket Heartbeat...")
    websocket_manager.start_heartbeat()
    await redis_manager.init_redis()
    try:
        recovery_db = database.SessionLocal()
        try:
            recovery_stats = ga_schedule_service.recover_interrupted_runs(
                recovery_db,
                dispatch_fn=dispatch_ga_task_standalone,
            )
            print(f"Application startup: Schedule run recovery {recovery_stats}")
        finally:
            recovery_db.close()
    except Exception as exc:
        print(f"Schedule run startup recovery error: {exc}")
    reminder_task = asyncio.create_task(_streak_reminder_loop())
    auto_close_task = asyncio.create_task(_session_auto_close_loop())
    schedule_watchdog_task = asyncio.create_task(_schedule_run_watchdog_loop())
    yield
    print("Application shutdown: Stopping WebSocket Heartbeat...")
    schedule_watchdog_task.cancel()
    reminder_task.cancel()
    auto_close_task.cancel()
    await asyncio.to_thread(ga_schedule_service.shutdown_active_runs, 10.0)
    if websocket_manager._heartbeat_task:
        websocket_manager._heartbeat_task.cancel()
    await chatbot_service.close()
    await redis_manager.close_redis()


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


@app.get("/")
async def root():
    return {
        "message": f"Welcome to {settings.PROJECT_NAME}",
        "version": settings.VERSION,
        "docs_url": "/docs"
    }

@app.get("/health")
async def health_check():
    return {"status": "healthy"}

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

app.include_router(api_router, prefix="/api/v1")
