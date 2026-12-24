"""Identity cutover gate: shadow outcomes counted per day, read by the daily check."""

from __future__ import annotations

import itertools
import logging
from collections import Counter
from datetime import UTC, date, datetime, timedelta

import httpx
import psycopg
import pytest
from platform_api.identity_shadow import IdentityShadow, record_outcome

from empire_platform.monitor import evaluate, gate_line, identity_gate, run, snapshot

TODAY = date(2026, 12, 18)


def days(start: date, count: int, **counts: int) -> dict[str, dict[str, int]]:
    return {(start + timedelta(days=i)).isoformat(): dict(counts) for i in range(count)}


def superuser(cluster, query, params=()):
    with cluster.connect("postgres") as conn:
        result = conn.execute(query, params)
        rows = result.fetchall() if result.description else None
        conn.commit()
        return rows


@pytest.fixture
def clean_counts(cluster):
    superuser(cluster, "DELETE FROM platform.identity_shadow_daily")
    yield
    superuser(cluster, "DELETE FROM platform.identity_shadow_daily")


def test_gate_counts_clean_days_back_from_yesterday():
    daily = days(TODAY - timedelta(days=5), 5, match=600)
    gate = identity_gate(daily, TODAY)
    assert gate == {
        "status": "counting",
        "days": 5,
        "required": 14,
        "passed": False,
        "last_failure_day": None,
        "clean_through": "2026-12-26",
    }


def test_gate_restarts_after_a_failure_and_needs_traffic():
    daily = days(TODAY - timedelta(days=20), 20, match=600)
    daily["2026-12-12"]["shadow_error"] = 1
    assert identity_gate(daily, TODAY)["days"] == 5
    assert identity_gate(daily, TODAY)["last_failure_day"] == "2026-12-12"
    del daily["2026-12-15"]  # no comparisons that day: no evidence
    assert identity_gate(daily, TODAY)["days"] == 2
    for outcome in (
        "mismatch",
        "unreachable",
        "invalid_response",
        "error",
        "incident",
        "write_failed",
    ):
        broken = days(TODAY - timedelta(days=3), 3, match=600)
        broken["2026-12-17"][outcome] = 1
        assert identity_gate(broken, TODAY)["days"] == 0
    dropped = days(TODAY - timedelta(days=3), 3, match=600, dropped=4)
    assert identity_gate(dropped, TODAY)["days"] == 3
    assert identity_gate({}, TODAY) is None


def test_gate_passes_after_fourteen_clean_days_and_a_failure_today_restarts_it():
    daily = days(TODAY - timedelta(days=14), 14, match=600)
    gate = identity_gate(daily, TODAY)
    assert gate["passed"] is True
    assert gate["clean_through"] == "2026-12-17"
    daily[TODAY.isoformat()] = {"match": 10, "unreachable": 1}
    gate = identity_gate(daily, TODAY)
    assert (gate["days"], gate["passed"], gate["clean_through"]) == (
        0,
        False,
        "2027-01-01",
    )


def test_failures_yesterday_or_today_warn():
    now = datetime(2026, 12, 18, 2, 17, tzinfo=UTC)
    snap = {
        "workspaces": {},
        "outbox": {"oldest_age_seconds": 0, "max_attempts": 0, "graph_lagging": 0},
        "writes_enabled": True,
        "workspace_mismatch_denials_24h": 0,
        "cell_executions": {},
        "identity_shadow_daily": {
            "2026-12-16": {"match": 500, "mismatch": 3},
            "2026-12-17": {"match": 500, "shadow_error": 2, "unreachable": 1},
            "2026-12-18": {"match": 20},
        },
    }
    findings = evaluate(snap, None, None, None, now)[0]
    assert [(f.check, f.level) for f in findings] == [("identity_gate_reset", "warn")]
    assert "2026-12-17: 0 decision mismatches, 3 identity errors" in findings[0].detail


def add(conn, day, outcome, n):
    conn.execute(
        "SELECT platform.add_identity_shadow_counts(%s, %s, %s)", (day, outcome, n)
    )


