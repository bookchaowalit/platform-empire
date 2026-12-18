"""Identity cutover gate: shadow outcomes counted per day, read by the daily check."""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime, timedelta

import httpx
import psycopg
import pytest
from platform_api.identity_shadow import IdentityShadow, record_outcome

from empire_platform.monitor import evaluate, identity_gate, run, snapshot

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
    for outcome in ("mismatch", "unreachable", "invalid_response", "error", "incident"):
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


def test_only_tasks_api_counts_and_only_the_monitor_reads(cluster, clean_counts):
    with cluster.connect("tasks_api") as conn:
        conn.execute("SELECT platform.record_identity_shadow('match')")
        conn.execute("SELECT platform.record_identity_shadow('match')")
        conn.execute("SELECT platform.record_identity_shadow('shadow_error')")
        conn.commit()
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("SELECT * FROM platform.identity_shadow_daily")
        conn.rollback()
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("SELECT platform.record_identity_shadow('forged')")
        conn.rollback()
    for role in ("platform_api", "identity_api", "platform_monitor"):
        with cluster.connect(role) as conn:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("SELECT platform.record_identity_shadow('match')")
            conn.rollback()
    with cluster.connect("platform_monitor") as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("UPDATE platform.identity_shadow_daily SET n = 0")
        conn.rollback()
    today = datetime.now(UTC).date().isoformat()
    assert snapshot(cluster)["identity_shadow_daily"] == {
        today: {"match": 2, "shadow_error": 1}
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
