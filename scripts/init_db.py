#!/usr/bin/env python3
"""Create the database (if needed) and apply the schema.

Usage:
    python scripts/init_db.py                       # default DATABASE_URL
    python scripts/init_db.py --database-url postgresql+psycopg2://.../db
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.bootstrap import bootstrap, psycopg2_url  # noqa: E402
from app.config import settings  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser(description="Create DB + apply schema")
    ap.add_argument("--database-url", default=settings.database_url)
    args = ap.parse_args()

    bootstrap(args.database_url)
    print(f"database ready: {psycopg2_url(args.database_url)}")
    print(f"schema applied : {Path('backend/sql/001_schema.sql').resolve()}")


if __name__ == "__main__":
    main()
