"""SQLAlchemy database engine and session lifecycle for KiranaFlow AI.

Supports SQLite for zero-config local/dev execution and PostgreSQL via
DATABASE_URL in production.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Generator

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

BACKEND_DIR = Path(__file__).resolve().parent
DATA_DIR = BACKEND_DIR / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
DEFAULT_DB_PATH = DATA_DIR / "kiranaflow.db"


class Base(DeclarativeBase):
    """Declarative base for all KiranaFlow ORM models."""


def resolve_database_url(explicit_url: str | None = None) -> str:
    """Resolve database connection string (SQLite default -> PostgreSQL in prod)."""
    url = (explicit_url or os.getenv("DATABASE_URL") or "").strip()
    if not url:
        return f"sqlite:///{DEFAULT_DB_PATH.as_posix()}"
    # Name the installed driver. Hosts give postgres:// or postgresql://, and
    # SQLAlchemy 2.1 reads the latter as psycopg 3, which is not installed.
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return url.replace(prefix, "postgresql+psycopg2://", 1)
    return url


def _build_engine(database_url: str) -> Engine:
    kwargs: dict = {"pool_pre_ping": True}
    if database_url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False}
    engine = create_engine(database_url, **kwargs)

    if database_url.startswith("sqlite"):
        @event.listens_for(engine, "connect")
        def _set_sqlite_pragmas(dbapi_conn, _connection_record):
            cursor = dbapi_conn.cursor()
            cursor.execute("PRAGMA foreign_keys=ON;")
            cursor.execute("PRAGMA journal_mode=WAL;")
            cursor.close()

    return engine


_CURRENT_URL: str | None = None
_EXPLICIT_CONFIGURED: bool = False
_ENGINE: Engine | None = None
_SESSION_FACTORY: sessionmaker[Session] | None = None


def configure_database(database_url: str | None = None) -> Engine:
    """Initialize or reconfigure the module-level SQLAlchemy engine & SessionLocal."""
    global _CURRENT_URL, _EXPLICIT_CONFIGURED, _ENGINE, _SESSION_FACTORY
    target_url = resolve_database_url(database_url)
    _EXPLICIT_CONFIGURED = bool(database_url)
    if _ENGINE is not None and _CURRENT_URL == target_url:
        return _ENGINE
    if _ENGINE is not None:
        _ENGINE.dispose()
    _CURRENT_URL = target_url
    _ENGINE = _build_engine(target_url)
    _SESSION_FACTORY = sessionmaker(
        bind=_ENGINE,
        autoflush=False,
        autocommit=False,
        expire_on_commit=False,
    )
    return _ENGINE


def get_engine() -> Engine:
    env_url = (os.getenv("DATABASE_URL") or "").strip()
    if _ENGINE is None:
        return configure_database(env_url or None)
    if env_url and not _EXPLICIT_CONFIGURED:
        resolved_env = resolve_database_url(env_url)
        if resolved_env != _CURRENT_URL:
            return configure_database(resolved_env)
    return _ENGINE


def get_session_factory() -> sessionmaker[Session]:
    get_engine()
    assert _SESSION_FACTORY is not None
    return _SESSION_FACTORY


def init_db(database_url: str | None = None) -> Engine:
    """Ensure all ORM tables exist on the active engine."""
    import models_db  # noqa: F401 — register ORM metadata before create_all

    engine = configure_database(database_url) if database_url else get_engine()
    Base.metadata.create_all(bind=engine)
    return engine


def get_db() -> Generator[Session, None, None]:
    """FastAPI dependency yielding a scoped SQLAlchemy session."""
    factory = get_session_factory()
    db = factory()
    try:
        yield db
    finally:
        db.close()
