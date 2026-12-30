from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker, Session
import os
from dotenv import load_dotenv

load_dotenv()

DATABASE_URL = os.getenv("DATABASE_URL")
SQL_ECHO = os.getenv("SQL_ECHO", "false").strip().lower() == "true"
DB_POOL_SIZE = int(os.getenv("DB_POOL_SIZE", "15"))
DB_MAX_OVERFLOW = int(os.getenv("DB_MAX_OVERFLOW", "15"))
DB_POOL_TIMEOUT = int(os.getenv("DB_POOL_TIMEOUT", "15"))

_engine_kwargs = {
    "echo": SQL_ECHO,
    "pool_size": DB_POOL_SIZE,
    "max_overflow": DB_MAX_OVERFLOW,
    "pool_timeout": DB_POOL_TIMEOUT,
    "pool_pre_ping": True,
    "pool_recycle": 300,
}

if DATABASE_URL and DATABASE_URL.startswith("postgres"):
    _engine_kwargs["connect_args"] = {
        "connect_timeout": 5,
        "options": "-c statement_timeout=15000",
    }

engine = create_engine(DATABASE_URL, **_engine_kwargs)


def _sync_pool_metrics(*_args, **_kwargs) -> None:
    try:
        from app.core.metrics import update_db_pool_metrics

        update_db_pool_metrics(engine)
    except Exception:
        pass


event.listen(engine, "checkout", _sync_pool_metrics)
event.listen(engine, "checkin", _sync_pool_metrics)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
