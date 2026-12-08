"""Wrapper that runs locust with gevent monkey-patching applied FIRST.

Importing `locust` directly on this machine raises RecursionError because
gevent's hub must patch the stdlib (socket, ssl, select) before locust builds
its networking stack.  So the patch has to happen before `import locust`.

Usage (from repo root, backend already running on 127.0.0.1:8000):

    # web UI
    python loadtest/run_locust.py

    # headless benchmark -> loadtest/results/
    python loadtest/run_locust.py --headless -u 40 -t 60s \
        --csv loadtest/results/baseline --html loadtest/results/baseline.html
"""

from __future__ import annotations

import sys
from pathlib import Path

# MUST be first: patch stdlib before anything imports socket/ssl/select.
from gevent import monkey

monkey.patch_all()

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "loadtest"))


def main() -> None:
    from locust.main import main as locust_main

    # Default target/locustfile; CLI args pass through unchanged.
    # NOTE: locust has no positional locustfile argument (only -f/--locustfile),
    # so the file must be passed explicitly.
    argv = sys.argv[1:]
    if "--host" not in argv and "-H" not in argv:
        argv = ["--host", "http://127.0.0.1:8000", *argv]
    if not any(a in ("-f", "--locustfile") or a.startswith("--locustfile=") for a in argv):
        argv = ["-f", str(ROOT / "loadtest" / "locustfile.py"), *argv]
    sys.argv = ["locust", *argv]
    locust_main()


if __name__ == "__main__":
    main()
