"""FL-017: the operator records an auth/authz incident with ``platform.record_identity_shadow('incident')``.

The count goes to the throwaway test database; the gate and the daily check read it back.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import psycopg
import pytest

from empire_platform.monitor import evaluate, identity_gate, snapshot


def as_superuser(cluster, query, params=()):
    with cluster.connect("postgres") as conn:
        result = conn.execute(query, params)
        rows = result.fetchall() if result.description else None
        conn.commit()
        return rows


@pytest.fixture
def counts(cluster):
    as_superuser(cluster, "DELETE FROM platform.identity_shadow_daily")
    yield
    as_superuser(cluster, "DELETE FROM platform.identity_shadow_daily")


def utc_today(cluster):
    return as_superuser(cluster, "SELECT (now() AT TIME ZONE 'UTC')::date")[0][0]


def record(cluster, outcome="incident", timezone=None):
    with cluster.connect("empire_migrator") as conn:
        if timezone:
            conn.execute(f"SET TIME ZONE '{timezone}'")
        conn.execute("SELECT platform.record_identity_shadow(%s)", (outcome,))
        conn.commit()


def rows(cluster):
    return as_superuser(
        cluster,
        "SELECT day, outcome, n FROM platform.identity_shadow_daily ORDER BY day, outcome",
    )


def test_each_call_adds_one_to_todays_incident_count(cluster, counts):
    today = utc_today(cluster)
    record(cluster)
    assert rows(cluster) == [(today, "incident", 1)]
    record(cluster)
    record(cluster)
    assert rows(cluster) == [(today, "incident", 3)]


def test_it_leaves_other_days_and_other_outcomes_alone(cluster, counts):
    today = utc_today(cluster)
    as_superuser(
        cluster,
        "INSERT INTO platform.identity_shadow_daily VALUES (%s, 'match', 600), (%s, 'incident', 2), (%s, 'shadow_error', 1)",
        (today, today - timedelta(days=1), today),
    )
    record(cluster)
    assert rows(cluster) == [
        (today - timedelta(days=1), "incident", 2),
        (today, "incident", 1),
        (today, "match", 600),
        (today, "shadow_error", 1),
    ]


@pytest.mark.parametrize(
    "zone", ["Pacific/Kiritimati", "Etc/GMT+12", "Asia/Bangkok", "America/Los_Angeles"]
)
def test_the_day_is_the_utc_day_whatever_time_zone_the_session_uses(
    cluster, counts, zone
):
    """Kiritimati is 14 hours ahead and Etc/GMT+12 12 hours behind, so at any hour one of them is on another date."""
    today = utc_today(cluster)
    record(cluster, timezone=zone)
    assert rows(cluster) == [(today, "incident", 1)]


def test_only_the_owner_can_record_it_no_service_role_may(cluster, counts):
    for role in ("tasks_api", "platform_api", "identity_api", "platform_monitor"):
        with cluster.connect(role) as conn:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("SELECT platform.record_identity_shadow('incident')")
            conn.rollback()
    assert rows(cluster) == []


def test_a_service_role_cannot_change_the_count_by_hand_either(cluster, counts):
    record(cluster)
    for role in ("tasks_api", "platform_api", "identity_api", "platform_monitor"):
        with cluster.connect(role) as conn:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(
                    "UPDATE platform.identity_shadow_daily SET n = 0 WHERE outcome = 'incident'"
                )
            conn.rollback()
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("DELETE FROM platform.identity_shadow_daily")
            conn.rollback()
    assert [r[2] for r in rows(cluster)] == [1]


@pytest.mark.parametrize("outcome", ["forged", "", "Incident", None])
def test_a_word_the_table_does_not_know_is_refused_and_nothing_is_written(
    cluster, counts, outcome
):
    with cluster.connect("empire_migrator") as conn:
        with pytest.raises(
            (psycopg.errors.CheckViolation, psycopg.errors.NotNullViolation)
        ):
            conn.execute("SELECT platform.record_identity_shadow(%s)", (outcome,))
        conn.rollback()
    assert rows(cluster) == []


def test_the_row_holds_a_count_and_nothing_about_who_or_what(cluster):
    columns = as_superuser(
        cluster,
        "SELECT column_name FROM information_schema.columns WHERE table_schema = 'platform'"
        " AND table_name = 'identity_shadow_daily' ORDER BY ordinal_position",
    )
    assert [c[0] for c in columns] == ["day", "outcome", "n"]


def test_the_daily_check_sees_the_incident_and_the_gate_count_restarts(cluster, counts):
    today = utc_today(cluster)
    record(cluster)
    daily = snapshot(cluster)["identity_shadow_daily"]
    assert daily[today.isoformat()] == {"incident": 1}
    # Fourteen clean days before it would have passed; the incident today takes the count back to zero.
    history = {
        (today - timedelta(days=i)).isoformat(): {"match": 600} for i in range(1, 15)
    }
    assert identity_gate(history, today)["passed"] is True
    gate = identity_gate({**history, **daily}, today)
    assert (gate["days"], gate["passed"]) == (0, False)
    assert gate["last_failure_day"] == today.isoformat()


def test_the_daily_check_warns_and_names_the_recorded_incident(cluster, counts):
    today = utc_today(cluster)
    record(cluster)
    record(cluster)
    findings, _ = evaluate(snapshot(cluster), None, None, None, datetime.now(UTC))
    reset = [f for f in findings if f.check == "identity_gate_reset"]
    assert [(f.level) for f in reset] == ["warn"]
    assert (
        f"{today.isoformat()}: 0 decision mismatches, 0 identity errors, 2 recorded incidents"
        in reset[0].detail
    )
    assert "count restarts" in reset[0].detail


def test_without_an_incident_the_same_day_does_not_warn(cluster, counts):
    today = utc_today(cluster)
    as_superuser(
        cluster,
        "INSERT INTO platform.identity_shadow_daily VALUES (%s, 'match', 600)",
        (today,),
    )
    findings, _ = evaluate(snapshot(cluster), None, None, None, datetime.now(UTC))
    assert [f for f in findings if f.check == "identity_gate_reset"] == []