def test_only_tasks_api_counts_and_only_the_monitor_reads(cluster, clean_counts):
    today = datetime.now(UTC).date()
    with cluster.connect("tasks_api") as conn:
        add(conn, today, "match", 2)
        add(conn, today - timedelta(days=1), "match", 5)
        add(conn, today, "shadow_error", 1)
        conn.commit()
        for query, params, error in (
            (
                "SELECT * FROM platform.identity_shadow_daily",
                (),
                "InsufficientPrivilege",
            ),
            (
                "SELECT platform.record_identity_shadow('match')",
                (),
                "InsufficientPrivilege",
            ),
        ):
            with pytest.raises(getattr(psycopg.errors, error)):
                conn.execute(query, params)
            conn.rollback()
        for day, outcome, n in (
            (today, "forged", 1),
            (today, "incident", 1),  # operator only
            (today, "match", 0),
            (today + timedelta(days=1), "match", 1),
            (today - timedelta(days=8), "match", 1),
        ):
            with pytest.raises(psycopg.errors.CheckViolation):
                add(conn, day, outcome, n)
            conn.rollback()
    for role in ("platform_api", "identity_api", "platform_monitor"):
        with cluster.connect(role) as conn:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                add(conn, today, "match", 1)
            conn.rollback()
    with cluster.connect("platform_monitor") as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("UPDATE platform.identity_shadow_daily SET n = 0")
        conn.rollback()
    with cluster.connect("empire_migrator") as conn:  # the operator's incident marker
        conn.execute("SELECT platform.record_identity_shadow('incident')")
        conn.commit()
    assert snapshot(cluster)["identity_shadow_daily"] == {
        (today - timedelta(days=1)).isoformat(): {"match": 5},
        today.isoformat(): {"match": 2, "shadow_error": 1, "incident": 1},
    }


def test_mirror_counts_every_outcome(cluster, clean_counts):
    answers = iter(
        [
            httpx.Response(200, json={"decision": "allow", "reason": "allowed"}),
            httpx.Response(200, json={"decision": "deny", "reason": "no_permission"}),
            httpx.Response(503, json={}),
            httpx.ReadTimeout("slow"),
            httpx.Response(200, text="not json"),
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    mirror = IdentityShadow(
        "https://identity.test/v1/authz/decide",
        httpx.Client(transport=httpx.MockTransport(handler)),
        start=False,
        record=record_outcome(lambda: cluster.connect("tasks_api")),
    )
    for _ in range(5):
        mirror({"action": "a.b:read"}, "Bearer t", None, "allow", "allowed")
    today = datetime.now(UTC).date().isoformat()
    assert snapshot(cluster)["identity_shadow_daily"][today] == {
        "match": 1,
        "mismatch": 1,
        "shadow_error": 1,
        "unreachable": 1,
        "invalid_response": 1,
    }


def ok_mirror(**kwargs):
    return IdentityShadow(
        "https://identity.test/v1/authz/decide",
        httpx.Client(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(
                    200, json={"decision": "allow", "reason": "allowed"}
                )
            )
        ),
        **kwargs,
    )


def test_a_full_queue_never_writes_on_the_request_thread():
    import threading

    release = threading.Event()
    writes = []

    def handler(request: httpx.Request) -> httpx.Response:
        release.wait(5)
        return httpx.Response(200, json={"decision": "allow", "reason": "allowed"})

    def writer(counts):
        writes.append((threading.current_thread().name, dict(counts)))

    shadow = IdentityShadow(
        "https://identity.test/v1/authz/decide",
        httpx.Client(transport=httpx.MockTransport(handler)),
        queue_size=2,
        record=writer,
    )
    for _ in range(10):
        shadow({"action": "a.b:read"}, "Bearer t", None, "allow", "allowed")
    assert shadow.dropped >= 7
    assert writes == []  # dropping only counted in memory
    release.set()
    shadow._queue.join()
    assert writes
    assert {name for name, _ in writes} == {"identity-shadow"}
    totals = Counter()
    for _, counts in writes:
        totals.update({outcome: n for (_, outcome), n in counts.items()})
    assert totals["dropped"] == shadow.dropped
    assert totals["match"] == 10 - shadow.dropped
    assert totals["started"] == 1


def test_idle_worker_retries_a_failed_write(monkeypatch):
    """A failed last batch (holding a mismatch) is written without waiting for new requests."""
    import threading

    from platform_api import identity_shadow

    monkeypatch.setattr(identity_shadow, "FLUSH_SECONDS", 0.05)
    written = threading.Event()
    attempts = []

    def writer(counts):
        attempts.append(dict(counts))
        if len(attempts) == 1:
            raise psycopg.OperationalError("database down")
        written.set()

    shadow = IdentityShadow(
        "https://identity.test/v1/authz/decide",
        httpx.Client(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(
                    200, json={"decision": "deny", "reason": "no_permission"}
                )
            )
        ),
        record=writer,
    )
    shadow({"action": "a.b:read"}, "Bearer t", None, "allow", "allowed")
    assert written.wait(5)  # no second request: the idle timer retried
    today = datetime.now(UTC).date()
    assert attempts[-1][(today, "mismatch")] == 1
    assert attempts[-1][(today, "write_failed")] == 1
    assert attempts[-1][(today, "started")] == 1


