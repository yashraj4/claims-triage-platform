"""Database bootstrap helpers: create database + apply schema SQL.

Used by scripts/init_db.py, scripts/load_data.py, and the test suite.
"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import urlparse, urlunparse

import psycopg2
from psycopg2 import sql

SCHEMA_FILE = Path(__file__).resolve().parents[1] / "sql" / "001_schema.sql"


def split_database_url(url: str) -> tuple[str, str]:
    """Return (connection-url-without-db, database-name).

    Accepts both sqlalchemy style (postgresql+psycopg2://...) and plain
    psycopg2 style (postgresql://...).
    """
    parsed = urlparse(url)
    dbname = (parsed.path or "/").lstrip("/") or "postgres"
    scheme = parsed.scheme.split("+")[0] or "postgresql"
    base = urlunparse((scheme, parsed.netloc, "", "", "", ""))
    return base, dbname


def ensure_database(url: str) -> None:
    """Create the target database if it does not exist (idempotent)."""
    base, dbname = split_database_url(url)
    conn = psycopg2.connect(base)
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (dbname,))
            if cur.fetchone() is None:
                cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(dbname)))
    finally:
        conn.close()


def apply_schema(url: str, schema_file: Path | None = None) -> None:
    """Apply the schema SQL (idempotent: all objects use IF NOT EXISTS)."""
    path = schema_file or SCHEMA_FILE
    script = path.read_text(encoding="utf-8")
    conn = psycopg2.connect(psycopg2_url(url))
    conn.autocommit = True  # the script manages its own BEGIN/COMMIT
    try:
        with conn.cursor() as cur:
            cur.execute(script)
    finally:
        conn.close()


def bootstrap(url: str, schema_file: Path | None = None) -> None:
    ensure_database(url)
    apply_schema(url, schema_file)


def psycopg2_url(url: str) -> str:
    """Convert sqlalchemy URL (postgresql+psycopg2://...) to psycopg2 URL."""
    return url.replace("postgresql+psycopg2://", "postgresql://", 1)
