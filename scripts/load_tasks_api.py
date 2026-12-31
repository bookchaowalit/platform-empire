"""Load and short soak of the Tasks API on this machine, never a live service.

    uv run python scripts/load_tasks_api.py [--users 20] [--seconds 120]

It builds its own throwaway PostgreSQL (Unix socket only) and serves the API on
127.0.0.1, so it cannot reach a hosted database. Locust drives it (run through
``uvx``, so it is not a dependency of the service). The run fails when a limit
below is passed or the rows do not match what the callers were told.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))

import uvicorn  # noqa: E402
from conftest import create_workspace, local_test_cluster  # noqa: E402

from empire_platform.devdb import bootstrap, migrate  # noqa: E402
from empire_platform.devtoken import key_pair, mint  # noqa: E402
from empire_platform.permissions import TASKS_OWNER  # noqa: E402

LOCUST = "locust==2.49.0"
# The limits, in milliseconds at the 95th percentile. A new connection is opened
# for every request, as in production.
P95_MS = {"read": 500, "write": 1000}
MIN_PER_SECOND = 20
START_SECONDS = 30
ISSUER = "empire-load"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_until_started(
    server: uvicorn.Server, thread: threading.Thread, seconds: float = START_SECONDS
) -> None:
    """End the run when the server stops early (its port was taken) or hangs."""
    deadline = time.monotonic() + seconds
    while not server.started:
        if not thread.is_alive():
            raise SystemExit("LOAD FAILED: the API server stopped while starting")
        if time.monotonic() >= deadline:
            server.should_exit = True
            raise SystemExit(f"LOAD FAILED: the API did not start in {seconds} s")
        time.sleep(0.05)


def main() -> int:
    parser = argparse.ArgumentParser(description="Load and soak the Tasks API locally.")
    parser.add_argument("--users", type=int, default=20)
    parser.add_argument("--seconds", type=int, default=120)
    args = parser.parse_args()

    from tasks_api.app import create_app
    from tasks_api.auth import TokenVerifier

    uvx = shutil.which("uvx") or str(Path.home() / ".local/bin/uvx")
    with tempfile.TemporaryDirectory() as tmp, local_test_cluster() as cluster:
        bootstrap(cluster)
        migrate(cluster)
        with cluster.connect("platform_api") as conn:
            workspace = create_workspace(conn, "load", list(TASKS_OWNER))
            conn.commit()
        signer, verifier = key_pair(Path(tmp) / "keys")
        bearer = mint(
            signer, sub=workspace.owner, ws=workspace.id, issuer=ISSUER, ttl=900
        )
        app = create_app(
            lambda: cluster.connect("tasks_api"), TokenVerifier(verifier, ISSUER)
        )
        port = free_port()
        server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=port, log_level="critical")
        )
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        wait_until_started(server, thread)
        out, tally = Path(tmp) / "stats", Path(tmp) / "tally.json"
        command = [uvx, "--from", LOCUST, "locust", "--headless", "--only-summary"]
        command += ["-f", str(ROOT / "scripts" / "load_tasks_api_users.py")]
        command += ["-u", str(args.users), "-r", str(args.users)]
        command += ["-t", f"{args.seconds}s", "-s", "30", "--csv", str(out)]
        command += ["--host", f"http://127.0.0.1:{port}"]
        try:
            run = subprocess.run(
                command,
                env={**os.environ, "LOAD_BEARER": bearer, "LOAD_TALLY": str(tally)},
                capture_output=True,
                text=True,
            )
        finally:
            server.should_exit = True
            thread.join(30)
        with open(f"{out}_stats.csv", newline="") as handle:
            stats = {row["Name"]: row for row in csv.DictReader(handle)}
        told = json.loads(tally.read_text())
        with cluster.connect("postgres") as admin:
            rows = admin.execute(
                "SELECT count(*), count(DISTINCT legacy_id),"
                " count(*) FILTER (WHERE status = 'done')"
                " FROM tasks.tasks WHERE title LIKE 'load %'"
            ).fetchone()
            left = admin.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE usename = 'tasks_api'"
            ).fetchone()
        assert rows is not None
        assert left is not None

    total = stats.pop("Aggregated")
    summary = {
        "users": args.users,
        "seconds": args.seconds,
        "cpus": os.cpu_count(),
        "requests": int(total["Request Count"]),
        "failures": int(total["Failure Count"]),
        "per_second": round(float(total["Requests/s"]), 1),
        "p95_ms": {name: int(row["95%"]) for name, row in sorted(stats.items())},
        "created": told["created"],
        "completed": told["completed"],
        "rows": rows[0],
        "connections_left": left[0],
    }
    print(json.dumps(summary))
    problems = []
    if run.returncode or summary["failures"]:
        problems.append(f"failed requests:\n{run.stderr[-3000:]}")
    if summary["per_second"] < MIN_PER_SECOND:
        problems.append(f"only {summary['per_second']} requests a second")
    for name, p95 in summary["p95_ms"].items():
        limit = P95_MS[name.split()[0]]
        if p95 >= limit:
            problems.append(f"{name}: p95 {p95} ms, limit {limit} ms")
    if not told["created"] or rows[:2] != (told["created"], told["created"]):
        problems.append(f"told {told['created']} created, found {rows[:2]}")
    if not told["completed"] or rows[2] != told["completed"]:
        problems.append(f"told {told['completed']} completed, found {rows[2]}")
    if left[0]:
        problems.append(f"{left[0]} database connections left open")
    for problem in problems:
        print(f"LOAD FAILED: {problem}", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