def test_clean_exit_writes_stopped_only_with_the_final_flush():
    writes = []
    shadow = ok_mirror(start=False, record=lambda counts: writes.append(dict(counts)))
    shadow.count("started")
    shadow({"action": "a.b:read"}, "Bearer t", None, "allow", "allowed")
    assert shadow.close() is True
    today = datetime.now(UTC).date()
    assert writes[-1] == {(today, "stopped"): 1}

    def broken(counts):
        raise psycopg.OperationalError("database down")

    failing = ok_mirror(start=False, record=broken)
    assert failing.close() is False  # 'stopped' never reaches the table


def test_an_unclean_restart_is_not_a_clean_day():
    today = TODAY
    clean = days(today - timedelta(days=3), 3, match=600)
    clean["2026-12-16"].update(started=1, stopped=1)  # a deploy: graceful
    assert identity_gate(clean, today)["days"] == 3
    crashed = days(today - timedelta(days=3), 3, match=600)
    crashed["2026-12-16"].update(
        started=2, stopped=1
    )  # one process never stopped cleanly
    assert identity_gate(crashed, today)["days"] == 1
    now = datetime(2026, 12, 18, 2, 17, tzinfo=UTC)
    snap = {
        "workspaces": {},
        "outbox": {"oldest_age_seconds": 0, "max_attempts": 0, "graph_lagging": 0},
        "writes_enabled": True,
        "workspace_mismatch_denials_24h": 0,
        "cell_executions": {},
        "identity_shadow_daily": {"2026-12-17": {"match": 500, "started": 1}},
    }
    findings = evaluate(snap, None, None, None, now)[0]
    assert "1 unclean restarts" in findings[0].detail


def idle_day(monkeypatch, error):
    """The mirror and the times it tried to write in one idle day of ``error``, looking every 5 s."""
    from platform_api import identity_shadow

    now = [1000.0]
    monkeypatch.setattr(identity_shadow.time, "monotonic", lambda: now[0])
    tries = []
    failing = [error]

    def writer(counts):
        tries.append(now[0])
        if failing[0]:
            raise failing[0]

    mirror = ok_mirror(start=False, record=writer)
    mirror.count("match")
    for _ in range(24 * 60 * 12):
        mirror.flush()
        now[0] += identity_shadow.FLUSH_SECONDS
    return mirror, tries, failing, now


def test_a_missing_migration_does_not_keep_the_database_awake(monkeypatch):
    """Looking for the function every 5 s kept the compute running from 2026-12-18 on."""
    from platform_api.identity_shadow import MISSING_RETRY_SECONDS, MigrationMissing

    mirror, tries, failing, now = idle_day(monkeypatch, MigrationMissing())
    gaps = [b - a for a, b in itertools.pairwise(tries)]
    assert gaps[:3] == [5.0, 10.0, 20.0]
    assert max(gaps) == MISSING_RETRY_SECONDS
    assert len(tries) < 40  # it was 17,280 a day

    before = len(tries)
    assert mirror.close() is False  # a clean exit tries at once
    assert len(tries) == before + 1

    failing[0] = None  # the migration is applied
    now[0] += MISSING_RETRY_SECONDS
    assert mirror.flush() is True
    mirror.count("match")
    assert mirror.flush() is True  # and every flush writes again
    assert len(tries) == before + 3


@pytest.mark.parametrize("table_missing", [True, False])
def test_only_a_missing_table_counts_as_a_missing_migration(
    cluster, clean_counts, table_missing
):
    """With the table there, old clean days are still readable: the retry stays quick."""
    from platform_api.identity_shadow import MigrationMissing

    renames = [
        (
            "FUNCTION platform.{}(date, text, bigint)",
            "add_identity_shadow_counts",
        )
    ]
    if table_missing:
        renames.append(("TABLE platform.{}", "identity_shadow_daily"))
    for kind, name in renames:
        superuser(cluster, f"ALTER {kind.format(name)} RENAME TO {name}_hidden")
    try:
        write = record_outcome(lambda: cluster.connect("tasks_api"))
        expected = (
            MigrationMissing if table_missing else psycopg.errors.UndefinedFunction
        )
        with pytest.raises(expected):
            write(Counter({(datetime.now(UTC).date(), "match"): 1}))
    finally:
        for kind, name in renames:
            superuser(
                cluster, f"ALTER {kind.format(name + '_hidden')} RENAME TO {name}"
            )


def test_a_day_that_began_during_the_wait_is_not_clean(monkeypatch):
    """The migration lands after midnight, before the next try: the new day had a gap too."""
    from platform_api import identity_shadow

    day = [TODAY]
    monkeypatch.setattr(identity_shadow, "_today", lambda: day[0])
    mirror, _, failing, now = idle_day(monkeypatch, identity_shadow.MigrationMissing())
    day[0] = TODAY + timedelta(days=1)
    assert mirror.flush() is False  # still waiting
    written = {}
    mirror._write = written.update
    failing[0] = None
    now[0] += identity_shadow.MISSING_RETRY_SECONDS
    assert mirror.flush() is True
    assert written[(TODAY, "write_failed")] >= 1
    assert written[(TODAY + timedelta(days=1), "write_failed")] == 1


