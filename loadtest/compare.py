"""Aggregate locust CSV stats into a per-endpoint-category comparison.

Usage: python loadtest/compare.py loadtest/results/baseline_stats.csv loadtest/results/tuned_stats.csv
"""

from __future__ import annotations

import csv
import sys
from pathlib import Path


def load(path: str) -> list[dict]:
    with open(path, encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.DictReader(fh))
    return [r for r in rows if (r.get("Name") or "") != "Aggregated"]


def category(name: str) -> str:
    if "?q=" in name:
        return "search q="
    if "/report" in name:
        return "report read"
    if name.endswith("/runs?limit=1"):
        return "runs list"
    if name == "/api/v1/reconciliations/run":
        return "run trigger"
    if name == "/api/v1/claims":
        return "claims list"
    if name.startswith("/api/v1/claims?"):
        return "claims page"
    if "/triage" in name:
        return "triage"
    if name.startswith("/api/v1/claims/"):
        return "claim detail"
    return "other"


def aggregate(rows: list[dict]) -> dict[str, dict]:
    groups: dict[str, list[dict]] = {}
    for r in rows:
        groups.setdefault(category(r["Name"]), []).append(r)
    out = {}
    for key, group in groups.items():
        n = len(group)
        out[key] = {
            "reqs": sum(int(r["Request Count"]) for r in group),
            "fails": sum(int(r["Failure Count"]) for r in group),
            "avg": sum(float(r["Average Response Time"]) for r in group) / n,
            "p95": max(float(r["95%"]) for r in group),
            "max": max(float(r["Max Response Time"]) for r in group),
        }
    return out


def main() -> None:
    labels = ["BASELINE", "TUNED"]
    data = [aggregate(load(p)) for p in sys.argv[1:3]]
    if len(sys.argv) > 3:
        labels = sys.argv[3:3 + len(data)]

    keys = sorted(set().union(*[set(d) for d in data]))
    header = f"{'category':<16}" + "".join(
        f"{l + ' reqs':>12}{l + ' avg':>10}{l + ' p95':>10}{l + ' fail':>10}"
        for l in labels
    )
    print(header)
    print("-" * len(header))
    for k in keys:
        line = f"{k:<16}"
        for d in data:
            v = d.get(k)
            if v is None:
                line += f"{'-':>12}{'-':>10}{'-':>10}{'-':>10}"
            else:
                line += f"{v['reqs']:>12}{v['avg']:>10.0f}{v['p95']:>10.0f}{v['fails']:>10}"
        print(line)


if __name__ == "__main__":
    main()
