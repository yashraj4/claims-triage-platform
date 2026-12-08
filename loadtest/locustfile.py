"""Locust load test for the Claims Triage & Settlement Reconciliation API.

Run through the wrapper (gevent monkey-patching must happen first):

    python loadtest/run_locust.py --headless -u 40 -t 60s

User mix (weights):
  * ClaimsReadUser  (w=6)  - queue pagination + claim detail (the hot read path)
  * ClaimsWriteUser (w=3)  - idempotent intake + triage (the write path)
  * ReconUser       (w=1)  - report reads; occasionally triggers a full run
                             (a full sweep costs ~2.5s of DB work, so it is
                             deliberately rare)
"""

from __future__ import annotations

import random
import uuid

from locust import HttpUser, between, task


def claim_id() -> str:
    """Random existing claim id (generator produces CLM-########)."""
    return f"CLM-{random.randint(1, 150_060):08d}"


class ClaimsReadUser(HttpUser):
    """Hot path: queue pagination, filters, detail lookups."""

    weight = 6
    wait_time = between(0.05, 0.4)

    def on_start(self) -> None:
        # Grab a run id once so report reads hit a real run.
        resp = self.client.get("/api/v1/reconciliations/runs?limit=1")
        items = resp.json().get("items") or []
        self.run_id = items[0]["run_id"] if items else None

    @task(5)
    def list_claims(self) -> None:
        page = random.randint(1, 50)
        params = {"page": page, "limit": 25}
        if random.random() < 0.3:
            params["status"] = random.choice(
                ["SUBMITTED", "VALIDATED", "UNDER_REVIEW", "APPROVED", "REJECTED"]
            )
        with self.client.get("/api/v1/claims", params=params, catch_response=True) as r:
            if r.status_code == 200 and r.json().get("items") is not None:
                r.success()
            else:
                r.failure(f"status={r.status_code}")

    @task(3)
    def get_claim(self) -> None:
        with self.client.get(
            f"/api/v1/claims/{claim_id()}", catch_response=True
        ) as r:
            if r.status_code in (200, 404):  # 404 is valid for random ids
                r.success()
            else:
                r.failure(f"status={r.status_code}")

    @task(1)
    def search_claims(self) -> None:
        self.client.get(
            "/api/v1/claims",
            params={"q": f"CLM-{random.randint(1, 150_060):08d}", "limit": 25},
        )

    @task(2)
    def read_report(self) -> None:
        if not self.run_id:
            return
        params = {"limit": 50, "offset": random.randint(0, 900) * 50}
        if random.random() < 0.4:
            params["discrepancy_type"] = random.choice(
                [
                    "ROUNDING_DRIFT",
                    "AMOUNT_MISMATCH",
                    "LATE_SETTLEMENT",
                    "DUPLICATE_SETTLEMENT",
                ]
            )
        with self.client.get(
            f"/api/v1/reconciliations/{self.run_id}/report",
            params=params,
            catch_response=True,
        ) as r:
            if r.status_code == 200:
                r.success()
            else:
                r.failure(f"status={r.status_code}")


class ClaimsWriteUser(HttpUser):
    """Write path: idempotent intake + deterministic triage."""

    weight = 3
    wait_time = between(0.2, 1.0)

    @task
    def create_and_triage(self) -> None:
        # Unique key per attempt -> always the 201 "created" branch.
        key = uuid.uuid4().hex
        payload = {
            "policy_id": f"POL-{random.randint(1, 2000):06d}",
            "amount_claimed": f"{random.randint(500, 90000)}.{random.randint(0, 99):02d}",
            "loss_date": "2026-11-15",
            "status": "SUBMITTED",
            "source": "API",
        }
        with self.client.post(
            "/api/v1/claims",
            json=payload,
            headers={"Idempotency-Key": key},
            catch_response=True,
        ) as r:
            if r.status_code not in (201, 200):
                r.failure(f"status={r.status_code} body={r.text[:200]}")
                return
            claim_id_val = r.json()["claim_id"]

        # Replay the same key once: must be a 200 idempotent replay, never a dup.
        with self.client.post(
            "/api/v1/claims",
            json=payload,
            headers={"Idempotency-Key": key},
            catch_response=True,
        ) as r:
            if r.status_code == 200 and r.json().get("idempotent_replay") is True:
                r.success()
            else:
                r.failure(f"replay status={r.status_code} body={r.text[:200]}")

        self.client.post(f"/api/v1/claims/{claim_id_val}/triage")


class ReconUser(HttpUser):
    """Report reads + rare full reconciliation runs."""

    weight = 1
    wait_time = between(1.0, 3.0)

    def on_start(self) -> None:
        resp = self.client.get("/api/v1/reconciliations/runs?limit=1")
        items = resp.json().get("items") or []
        self.run_id = items[0]["run_id"] if items else None

    @task(10)
    def read_report_summary(self) -> None:
        if not self.run_id:
            return
        self.client.get(
            f"/api/v1/reconciliations/{self.run_id}/report",
            params={"limit": 10},
        )

    @task(1)
    def trigger_run(self) -> None:
        """A full sweep over 52,519 settlement rows (~2.5s of DB work)."""
        with self.client.post(
            "/api/v1/reconciliations/run",
            json={},
            catch_response=True,
            timeout=60,
        ) as r:
            # 201 = new run created, 200 = ... (runs are never replayed, but we
            # accept both so the assertion tracks the API contract, not a guess)
            if r.status_code in (200, 201):
                self.run_id = r.json()["run_id"]
                r.success()
            else:
                r.failure(f"status={r.status_code} body={r.text[:200]}")