def test_any_other_failure_is_retried_at_every_flush(monkeypatch):
    """The gate relies on a mismatch landing soon after the database is back."""
    _, tries, _, _ = idle_day(monkeypatch, psycopg.OperationalError("database down"))
    assert len(tries) == 24 * 60 * 12


def test_a_failed_write_is_kept_and_marks_the_day(caplog):
    attempts = []

    def writer(counts):
        attempts.append(dict(counts))
        if len(attempts) == 1:
            raise psycopg.OperationalError("database down")

    mirror = ok_mirror(start=False, record=writer)
    today = datetime.now(UTC).date()
    with caplog.at_level(logging.INFO, logger="platform_api.identity_shadow"):
        mirror({"action": "a.b:read"}, "Bearer t", None, "allow", "allowed")
        mirror({"action": "a.b:read"}, "Bearer t", None, "allow", "allowed")
    assert attempts == [
        {(today, "match"): 1},
        {(today, "match"): 2, (today, "write_failed"): 1},
    ]
    assert "record_failed error=OperationalError" in caplog.text
    assert "record_recovered" in caplog.text
    daily = {today.isoformat(): {"match": 2, "write_failed": 1}}
    assert identity_gate(daily, today + timedelta(days=1))["days"] == 0


def test_mirror_serves_before_the_migration_and_catches_up(cluster, clean_counts):
    """tasks-api may deploy before migration 0013: counting fails, the mirror goes on."""
    superuser(
        cluster,
        "ALTER FUNCTION platform.add_identity_shadow_counts(date, text, bigint)"
        " RENAME TO add_identity_shadow_counts_hidden",
    )
    try:
        mirror = ok_mirror(
            start=False, record=record_outcome(lambda: cluster.connect("tasks_api"))
        )
        mirror({"action": "a.b:read"}, "Bearer t", None, "allow", "allowed")
        assert mirror.flush() is False
    finally:
        superuser(
            cluster,
            "ALTER FUNCTION platform.add_identity_shadow_counts_hidden(date, text, bigint)"
            " RENAME TO add_identity_shadow_counts",
        )
    assert mirror.flush() is True
    today = datetime.now(UTC).date().isoformat()
    counts = snapshot(cluster)["identity_shadow_daily"][today]
    assert counts["match"] == 1
    assert counts["write_failed"] >= 1


def test_monitor_without_the_table_reports_the_gate_unknown(cluster, tmp_path):
    superuser(
        cluster,
        "ALTER TABLE platform.identity_shadow_daily RENAME TO identity_shadow_daily_hidden",
    )
    try:
        report = run(cluster, None, tmp_path)
    finally:
        superuser(
            cluster,
            "ALTER TABLE platform.identity_shadow_daily_hidden RENAME TO identity_shadow_daily",
        )
    assert report["identity_gate"]["status"] == "unknown"
    assert report["identity_gate"]["passed"] is False
    assert "outbox" in report["snapshot"]  # the other checks still ran
    assert "cell_executions" in report["snapshot"]
    assert gate_line(report["identity_gate"]).startswith("identity gate: unknown")


def test_counting_failure_never_stops_the_mirror(caplog):
    def broken():
        raise psycopg.OperationalError("database down")

    mirror = IdentityShadow(
        "https://identity.test/v1/authz/decide",
        httpx.Client(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(
                    200, json={"decision": "allow", "reason": "allowed"}
                )
            )
        ),
        start=False,
        record=record_outcome(broken),
    )
    with caplog.at_level(logging.INFO, logger="platform_api.identity_shadow"):
        mirror({"action": "a.b:read"}, "Bearer t", None, "allow", "allowed")
    assert "record_failed error=OperationalError" in caplog.text


def test_run_announces_a_passed_gate_once(cluster, clean_counts, tmp_path):
    today = datetime.now(UTC).date()
    for back in range(1, 15):
        superuser(
            cluster,
            "INSERT INTO platform.identity_shadow_daily (day, outcome, n) VALUES (%s, 'match', 500)",
            (today - timedelta(days=back),),
        )
    first = run(cluster, None, tmp_path)
    assert first["identity_gate"]["passed"] is True
    assert any(f["check"] == "identity_gate_passed" for f in first["findings"])
    second = run(cluster, None, tmp_path)
    assert not any(f["check"] == "identity_gate_passed" for f in second["findings"])
