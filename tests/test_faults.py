"""Faults in the middle of a write: the caller is told to try again, nothing is half
written, and the retry with the same Idempotency-Key makes exactly one task."""

from __future__ import annotations

import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import psycopg
import pytest
import sentry_sdk
from fastapi.testclient import TestClient
from graph_world import ISSUER, bearer, gkeys, gtoken, gworld  # noqa: F401  (fixtures)
from tasks_api.app import create_app
from tasks_api.auth import TokenVerifier


@pytest.fixture(scope="module")
def client(cluster, gkeys):
    app = create_app(
        lambda: cluster.connect("tasks_api"), TokenVerifier(gkeys[1], ISSUER)
    )
    with TestClient(app, raise_server_exceptions=False) as tasks:
        yield tasks


def count(cluster, table: str, column: str, value: object) -> int:
    with cluster.connect("postgres") as admin:
        row = admin.execute(
            f"SELECT count(*) FROM {table} WHERE {column} = %s", (value,)
        ).fetchone()
    assert row is not None
    return row[0]


@contextmanager
def fault(cluster, body: str):
    """Run ``body`` (PL/pgSQL) when the outbox event is written: after the task row, before the commit."""
    with cluster.connect("postgres", autocommit=True) as admin:
        admin.execute(
            f"CREATE FUNCTION public.fault() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER AS $$ BEGIN {body}; RETURN NEW; END $$"
        )
        admin.execute(
            "CREATE TRIGGER fault BEFORE INSERT ON tasks.outbox FOR EACH ROW EXECUTE FUNCTION public.fault()"
        )
    try:
        yield
    finally:
        with cluster.connect("postgres", autocommit=True) as admin:
            admin.execute("DROP FUNCTION public.fault() CASCADE")


FAULTS = {
    "the connection is cut": "PERFORM pg_terminate_backend(pg_backend_pid())",
    "the disk is full": "RAISE EXCEPTION 'No space left on device' USING ERRCODE = 'disk_full'",
    "the statement times out": "RAISE EXCEPTION 'canceling statement' USING ERRCODE = 'query_canceled'",
}


@pytest.mark.parametrize("body", FAULTS.values(), ids=FAULTS.keys())
def test_a_failed_write_answers_unavailable_leaves_nothing_and_can_be_retried(
    client, cluster, gworld, gtoken, body
):
    title, key = f"fault {uuid.uuid4()}", f"fault-{uuid.uuid4()}"
    headers = {**bearer(gtoken(gworld.owner, gworld.ws)), "Idempotency-Key": key}
    with fault(cluster, body):
        failed = client.post("/v1/tasks", json={"title": title}, headers=headers)
    assert failed.status_code == 503, failed.text
    assert failed.json()["detail"]["error"] == "unavailable"
    assert count(cluster, "tasks.tasks", "title", title) == 0
    assert count(cluster, "platform.executions", "idempotency_key", key) == 0

    again = client.post("/v1/tasks", json={"title": title}, headers=headers)
    assert again.status_code == 201, again.text
    assert count(cluster, "tasks.tasks", "title", title) == 1


def test_the_same_key_sent_many_times_at_once_makes_one_task(
    client, cluster, gworld, gtoken
):
    headers = bearer(gtoken(gworld.owner, gworld.ws))
    for _ in range(5):
        title = f"twice {uuid.uuid4()}"
        keyed = {**headers, "Idempotency-Key": title}
        with ThreadPoolExecutor(max_workers=8) as pool:
            answers = list(
                pool.map(
                    lambda _, t=title, h=keyed: client.post(
                        "/v1/tasks", json={"title": t}, headers=h
                    ),
                    range(8),
                )
            )
        codes = sorted(a.status_code for a in answers)
        # One creates it; the others get it back, or are told the key is in use. Never a crash.
        assert set(codes) <= {200, 201, 409}, codes
        assert codes.count(201) == 1
        assert count(cluster, "tasks.tasks", "title", title) == 1
        replay = client.post("/v1/tasks", json={"title": title}, headers=keyed)
        assert replay.status_code == 200


