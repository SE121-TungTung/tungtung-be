from fastapi import FastAPI, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.staticfiles import StaticFiles
import os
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
)
from app.routers import flashcard, adaptive_quiz, streak
from fastapi.middleware.cors import CORSMiddleware
from fastapi import APIRouter
from contextlib import asynccontextmanager
import asyncio
from app.core.redis import redis_manager
from app.services.streak import streak_service

app = FastAPI(
    title=settings.PROJECT_NAME,
    version=settings.VERSION
    #,
    #openapi_url=f"{settings.API_V1_STR}/openapi.json"
)

app.add_exception_handler(APIException, api_exception_handler)
app.add_exception_handler(HTTPException, http_exception_handler)
app.add_exception_handler(RequestValidationError, validation_exception_handler)
app.add_exception_handler(Exception, global_exception_handler)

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


@asynccontextmanager
async def lifespan(app: FastAPI):
    print("Application startup: Starting WebSocket Heartbeat...")
    message.manager.start_heartbeat()
    await redis_manager.init_redis()
    reminder_task = asyncio.create_task(_streak_reminder_loop())
    yield
    print("Application shutdown: Stopping WebSocket Heartbeat...")
    reminder_task.cancel()
    if message.manager._heartbeat_task:
        message.manager._heartbeat_task.cancel()
    await redis_manager.close_redis()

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

app.include_router(api_router, prefix="/api/v1")

os.makedirs("media/receipts", exist_ok=True)
os.makedirs("media/certificates", exist_ok=True)
app.mount("/receipts", StaticFiles(directory="media/receipts"), name="receipts")
app.mount("/media", StaticFiles(directory="media"), name="media")
