"""SQLAlchemy engine + session management (engines cached per URL)."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.event import listen
from sqlalchemy.orm import Session, sessionmaker

from .config import settings

_engines: dict[str, Engine] = {}
_factories: dict[str, sessionmaker[Session]] = {}


def _apply_session_settings(dbapi_connection, _record) -> None:
    """Per-connection tuning (see BENCHMARKS.md for the measurements)."""
    workers = settings.db_parallel_workers
    if workers >= 0:
        with dbapi_connection.cursor() as cur:
            cur.execute(f"SET max_parallel_workers_per_gather = {workers}")


def get_engine(url: str | None = None) -> Engine:
    """One engine per URL (tests bind their own DB without clobbering the app)."""
    key = url or settings.database_url
    if key not in _engines:
        engine = create_engine(key, pool_pre_ping=True, future=True)
        listen(engine, "connect", _apply_session_settings)
        _engines[key] = engine
    return _engines[key]


def get_session_factory(url: str | None = None) -> sessionmaker[Session]:
    key = url or settings.database_url
    if key not in _factories:
        _factories[key] = sessionmaker(
            bind=get_engine(url), expire_on_commit=False, future=True)
    return _factories[key]


def get_session() -> Iterator[Session]:
    """FastAPI dependency - one session per request, commit on success."""
    session = get_session_factory()()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@contextmanager
def session_scope(url: str | None = None) -> Iterator[Session]:
    """Script/test helper - commit on success, rollback on error."""
    session = get_session_factory(url)()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
