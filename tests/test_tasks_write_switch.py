"""FL-093: the Tasks API write switch (``cutover.set_writes`` and ``tasks.settings``).

Everything runs against the throwaway test database; the workspace, owner and tasks are made up.
"""

from __future__ import annotations

import ast
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path

import psycopg
import pytest
from conftest import create_workspace
from fastapi.testclient import TestClient
from tasks_api.app import create_app
from tasks_api.auth import TokenVerifier

from empire_platform import cutover
from empire_platform.devtoken import key_pair, mint
from empire_platform.monitor import evaluate, snapshot
from empire_platform.permissions import TASKS_OWNER

ISSUER = "empire-platform-test"


@pytest.fixture(scope="module")
def keys(tmp_path_factory):
    return key_pair(tmp_path_factory.mktemp("keys"))


@pytest.fixture(scope="module")
def client(cluster, keys):
    _, public_pem = keys
    return TestClient(
        create_app(
            lambda: cluster.connect("tasks_api"), TokenVerifier(public_pem, ISSUER)
        )
    )


@pytest.fixture(scope="module")
def owner(cluster):
    with cluster.connect("platform_api") as conn:
        workspace = create_workspace(
            conn, f"switch-{uuid.uuid4().hex[:8]}", list(TASKS_OWNER)
        )
        conn.commit()
    return workspace


@pytest.fixture
def headers(keys, owner):
    private_pem, _ = keys
    return {
        "Authorization": f"Bearer {mint(private_pem, sub=owner.owner, ws=owner.id, issuer=ISSUER)}"
    }


@pytest.fixture(autouse=True)
def writes_back_on(cluster):
    """The switch is shared by the whole test database: every test ends with writes on."""
    yield
    cutover.set_writes(cluster, True)


def stored(cluster) -> str | None:
    with cluster.connect("postgres") as conn:
        row = conn.execute(
            "SELECT value FROM tasks.settings WHERE key = 'writes_enabled'"
        ).fetchone()
    return row[0] if row else None


def enabled_for_the_api(cluster) -> bool:
    with cluster.connect("tasks_api") as conn:
        value = conn.execute("SELECT tasks.writes_enabled()").fetchone()[0]
        conn.rollback()
    return value


