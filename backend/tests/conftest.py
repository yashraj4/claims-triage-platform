"""Pytest configuration: isolated test database + fixtures.

DATABASE_URL is pointed at claims_qa_test BEFORE any app module is imported,
so the app engine, the service layer, and the API all see the same database
and the production DB is never touched by tests.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

TEST_DATABASE_URL = os.getenv(
    "TEST_DATABASE_URL",
    "postgresql+psycopg2://postgres@127.0.0.1:5432/claims_qa_test",
)
# Must happen before any `app.*` import (settings reads env at import time).
os.environ["DATABASE_URL"] = TEST_DATABASE_URL

from app.bootstrap import bootstrap  # noqa: E402
from app.db import get_session_factory  # noqa: E402
from sqlalchemy import text  # noqa: E402

TRUNCATE_SQL = """
    TRUNCATE claim_events, reconciliation_discrepancies, reconciliation_runs,
             settlement_records, claims, policies
    RESTART IDENTITY CASCADE
"""


@pytest.fixture(scope="session")
def test_database() -> str:
    bootstrap(TEST_DATABASE_URL)
    return TEST_DATABASE_URL


@pytest.fixture(scope="session")
def app(test_database):
    from app.main import create_app
    return create_app()


@pytest.fixture
def db_session(test_database):
    factory = get_session_factory(TEST_DATABASE_URL)
    session = factory()
    session.execute(text(TRUNCATE_SQL))
    session.commit()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def client(app, db_session):
    """HTTP client; depends on db_session so every test starts from clean tables."""
    from fastapi.testclient import TestClient
    with TestClient(app) as test_client:
        yield test_client
