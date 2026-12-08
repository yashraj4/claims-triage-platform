"""SQLAlchemy engine + session management (engines cached per URL)."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from .config import settings

_engines: dict[str, Engine] = {}
_factories: dict[str, sessionmaker[Session]] = {}


def get_engine(url: str | None = None) -> Engine:
    """One engine per URL (tests bind their own DB without clobbering the app)."""
    key = url or settings.database_url
    if key not in _engines:
        _engines[key] = create_engine(key, pool_pre_ping=True, future=True)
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
