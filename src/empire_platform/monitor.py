"""Daily cutover check against the rollback criteria.

Runs as ``platform_monitor``, which reads only identifiers, counts, versions,
timestamps, and decision codes. Each run compares a snapshot with the last
one and reports every check as ``ok``, ``warn``, or ``breach``:

- tasks lost: a workspace has fewer tasks than before, beyond its deletions
- duplicate task numbers within a workspace
- outbox backlog: oldest unpublished event older than 15 min (warn) / 60 min (breach)
- outbox retries: an unpublished event retried 3 times or more
- graph lag: events published more than 60 min ago that the graph never applied
- write switch off (warn: the cutover is paused)
- Tasks API down: warn at once, breach after 30 min
- workspace mismatches in authorization decisions (warn; RLS still holds)
- cell executions still running: after 15 min (warn) / 24 h (breach); the
  cell's finish call was lost, see docs/runbooks/cell-executions-and-tokens.md
- automation tokens in the token directory expiring within 7 days (warn) or
  expired (breach); only the ``exp`` and ``iat`` claims are read
- identity cutover gate (owner decision 2026-12-18): consecutive whole UTC days
  of identity shadow comparisons with matches and no mismatch, identity error
  (non-200, timeout, unreachable, invalid answer), failed counter write,
  unclean tasks-api restart (more ``started`` than ``stopped``) or recorded
  auth incident, from ``platform.identity_shadow_daily``; reported as
  unknown (the other checks still run) while migration 0013 is missing. A failure yesterday or today warns
  (the count restarts); reaching 14 days warns once (the owner decides step 2)

Exit code 0 when all checks pass, 1 for a warning, 2 for a breach.

    empire-monitor [--api http://127.0.0.1:3601] [--tokens DIR] [--json]
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import psycopg
from psycopg.rows import DictRow, dict_row

from empire_platform.devdb import AnyCluster, default_cluster

REPO_ROOT = Path(__file__).resolve().parents[2]
STATE_DIR = REPO_ROOT / ".runtime" / "monitor"
OUTBOX_WARN = timedelta(minutes=15)
OUTBOX_BREACH = timedelta(minutes=60)
GRAPH_LAG = timedelta(minutes=60)
API_DOWN_BREACH = timedelta(minutes=30)
RETRY_WARN = 3
CELL_RUNNING_WARN = timedelta(minutes=15)
CELL_RUNNING_BREACH = timedelta(hours=24)
TOKEN_WARN = timedelta(days=7)
# Tokens minted for at most a day (owner-token is one hour) expire by design and are skipped.
SHORT_LIVED = timedelta(days=1)
MAX_EXP = 253402300799  # 9999-12-31T23:59:59Z; anything later is not a real expiry
TOKEN_DIR = Path(
    os.environ.get(
        "EMPIRE_TOKENS_DIR", Path.home() / ".config" / "empire-platform" / "tokens"
    )
)
LEVELS = {"ok": 0, "warn": 1, "breach": 2}
IDENTITY_GATE_DAYS = 14
# Outcomes that restart the identity gate; 'dropped' (tasks-api queue full) is shown, not counted.
IDENTITY_GATE_FAILURES = (
    "mismatch",
    "shadow_error",
    "unreachable",
    "invalid_response",
    "error",
    "incident",
    "write_failed",
)


@dataclass
class Finding:
    check: str
    level: str
    detail: str
    workspace: str | None = None


def snapshot(cluster: AnyCluster, dbname: str = "empire") -> dict[str, Any]:
    with cluster.connect("platform_monitor", dbname) as conn:
        conn.row_factory = dict_row
        workspaces = {
            str(row["id"]): {
                "slug": row["slug"],
                "tasks": 0,
                "distinct_numbers": 0,
                "deleted_events": 0,
            }
            for row in conn.execute("SELECT id, slug FROM platform.workspaces")
        }
        for row in conn.execute(
            "SELECT workspace_id, count(*) AS tasks, count(DISTINCT legacy_id) AS numbers,"
            " count(*) FILTER (WHERE archived_at IS NULL) AS active FROM tasks.tasks GROUP BY workspace_id"
        ):
            workspaces.setdefault(
                str(row["workspace_id"]), {"slug": None, "deleted_events": 0}
            ).update(
                tasks=row["tasks"],
                distinct_numbers=row["numbers"],
                active=row["active"],
            )
        for row in conn.execute(
            "SELECT workspace_id, count(*) AS n FROM tasks.outbox"
            " WHERE type = 'tasks.task.deleted' GROUP BY workspace_id"
        ):
            workspaces[str(row["workspace_id"])]["deleted_events"] = row["n"]
        outbox = conn.execute(
            "SELECT count(*) AS pending, min(occurred_at) AS oldest, coalesce(max(attempts), 0) AS max_attempts"
            " FROM tasks.outbox WHERE published_at IS NULL"
        ).fetchone()
        # Every single-row read below is an aggregate without GROUP BY (or has no
        # FROM), which always yields exactly one row; `writes` may be missing.
        assert outbox is not None
        lagging = cast(
            DictRow,
            conn.execute(
                "SELECT count(*) AS n FROM tasks.outbox o WHERE o.published_at < now() - %s::interval"
                " AND NOT EXISTS (SELECT 1 FROM graph.inbox i WHERE i.consumer = 'graph' AND i.event_id = o.id)",
                (f"{int(GRAPH_LAG.total_seconds())} seconds",),
            ).fetchone(),
        )["n"]
        writes = conn.execute(
            "SELECT value FROM tasks.settings WHERE key = 'writes_enabled'"
        ).fetchone()
        mismatches = cast(
            DictRow,
            conn.execute(
                "SELECT count(*) AS n FROM platform.authorization_decisions"
                " WHERE reason = 'workspace_mismatch' AND decided_at > now() - interval '1 day'"
            ).fetchone(),
        )["n"]
        cells = {
            row["service"]: {
                "running_warn": row["warn"],
                "running_breach": row["breach"],
            }
            for row in conn.execute(
                "SELECT b.service, count(*) FILTER (WHERE e.started_at < now() - %s::interval) AS warn,"
                " count(*) FILTER (WHERE e.started_at < now() - %s::interval) AS breach"
                " FROM platform.cell_executions b JOIN platform.executions e ON e.id = b.execution_id"
                " WHERE e.status = 'running' GROUP BY b.service",
                (
                    f"{int(CELL_RUNNING_WARN.total_seconds())} seconds",
                    f"{int(CELL_RUNNING_BREACH.total_seconds())} seconds",
                ),
            )
        }
        # None: the table is missing (migration 0013 not applied) or not readable; the gate is
        # then unknown and every other check still runs (the savepoint keeps the transaction).
        shadow: dict[str, dict[str, int]] | None = {}
        try:
            with conn.transaction():
                rows = conn.execute(
                    "SELECT day, outcome, n FROM platform.identity_shadow_daily"
                    " WHERE day >= (now() AT TIME ZONE 'UTC')::date - %s ORDER BY day",
                    (IDENTITY_GATE_DAYS + 2,),
                ).fetchall()
        except (psycopg.errors.UndefinedTable, psycopg.errors.InsufficientPrivilege):
            shadow = None
        else:
            found: dict[str, dict[str, int]] = {}
            for row in rows:
                found.setdefault(row["day"].isoformat(), {})[row["outcome"]] = row["n"]
            shadow = found
        now = cast(DictRow, conn.execute("SELECT now() AS now").fetchone())["now"]
    return {
        "taken_at": now.isoformat(),
        "workspaces": workspaces,
        "outbox": {
            "pending": outbox["pending"],
            "max_attempts": outbox["max_attempts"],
            "oldest_age_seconds": int((now - outbox["oldest"]).total_seconds())
            if outbox["oldest"]
            else 0,
            "graph_lagging": lagging,
        },
        "writes_enabled": bool(writes and writes["value"] == "true"),
        "workspace_mismatch_denials_24h": mismatches,
        "cell_executions": cells,
        "identity_shadow_daily": shadow,
    }


def unclean_restarts(counts: dict[str, int]) -> int:
    """Processes that started that day without a clean stop: their unflushed counts may be lost."""
    return max(0, counts.get("started", 0) - counts.get("stopped", 0))


# tasks-api retries a failing count write at most an hour apart (identity_shadow.MAX_RETRY_SECONDS), so
# a day's last counts can land up to an hour after midnight UTC: until then the day is not over.
IDENTITY_GATE_SETTLE = timedelta(minutes=65)


def identity_gate(
    daily: dict[str, dict[str, int]] | None, today: date
) -> dict[str, Any] | None:
    """How far the identity cutover gate has got, or None when no shadow outcome was recorded.

    ``daily`` None (the table is missing) gives an ``unknown`` gate that never passes.

    Counts whole UTC days back from yesterday while a day has matches and none of
    ``IDENTITY_GATE_FAILURES``; a day without comparisons stops the count (no evidence).
    """
    if daily is None:
        return {
            "status": "unknown",
            "days": 0,
            "required": IDENTITY_GATE_DAYS,
            "passed": False,
            "last_failure_day": None,
            "clean_through": None,
            "reason": "table platform.identity_shadow_daily missing or not readable (migration 0013)",
        }
    if not daily:
        return None

    def failures(day: date) -> int:
        counts = daily.get(day.isoformat(), {})
        return sum(
            counts.get(outcome, 0) for outcome in IDENTITY_GATE_FAILURES
        ) + unclean_restarts(counts)

    days = 0
    day = today - timedelta(days=1)
    while days < IDENTITY_GATE_DAYS:
        if failures(day) or not daily.get(day.isoformat(), {}).get("match"):
            break
        days += 1
        day -= timedelta(days=1)
    failed_days = sorted(d for d in daily if failures(date.fromisoformat(d)))
    if any(d >= today.isoformat() for d in failed_days):
        days, last_day = 0, today + timedelta(days=IDENTITY_GATE_DAYS)
    else:
        last_day = today + timedelta(days=IDENTITY_GATE_DAYS - days - 1)
    return {
        "status": "passed" if days >= IDENTITY_GATE_DAYS else "counting",
        "days": days,
        "required": IDENTITY_GATE_DAYS,
        "passed": days >= IDENTITY_GATE_DAYS,
        "last_failure_day": failed_days[-1] if failed_days else None,
        # the last day that must stay clean; the gate passes when that day is over
        "clean_through": (today - timedelta(days=1)).isoformat()
        if days >= IDENTITY_GATE_DAYS
        else last_day.isoformat(),
    }


def token_expiries(directory: Path | None) -> dict[str, int | None]:
    """The ``exp`` claim of each long-lived ``*.jwt`` file, ``None`` when unreadable.

    The signature is not checked and no other claim leaves this function; the
    token itself is never logged or returned.
    """
    if directory is None or not directory.is_dir():
        return {}
    expiries: dict[str, int | None] = {}
    for path in sorted(directory.glob("*.jwt")):
        try:
            part = path.read_text(encoding="utf-8").strip().split(".")[1]
            claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
            exp, iat = int(claims["exp"]), int(claims.get("iat") or 0)
            if not 0 < exp <= MAX_EXP:
                raise ValueError("exp out of range")
        except (OSError, IndexError, KeyError, TypeError, ValueError, OverflowError):
            expiries[path.stem] = None
            continue
        if iat and exp - iat <= SHORT_LIVED.total_seconds():
            continue
        expiries[path.stem] = exp
    return expiries


def probe(api: str | None, timeout: float = 5.0) -> bool | None:
    if not api:
        return None
    try:
        # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected -- health probe of the operator-configured platform API URL (CLI/env), not request input
        with urllib.request.urlopen(
            f"{api.rstrip('/')}/health", timeout=timeout
        ) as response:
            return response.status == 200
    except (urllib.error.URLError, OSError):
        return False


def evaluate(
    current: dict[str, Any],
    previous: dict[str, Any] | None,
    api_up: bool | None,
    api_down_since: str | None,
    now: datetime,
) -> tuple[list[Finding], str | None]:
    findings: list[Finding] = []
    for workspace, stats in current["workspaces"].items():
        if stats.get("tasks", 0) != stats.get("distinct_numbers", 0):
            findings.append(
                Finding(
                    "duplicate_task_numbers",
                    "breach",
                    f"{stats['tasks']} tasks but {stats['distinct_numbers']} numbers",
                    workspace,
                )
            )
        before = (previous or {}).get("workspaces", {}).get(workspace)
        if before:
            allowed = stats.get("deleted_events", 0) - before.get("deleted_events", 0)
            if stats.get("tasks", 0) < before.get("tasks", 0) - allowed:
                findings.append(
                    Finding(
                        "tasks_lost",
                        "breach",
                        f"{before['tasks']} -> {stats['tasks']} tasks with {allowed} deletions",
                        workspace,
                    )
                )
    findings.extend(
        Finding(
            "workspace_missing",
            "breach",
            "workspace present in the last run is gone",
            workspace,
        )
        for workspace in (previous or {}).get("workspaces", {})
        if workspace not in current["workspaces"]
    )

    age = timedelta(seconds=current["outbox"]["oldest_age_seconds"])
    if age > OUTBOX_BREACH:
        findings.append(
            Finding(
                "outbox_backlog", "breach", f"oldest unpublished event is {age} old"
            )
        )
    elif age > OUTBOX_WARN:
        findings.append(
            Finding("outbox_backlog", "warn", f"oldest unpublished event is {age} old")
        )
    if current["outbox"]["max_attempts"] >= RETRY_WARN:
        findings.append(
            Finding(
                "outbox_retries",
                "warn",
                f"an unpublished event was retried {current['outbox']['max_attempts']} times",
            )
        )
    if current["outbox"]["graph_lagging"]:
        findings.append(
            Finding(
                "graph_lag",
                "warn",
                f"{current['outbox']['graph_lagging']} published events not applied by the graph",
            )
        )
    if not current["writes_enabled"]:
        findings.append(
            Finding("writes_disabled", "warn", "Tasks API write switch is off")
        )
    if current["workspace_mismatch_denials_24h"]:
        findings.append(
            Finding(
                "workspace_mismatch_attempts",
                "warn",
                f"{current['workspace_mismatch_denials_24h']} cross-workspace attempts denied in 24 h",
            )
        )

    for service, counts in sorted(current.get("cell_executions", {}).items()):
        if counts.get("running_breach"):
            findings.append(
                Finding(
                    "cell_executions_stuck",
                    "breach",
                    f"{counts['running_breach']} {service} executions running over 24 h",
                )
            )
        elif counts.get("running_warn"):
            findings.append(
                Finding(
                    "cell_executions_stuck",
                    "warn",
                    f"{counts['running_warn']} {service} executions running over 15 min",
                )
            )

    for name, exp in sorted(current.get("tokens", {}).items()):
        if exp is None:
            findings.append(
                Finding(
                    "token_unreadable",
                    "warn",
                    f"token file {name} has no readable exp claim",
                )
            )
            continue
        left = datetime.fromtimestamp(exp, UTC) - now
        if left <= timedelta(0):
            findings.append(
                Finding(
                    "token_expired",
                    "breach",
                    f"token {name} expired {-left} ago; rotate it",
                )
            )
        elif left <= TOKEN_WARN:
            findings.append(
                Finding(
                    "token_expiring",
                    "warn",
                    f"token {name} expires in {left}; rotate it",
                )
            )

    daily = current.get("identity_shadow_daily") or {}
    for day in sorted({now.date() - timedelta(days=1), now.date()}):
        counts = daily.get(day.isoformat(), {})
        decided = counts.get("mismatch", 0)
        errors = sum(
            counts.get(o, 0)
            for o in ("shadow_error", "unreachable", "invalid_response", "error")
        )
        incidents = counts.get("incident", 0)
        lost = counts.get("write_failed", 0)
        restarts = unclean_restarts(counts)
        if decided or errors or incidents or lost or restarts:
            findings.append(
                Finding(
                    "identity_gate_reset",
                    "warn",
                    f"{day}: {decided} decision mismatches, {errors} identity errors,"
                    f" {incidents} recorded incidents, {lost} failed counter writes,"
                    f" {restarts} unclean restarts;"
                    f" the {IDENTITY_GATE_DAYS}-day count restarts",
                )
            )

    down_since = None
    if api_up is False:
        down_since = api_down_since or now.isoformat()
        down_for = now - datetime.fromisoformat(down_since)
        level = "breach" if down_for > API_DOWN_BREACH else "warn"
        findings.append(
            Finding("api_down", level, f"Tasks API health check failing for {down_for}")
        )
    return findings, down_since


def run(
    cluster: AnyCluster,
    api: str | None,
    state_dir: Path = STATE_DIR,
    tokens_dir: Path | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    state_dir.mkdir(parents=True, exist_ok=True)
    state_path = state_dir / "state.json"
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    current = snapshot(cluster)
    current["tokens"] = token_expiries(tokens_dir)
    now = now or datetime.now(UTC)
    findings, down_since = evaluate(
        current, state.get("snapshot"), probe(api), state.get("api_down_since"), now
    )
    gate = identity_gate(
        current.get("identity_shadow_daily", {}), (now - IDENTITY_GATE_SETTLE).date()
    )
    announced = bool(state.get("identity_gate_announced"))
    if gate and gate["passed"] and not announced:
        findings.append(
            Finding(
                "identity_gate_passed",
                "warn",
                f"{gate['days']} clean shadow days through {gate['clean_through']}:"
                " the owner decides step 2 (decide at identity, one cell at a time)",
            )
        )
    announced = bool(gate and gate["passed"])
    level = max((f.level for f in findings), key=LEVELS.__getitem__, default="ok")
    report = {
        "level": level,
        "checked_at": now.isoformat(timespec="seconds"),
        "api_checked": api is not None,
        "findings": [asdict(f) for f in findings],
        "identity_gate": gate,
        "snapshot": current,
    }
    state_path.write_text(
        json.dumps(
            {
                "snapshot": current,
                "api_down_since": down_since,
                "identity_gate_announced": announced,
            },
            indent=2,
        )
    )
    (state_dir / "latest.json").write_text(json.dumps(report, indent=2))
    return report


def gate_line(gate: dict[str, Any]) -> str:
    if gate.get("status") == "unknown":
        return f"identity gate: unknown ({gate['reason']})"
    if gate["passed"]:
        return f"identity gate: PASS ({gate['days']} clean days through {gate['clean_through']})"
    return (
        f"identity gate: {gate['days']}/{gate['required']} clean days;"
        f" passes after {gate['clean_through']} if no mismatch or identity error"
    )


def alert_text(report: dict[str, Any]) -> tuple[str, str]:
    """(title, message) for the owner notification of a warn or breach report."""
    title = {
        "warn": "Tasks platform: warning",
        "breach": "Tasks platform: rollback signal",
    }[report["level"]]
    lines = [f"checked {report['checked_at']}"]
    if report.get("identity_gate"):
        lines.append(gate_line(report["identity_gate"]))
    for finding in report["findings"]:
        where = f" [{finding['workspace']}]" if finding.get("workspace") else ""
        lines.append(
            f"- {finding['level']} {finding['check']}{where}: {finding['detail']}"
        )
    if report["level"] == "breach":
        lines.append(
            "Runbook: docs/runbooks/tasks-cutover-and-rollback.md (the owner decides)"
        )
    return title, "\n".join(lines)[:7900]


def notify(report: dict[str, Any], api: str, token: str, timeout: float = 15.0) -> str:
    """Queue the report in the notifications cell; its dispatcher delivers it (once per day and level)."""
    title, text = alert_text(report)
    body = {
        "title": title,
        "message": text,
        "notification_type": "platform_check",
        "severity": "critical" if report["level"] == "breach" else "warning",
        "dedupe_key": f"platform-check:{report['checked_at'][:10]}:{report['level']}",
    }
    request = urllib.request.Request(
        f"{api.rstrip('/')}/v1/notifications",
        method="POST",
        data=json.dumps(body).encode(),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "X-Empire-Channel": "workflow",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return str(json.loads(response.read() or b"{}").get("outcome", "queued"))
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"notifications API {error.code}") from None
    except (urllib.error.URLError, OSError, ValueError) as error:
        raise RuntimeError(
            f"notifications API unreachable ({type(error).__name__})"
        ) from None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="empire-monitor", description=__doc__.splitlines()[0]
    )
    parser.add_argument("--api", help="Tasks API base URL to health-check")
    parser.add_argument(
        "--tokens",
        type=Path,
        default=TOKEN_DIR,
        help="automation token directory to check for expiry (default: %(default)s)",
    )
    parser.add_argument("--json", action="store_true")
    parser.add_argument(
        "--notify",
        action="store_true",
        help="queue a warn/breach report for the owner in the notifications cell "
        "(EMPIRE_NOTIFICATIONS_API + the platform-monitor token)",
    )
    args = parser.parse_args(argv)
    report = run(default_cluster(), args.api, tokens_dir=args.tokens)
    if args.notify and report["level"] != "ok":
        api = os.environ.get("EMPIRE_NOTIFICATIONS_API", "").strip()
        token_file = args.tokens / "platform-monitor.jwt"
        if not api or not token_file.is_file():
            print(
                "notify skipped: set EMPIRE_NOTIFICATIONS_API and provision the platform-monitor token",
                file=sys.stderr,
            )
        else:
            try:
                print(
                    f"notification {notify(report, api, token_file.read_text(encoding='utf-8').strip())}"
                )
            except RuntimeError as error:
                print(f"notify failed: {error}", file=sys.stderr)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"tasks platform check: {report['level']}")
        if report.get("identity_gate"):
            print(f"  {gate_line(report['identity_gate'])}")
        for finding in report["findings"]:
            where = f" [{finding['workspace']}]" if finding["workspace"] else ""
            print(
                f"  {finding['level']:6} {finding['check']}{where}: {finding['detail']}"
            )
    return LEVELS[report["level"]]


if __name__ == "__main__":
    sys.exit(main())