def make_task(client, headers, title="Pay the electricity bill") -> dict:
    response = client.post("/v1/tasks", json={"title": title}, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


def test_writes_are_on_by_default(cluster):
    assert stored(cluster) == "true"
    assert enabled_for_the_api(cluster) is True


def test_set_writes_turns_the_switch_off_and_on_and_the_api_role_sees_it(cluster):
    cutover.set_writes(cluster, False)
    assert stored(cluster) == "false"
    assert enabled_for_the_api(cluster) is False
    cutover.set_writes(cluster, True)
    assert stored(cluster) == "true"
    assert enabled_for_the_api(cluster) is True


def test_setting_it_twice_is_harmless(cluster):
    for _ in range(2):
        cutover.set_writes(cluster, False)
        assert stored(cluster) == "false"
    for _ in range(2):
        cutover.set_writes(cluster, True)
        assert stored(cluster) == "true"
    with cluster.connect("postgres") as conn:
        assert (
            conn.execute(
                "SELECT count(*) FROM tasks.settings WHERE key = 'writes_enabled'"
            ).fetchone()[0]
            == 1
        )


def test_the_api_answers_503_writes_disabled_to_a_new_task_and_nothing_is_stored(
    cluster, client, headers
):
    cutover.set_writes(cluster, False)
    with cluster.connect("postgres") as conn:
        before = conn.execute("SELECT count(*) FROM tasks.tasks").fetchone()[0]
    response = client.post(
        "/v1/tasks", json={"title": "Should not be saved"}, headers=headers
    )
    assert response.status_code == 503
    assert "writes_disabled" in response.text
    with cluster.connect("postgres") as conn:
        assert conn.execute("SELECT count(*) FROM tasks.tasks").fetchone()[0] == before
        assert (
            conn.execute(
                "SELECT count(*) FROM tasks.tasks WHERE title = 'Should not be saved'"
            ).fetchone()[0]
            == 0
        )


def test_every_change_to_an_existing_task_is_refused_while_off(
    cluster, client, headers
):
    task = make_task(client, headers)
    other = make_task(client, headers, "Renew the passport")
    cutover.set_writes(cluster, False)
    path = f"/v1/tasks/{task['id']}"
    attempts = [
        client.patch(path, json={"title": "Changed while off"}, headers=headers),
        client.patch(path, json={"status": "in_progress"}, headers=headers),
        client.post(f"{path}/complete", headers=headers),
        client.post(f"{path}/archive", json={"reason": "old"}, headers=headers),
        client.delete(f"/v1/tasks/{other['id']}", headers=headers),
    ]
    assert [r.status_code for r in attempts] == [503] * 5, [r.text for r in attempts]
    cutover.set_writes(cluster, True)
    same = client.get(path, headers=headers).json()
    assert (same["title"], same["status"], same.get("archived_at")) == (
        "Pay the electricity bill",
        task["status"],
        None,
    )
    assert (
        client.get(f"/v1/tasks/{other['id']}", headers=headers).status_code == 200
    )  # the delete did not happen


def test_reading_still_works_while_off(cluster, client, headers):
    task = make_task(client, headers)
    cutover.set_writes(cluster, False)
    assert client.get(f"/v1/tasks/{task['id']}", headers=headers).status_code == 200
    assert client.get("/v1/tasks", headers=headers).status_code == 200


def test_switching_on_again_lets_the_same_request_through(cluster, client, headers):
    cutover.set_writes(cluster, False)
    assert (
        client.post(
            "/v1/tasks", json={"title": "Back again"}, headers=headers
        ).status_code
        == 503
    )
    cutover.set_writes(cluster, True)
    assert (
        client.post(
            "/v1/tasks", json={"title": "Back again"}, headers=headers
        ).status_code
        == 201
    )


@pytest.mark.parametrize("value", ["false", "FALSE", "True", "yes", "1", ""])
def test_anything_but_the_exact_word_true_counts_as_off(cluster, value):
    with cluster.connect("postgres") as conn:
        conn.execute(
            "UPDATE tasks.settings SET value = %s WHERE key = 'writes_enabled'",
            (value,),
        )
        conn.commit()
    assert enabled_for_the_api(cluster) is False


def test_a_missing_switch_row_means_off_not_on(cluster):
    with cluster.connect("postgres") as conn:
        conn.execute("DELETE FROM tasks.settings WHERE key = 'writes_enabled'")
        conn.commit()
    try:
        assert enabled_for_the_api(cluster) is False
    finally:
        with cluster.connect("postgres") as conn:
            conn.execute(
                "INSERT INTO tasks.settings VALUES ('writes_enabled', 'true') ON CONFLICT (key) DO UPDATE SET value = 'true'"
            )
            conn.commit()


def test_only_the_migrator_can_flip_it_not_a_service_role(cluster):
    for role in ("tasks_api", "platform_api", "platform_monitor"):
        with cluster.connect(role) as conn:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(
                    "UPDATE tasks.settings SET value = 'false' WHERE key = 'writes_enabled'"
                )
            conn.rollback()
    assert stored(cluster) == "true"


def test_the_api_role_can_read_the_switch_but_cannot_add_or_remove_rows(cluster):
    with cluster.connect("tasks_api") as conn:
        assert (
            conn.execute(
                "SELECT value FROM tasks.settings WHERE key = 'writes_enabled'"
            ).fetchone()[0]
            == "true"
        )
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(
                "INSERT INTO tasks.settings VALUES ('writes_enabled_x', 'true')"
            )
        conn.rollback()
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("DELETE FROM tasks.settings")
        conn.rollback()


def test_switching_off_waits_for_a_write_that_is_already_under_way(cluster):
    flipped = threading.Event()
    done = threading.Event()
    with cluster.connect("tasks_api") as writer:
        # The API checks the switch at the start of its write transaction and keeps the row locked until it ends.
        assert writer.execute("SELECT tasks.writes_enabled()").fetchone()[0] is True

        def switch_off():
            with cluster.connect("empire_migrator") as conn:
                flipped.set()
                conn.execute(
                    "UPDATE tasks.settings SET value = 'false' WHERE key = 'writes_enabled'"
                )
                conn.commit()
            done.set()

        thread = threading.Thread(target=switch_off)
        thread.start()
        assert flipped.wait(5)
        assert done.wait(1.0) is False  # blocked behind the write in progress
        writer.commit()  # the write finishes
        assert done.wait(10) is True
        thread.join()
    assert stored(cluster) == "false"


def test_a_write_that_starts_after_the_switch_is_off_cannot_slip_in(cluster):
    cutover.set_writes(cluster, False)
    with cluster.connect("tasks_api") as conn:
        assert conn.execute("SELECT tasks.writes_enabled()").fetchone()[0] is False
        conn.rollback()


def test_the_daily_check_warns_while_off_and_is_quiet_when_on(cluster):
    now = datetime.now(UTC)
    cutover.set_writes(cluster, False)
    off = snapshot(cluster)
    assert off["writes_enabled"] is False
    findings, _ = evaluate(off, None, None, None, now)
    assert [(f.check, f.level) for f in findings if f.check == "writes_disabled"] == [
        ("writes_disabled", "warn")
    ]
    cutover.set_writes(cluster, True)
    on = snapshot(cluster)
    assert on["writes_enabled"] is True
    assert [
        f
        for f in evaluate(on, None, None, None, now)[0]
        if f.check == "writes_disabled"
    ] == []


def test_every_change_route_of_the_tasks_api_goes_through_the_switch():
    """A new route that writes without `acting` (which checks the switch) would go on writing while writes are off.
    The catalog routes are a separate part of the app and are outside the switch, as the runbook says."""
    tree = ast.parse(
        (Path(__file__).parents[1] / "services/tasks/tasks_api/app.py").read_text(
            encoding="utf-8"
        )
    )
    functions = {n.name: n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}

    def route(fn):
        for d in fn.decorator_list:
            if (
                isinstance(d, ast.Call)
                and isinstance(d.func, ast.Attribute)
                and isinstance(d.func.value, ast.Name)
                and d.func.value.id == "app"
                and d.func.attr in ("post", "put", "patch", "delete")
            ):
                return d.func.attr.upper(), d.args[0].value
        return None

    def reaches_acting(name, seen=None):
        seen = seen if seen is not None else set()
        if name in seen or name not in functions:
            return False
        seen.add(name)
        called = {
            n.func.id
            for n in ast.walk(functions[name])
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
        }
        return "acting" in called or any(reaches_acting(c, seen) for c in called)

    changes = [
        (route(f), f.name)
        for f in functions.values()
        if route(f) and route(f)[1].startswith("/v1/tasks")
    ]
    assert len(changes) >= 15
    assert [r for r, name in changes if not reaches_acting(name)] == []