def test_a_retry_after_the_task_was_deleted_is_a_conflict(
    client, cluster, gworld, gtoken
):
    title = f"gone {uuid.uuid4()}"
    headers = {
        **bearer(gtoken(gworld.owner, gworld.ws)),
        "Idempotency-Key": f"gone-{uuid.uuid4()}",
    }
    task = client.post("/v1/tasks", json={"title": title}, headers=headers).json()
    with cluster.connect("postgres") as admin:
        admin.execute("DELETE FROM tasks.tasks WHERE id = %s", (task["id"],))
    late = client.post("/v1/tasks", json={"title": title}, headers=headers)
    assert late.status_code == 409, late.text
    assert late.json()["detail"]["error"] == "conflict"
    assert count(cluster, "tasks.tasks", "title", title) == 0


def test_a_database_that_refuses_the_value_answers_invalid_not_a_crash(
    client, gworld, gtoken
):
    headers = bearer(gtoken(gworld.owner, gworld.ws))
    task = client.post("/v1/tasks", json={"title": "kept"}, headers=headers).json()
    for body in ({"title": "a\x00b"}, {"actual_minutes": 2**40}):
        refused = client.patch(f"/v1/tasks/{task['id']}", json=body, headers=headers)
        assert refused.status_code == 422, refused.text
        assert refused.json()["detail"]["error"] == "invalid_value"
    read = client.get(f"/v1/tasks/{task['id']}", headers=headers).json()
    assert (read["title"], read["version"]) == ("kept", 1)


def test_a_write_lost_at_commit_says_it_may_stand_and_the_key_finds_it(
    cluster, gkeys, gworld, gtoken
):
    lose = [True]

    def connect():
        conn = cluster.connect("tasks_api")
        execute, commit = conn.execute, conn.commit
        writing: list[bool] = []

        def watched(query, *args, **kwargs):
            if "finish_execution" in str(query):
                writing.append(True)
            return execute(query, *args, **kwargs)

        def lost_reply():
            commit()
            if writing and lose:
                lose.pop()
                raise psycopg.OperationalError("connection lost at commit")

        conn.execute, conn.commit = watched, lost_reply
        return conn

    app = create_app(connect, TokenVerifier(gkeys[1], ISSUER))
    title, key = f"lost {uuid.uuid4()}", f"lost-{uuid.uuid4()}"
    headers = {**bearer(gtoken(gworld.owner, gworld.ws)), "Idempotency-Key": key}
    with TestClient(app, raise_server_exceptions=False) as tasks:
        failed = tasks.post("/v1/tasks", json={"title": title}, headers=headers)
        assert failed.status_code == 503, failed.text
        assert "may or may not have been saved" in failed.json()["detail"]["message"]
        assert "Idempotency-Key" in failed.json()["detail"]["message"]
        assert count(cluster, "tasks.tasks", "title", title) == 1
        again = tasks.post("/v1/tasks", json={"title": title}, headers=headers)
    assert again.status_code == 200, again.text
    assert count(cluster, "tasks.tasks", "title", title) == 1


def test_a_database_error_does_not_wait_for_the_error_report(
    client, cluster, gworld, gtoken, monkeypatch
):
    reported, waited = [], []
    monkeypatch.setenv("SENTRY_DSN", "https://key@sentry.invalid/1")
    monkeypatch.setattr(sentry_sdk, "capture_exception", reported.append)
    monkeypatch.setattr(sentry_sdk, "flush", lambda *a, **k: waited.append(a))
    headers = bearer(gtoken(gworld.owner, gworld.ws))
    with fault(cluster, FAULTS["the disk is full"]):
        failed = client.post("/v1/tasks", json={"title": "x"}, headers=headers)
    assert failed.status_code == 503
    assert (len(reported), waited) == (1, [])
