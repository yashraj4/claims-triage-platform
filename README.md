# Claims Triage & Settlement Reconciliation

A claims intake, triage, and settlement reconciliation system.

- **Frontend** (React + Vite): claims queue and intake form, claim detail with
  per-check triage results, reconciliation report with a discrepancy breakdown,
  filters, and pagination.
- **Backend** (FastAPI + PostgreSQL): idempotent claim intake, deterministic
  rule-based triage, SQL-driven settlement reconciliation, CSV settlement
  upload, pytest suite, Locust load tests.
- **Data**: a generator that produces ~150k claims and ~50k settlement records
  with planted anomalies — duplicate payments, rounding drift, late
  settlements, orphaned records, malformed dates, invalid status transitions.

Money is `NUMERIC(18,2)` in Postgres and `Decimal` in Python. Amounts travel as
JSON strings (`"12450.05"`) and the UI never parses them as floats.

## Quick start

Prerequisites: Python 3.10+, PostgreSQL 17 on `127.0.0.1:5432` (trust auth for
local dev), Node 20+.

```bash
pip install -r requirements.txt

python scripts/init_db.py
python scripts/generate_claims.py --claims 150000 --policies 2000 --seed 42 --out data
python scripts/load_data.py --data data      # 602k rows, ~40 s

cd backend && python -m uvicorn app.main:app --host 127.0.0.1 --port 8000

# in another terminal; proxies /api and /health to :8000
cd frontend && npm install && npm run dev    # http://localhost:5173
```

Check that the loaded data reconciles against the generator's manifest:

```bash
python backend/tests/verify_ground_truth.py
cd backend && python -m pytest tests/ -q --ignore=tests/verify_ground_truth.py
```

## API

Base path `/api/v1`. Errors use the envelope
`{"error": {"code", "message", "details"}, "request_id"}`.

| Method | Path | Notes |
|---|---|---|
| `POST` | `/claims` | Idempotent intake via `Idempotency-Key` header or body field. `201` first time, `200` + `idempotent_replay: true` on replay, `409 IDEMPOTENCY_KEY_CONFLICT` if the key is reused with a different body. |
| `GET` | `/claims` | `page`, `limit`, `status` (comma-separated), `q` (substring on claim/policy id). |
| `GET` | `/claims/{id}` | Claim + last triage + status history. |
| `POST` | `/claims/{id}/triage` | Runs the triage rules. `409 INVALID_STATUS_TRANSITION` on terminal claims. |
| `GET` | `/claims/{id}/triage` | Stored triage result. |
| `POST` | `/reconciliations/run` | Sweeps staged settlement batches, returns `201`. Pass `{batch_id}` to scope to one batch. |
| `POST` | `/reconciliations/upload` | CSV settlement upload (50 MB cap). Malformed rows are kept and flagged `INVALID_RECORD`, never dropped. |
| `GET` | `/reconciliations/runs` | Recent runs. |
| `GET` | `/reconciliations/{run_id}/report` | Filters: `discrepancy_type`, `claim_id`, `batch_id`, `min_abs_delta`, `limit`, `offset`. |
| `POST` | `/reconciliations/{run_id}/summary` | Optional natural-language summary of the run. See note below. |
| `GET` | `/health` | Liveness. |

### Triage

Every rule runs — no short-circuiting — and each returns `PASS`, `FLAG`, or
`FAIL` with a message. The decision falls out of the results:

```
any FAIL  -> REJECTED
any FLAG  -> UNDER_REVIEW   (never downgrades a claim already UNDER_REVIEW)
else      -> VALIDATED
```

Checks: `POLICY_EXISTS`, `LOSS_DATE_VALID`, `POLICY_ACTIVE_AT_LOSS`,
`FILING_WINDOW`, `AMOUNT_VALID`, `COVERAGE_LIMIT`, `DUPLICATE_CLAIM`,
`INTAKE_DATA_QUALITY`.

### Reconciliation

Discrepancy types: `DUPLICATE_SETTLEMENT`, `MISSING_CLAIM`,
`MISSING_SETTLEMENT`, `ROUNDING_DRIFT` (|Δ| ≤ 0.05), `AMOUNT_MISMATCH`,
`LATE_SETTLEMENT` (> 30-day SLA), `POLICY_INACTIVE`, `NEGATIVE_AMOUNT`,
`INVALID_RECORD`.

