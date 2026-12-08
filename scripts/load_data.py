#!/usr/bin/env python3
"""Bulk-load generated CSVs into PostgreSQL using COPY.

Order respects foreign keys: policies -> claims -> claim_events, then
settlement_records (staged through the SAME strict validator the API uses).

Timing per table is printed so BENCHMARKS.md records real load numbers.

Usage:
    python scripts/generate_claims.py --claims 150000 --out data   # Step A
    python scripts/load_data.py --data data
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import sys
import time
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

import psycopg2  # noqa: E402

from app.bootstrap import bootstrap, psycopg2_url  # noqa: E402
from app.config import settings  # noqa: E402
from app.services.staging import validate_record  # noqa: E402


def _append_note(existing: str, note: str) -> str:
    if not existing:
        return json.dumps([note])
    try:
        notes = json.loads(existing)
        if isinstance(notes, list):
            notes.append(note)
            return json.dumps(notes)
    except (ValueError, TypeError):
        pass
    return f"{existing}; {note}"


def copy_rows(cur: Any, table: str, columns: Sequence[str],
              rows: Iterable[Sequence[Any]]) -> int:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    count = 0
    for row in rows:
        writer.writerow(["" if v is None else v for v in row])
        count += 1
    buf.seek(0)
    col_list = ", ".join(columns)
    cur.copy_expert(
        f"COPY {table} ({col_list}) FROM STDIN WITH (FORMAT csv, NULL '')", buf)
    return count


def policy_rows(path: Path) -> Iterator[Sequence[Any]]:
    with path.open(newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            yield [r["policy_id"], r["policyholder_name"], r["line_of_business"],
                   r["coverage_limit"], r["deductible"], r["status"],
                   r["effective_date"], r["expiry_date"], r["filing_window_days"]]


# COPY runs with `NULL ''`, so an empty load_notes would become NULL and break
# the NOT NULL constraint.  A sentinel is written instead and normalized to ''
# immediately after the COPY (see main()).
EMPTY_NOTES_SENTINEL = "__NO_NOTES__"


def claim_rows(path: Path) -> Iterator[Sequence[Any]]:
    """Legacy-ETL semantics: strict where possible, but never drops a row -
    unparsable values become NULL and are recorded in load_notes."""
    with path.open(newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            notes = r.get("load_notes", "") or ""
            loss_date = (r.get("loss_date") or "").strip()
            if loss_date:
                try:
                    datetime.strptime(loss_date, "%Y-%m-%d")
                except ValueError:
                    notes = _append_note(
                        notes, f"loader: unparsable loss_date {loss_date!r}")
                    loss_date = ""
            amount = (r.get("amount_claimed") or "").strip()
            if amount:
                try:
                    Decimal(amount)
                except InvalidOperation:
                    notes = _append_note(
                        notes, f"loader: unparsable amount_claimed {amount!r}")
                    amount = ""
            yield [r["claim_id"], r["policy_id"] or None, r["claimant_ref"],
                   amount or None, r.get("currency") or "INR",
                   loss_date or None, r["submitted_at"], r["status"],
                   r["source"], notes or EMPTY_NOTES_SENTINEL]


def event_rows(path: Path) -> Iterator[Sequence[Any]]:
    with path.open(newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            yield [r["event_id"], r["claim_id"], r["from_status"] or None,
                   r["to_status"], r["occurred_at"], r["actor"], r["note"],
                   r["valid"].strip().lower() in ("true", "1", "t", "yes")]


def settlement_rows(path: Path) -> Iterator[Sequence[Any]]:
    """Stage through the API's strict validator: raw columns preserved,
    parsed columns NULL when invalid, load_status/load_error recorded."""
    with path.open(newline="", encoding="utf-8") as fh:
        for i, r in enumerate(csv.DictReader(fh)):
            default_batch = (r.get("batch_id") or "").strip() or "DEFAULT_BATCH"
            staged = validate_record(r, default_batch)
            settlement_id = staged.settlement_id or f"__INVALID_ROW_{i}"
            yield [settlement_id, staged.claim_id, staged.batch_id,
                   staged.amount_paid,
                   staged.settled_at.isoformat() if staged.settled_at else None,
                   staged.payment_ref, staged.raw_amount, staged.raw_settled_at,
                   staged.load_status, staged.load_error]


def timed_copy(cur: Any, label: str, table: str, columns: Sequence[str],
               rows: Iterable[Sequence[Any]]) -> tuple[int, float]:
    start = time.perf_counter()
    count = copy_rows(cur, table, columns, rows)
    elapsed = time.perf_counter() - start
    rate = count / elapsed if elapsed > 0 else 0.0
    print(f"  {label:<16} {count:>9,} rows in {elapsed:6.2f}s "
          f"({rate:>10,.0f} rows/s)")
    return count, elapsed


def main() -> None:
    ap = argparse.ArgumentParser(description="COPY-load generated CSV data")
    ap.add_argument("--data", default="data")
    ap.add_argument("--database-url", default=settings.database_url)
    ap.add_argument("--no-truncate", action="store_true",
                    help="load into existing tables instead of truncating")
    args = ap.parse_args()

    data_dir = Path(args.data)
    for required in ("policies.csv", "claims.csv", "claim_events.csv",
                     "settlements.csv"):
        if not (data_dir / required).exists():
            raise SystemExit(
                f"missing {data_dir / required} - run scripts/generate_claims.py first")

    url = psycopg2_url(args.database_url)
    print(f"bootstrapping {url} ...")
    bootstrap(args.database_url)

    conn = psycopg2.connect(url)
    conn.autocommit = False
    timings: list[tuple[str, int, float]] = []
    try:
        with conn.cursor() as cur:
            if not args.no_truncate:
                cur.execute("""
                    TRUNCATE claim_events, reconciliation_discrepancies,
                             reconciliation_runs, settlement_records,
                             claims, policies
                    RESTART IDENTITY CASCADE
                """)
            print("loading:")
            n, t = timed_copy(cur, "policies", "policies",
                              ["policy_id", "policyholder_name", "line_of_business",
                               "coverage_limit", "deductible", "status",
                               "effective_date", "expiry_date", "filing_window_days"],
                              policy_rows(data_dir / "policies.csv"))
            timings.append(("policies", n, t))

            n, t = timed_copy(cur, "claims", "claims",
                              ["claim_id", "policy_id", "claimant_ref",
                               "amount_claimed", "currency", "loss_date",
                               "submitted_at", "status", "source", "load_notes"],
                              claim_rows(data_dir / "claims.csv"))
            timings.append(("claims", n, t))
            # COPY maps '' -> NULL; normalize the sentinel back to ''.
            cur.execute("UPDATE claims SET load_notes = %s WHERE load_notes = %s",
                        ("", EMPTY_NOTES_SENTINEL))

            n, t = timed_copy(cur, "claim_events", "claim_events",
                              ["event_id", "claim_id", "from_status", "to_status",
                               "occurred_at", "actor", "note", "valid"],
                              event_rows(data_dir / "claim_events.csv"))
            timings.append(("claim_events", n, t))

            n, t = timed_copy(cur, "settlement_records", "settlement_records",
                              ["settlement_id", "claim_id", "batch_id",
                               "amount_paid", "settled_at", "payment_ref",
                               "raw_amount", "raw_settled_at",
                               "load_status", "load_error"],
                              settlement_rows(data_dir / "settlements.csv"))
            timings.append(("settlement_records", n, t))

            cur.execute("ANALYZE policies, claims, claim_events, settlement_records")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    total_rows = sum(n for _, n, _ in timings)
    total_time = sum(t for _, _, t in timings)
    print(f"total: {total_rows:,} rows in {total_time:.2f}s")
    print("run ANALYZE complete - planner statistics refreshed")


if __name__ == "__main__":
    main()
