"""Database engine and session management."""

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker, Session

from .config import get_settings

_engine = None
_SessionLocal = None


def init_db():
    """Initialize the database engine and session factory."""
    global _engine, _SessionLocal
    settings = get_settings()
    _engine = create_engine(
        settings.database_url,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        pool_recycle=3600,
        pool_pre_ping=True,
        echo=settings.debug,
    )
    _SessionLocal = sessionmaker(bind=_engine, autocommit=False, autoflush=False)


def _ensure_init():
    if _SessionLocal is None:
        init_db()


def get_db():
    """FastAPI dependency — yields a session and closes it after the request."""
    _ensure_init()
    db = _SessionLocal()
    try:
        yield db
    finally:
        db.close()


def get_db_session() -> Session:
    """Direct session for background tasks (caller must close)."""
    _ensure_init()
    return _SessionLocal()