`delta` is computed in SQL as `NUMERIC` and classification
(`classify_settlement_row`) is a pure function over exact decimals, so a row
always classifies the same way and the report is reproducible.

The summary endpoint is the only place an LLM appears. It receives aggregate
counts and a few sample rows (ids and amounts only, no claimant refs or other
PII), and it rephrases numbers that SQL already computed. Without an API key
it falls back to a deterministic template. The discrepancy table itself never
goes through it.

## Layout

```
scripts/               generate_claims.py, init_db.py, load_data.py
backend/sql/           001_schema.sql
backend/app/           config, db, errors, models, schemas, bootstrap
backend/app/api/       claims.py, reconciliations.py
backend/app/services/  rules, triage, staging, reconciliation, ai_summary
backend/tests/         pytest suite + verify_ground_truth.py
frontend/src/          App.jsx, views/, api.js, lib/format.js
loadtest/              run_locust.py, locustfile.py, compare.py
data/                  generated CSVs + anomalies_manifest.json (git-ignored)
BENCHMARKS.md          measured before/after numbers and the bugs they caught
```

## Testing

```bash
cd backend
python -m pytest tests/ -q --ignore=tests/verify_ground_truth.py   # 107 passed, 4 skipped, ~15 s
python tests/verify_ground_truth.py                                # full sweep vs manifest

# the same ground-truth check as an opt-in test
RUN_SLOW_TESTS=1 python -m pytest tests/test_ground_truth_slow.py -v
```

The reconciliation fixture plants 14 rows and asserts exact discrepancy counts
for each, so any change to classification or SQL that shifts a single row fails
the suite. Summary tests pin `Settings`, so nothing touches the network.

### Load test

```bash
python loadtest/run_locust.py --headless -u 40 -t 60s -r 8 \
    --csv loadtest/results/final --html loadtest/results/final.html
python loadtest/compare.py loadtest/results/baseline_stats.csv loadtest/results/final_stats.csv
```

`run_locust.py` exists because importing `locust` directly crashes on this
machine — gevent has to monkey-patch the stdlib first.

Results (40 users, 60 s): **41.5 → 75.8 req/s, p95 2,100 → 480 ms,
p99 3,800 → 620 ms, 0 failures.** A full reconciliation sweep takes 2,339 ms
over 52,519 rows, p95 chunk latency 327 ms. Tuning details and the raw numbers
are in [BENCHMARKS.md](BENCHMARKS.md).

## Configuration

| Env var | Default | Purpose |
|---|---|---|
| `DATABASE_URL` | `postgresql+psycopg2://postgres@127.0.0.1:5432/claims_qa` | DB connection |
| `RECONCILIATION_CHUNK_SIZE` | `10000` | Rows per reconciliation chunk |
| `SETTLEMENT_SLA_DAYS` | `30` | Late-settlement threshold |
| `ROUNDING_TOLERANCE` | `0.05` | \|Δ\| at or below → `ROUNDING_DRIFT` |
| `AMOUNT_SANITY_CAP` | `100000000.00` | Above → flagged, not rejected |
| `DB_PARALLEL_WORKERS` | `0` | Per-connection `max_parallel_workers_per_gather`. `0` is fastest on this workload; set `-1` for the server default (see BENCHMARKS §4.3) |
| `AI_API_KEY` / `OPENAI_API_KEY` | *(empty)* | Enables the LLM summary; without it the endpoint uses the fallback template |
| `AI_BASE_URL` / `AI_MODEL` / `AI_TIMEOUT_SECONDS` | `https://api.openai.com/v1` / `gpt-4o-mini` / `20` | Summary endpoint settings |

## Notes

- Idempotency is keyed on a content hash of the request body, so a retried
  POST can't double-create a claim even if two copies land at once.
- Reconciliation runs in 10k-row chunks to keep memory flat and to produce real
  p50/p95/p99 chunk latency instead of one opaque total.
- `verify_ground_truth.py` compares a full run against
  `anomalies_manifest.json` and fails on any mismatch. Two generator bugs
  (documented in BENCHMARKS §3.2 and §3.3) were caught this way.
