"""The standby takes over with every row, and a stale database never overwrites a newer one."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import psycopg
import pytest
from conftest import create_workspace, local_test_cluster

from empire_platform import standby
from empire_platform.devdb import Cluster, HostedCluster, bootstrap, migrate
from empire_platform.neon import RUNTIME_ROLES
from empire_platform.standby import StandbyError

Pair = tuple[HostedCluster, HostedCluster]


@pytest.fixture(scope="module")
def server() -> Iterator[Cluster]:
    with local_test_cluster() as cluster:
        bootstrap(cluster)
        yield cluster


def hosted(cluster: Cluster, dbname: str, admin: str = "postgres") -> HostedCluster:
    urls = {
        role: f"postgresql:///{dbname}?host={cluster.socket_dir}&port=5432&user={role}"
        for role in (*RUNTIME_ROLES, "empire_migrator")
    }
    urls["admin"] = urls["empire_migrator"].replace("empire_migrator", admin)
    return HostedCluster(urls)


@pytest.fixture
def pair(server: Cluster) -> Pair:
    made = []
    with server.connect("postgres", "postgres", autocommit=True) as conn:
        for name in ("one", "two"):
            conn.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
            conn.execute(f"CREATE DATABASE {name} OWNER empire_migrator")
            made.append(hosted(server, name))
    for cluster in made:
        migrate(cluster)
    return made[0], made[1]


def add(cluster: HostedCluster, slug: str) -> None:
    with cluster.connect("platform_api") as conn:
        workspace = create_workspace(conn, slug, ["tasks.task:read"])
        conn.execute(
            "SELECT * FROM platform.authorize(%s, %s, 'tasks.task:read', 'task', 'x', %s)",
            (workspace.owner, workspace.id, workspace.id),
        )


def slugs(cluster: HostedCluster) -> set[str]:
    with cluster.connect("admin") as conn:
        return {r[0] for r in conn.execute("SELECT slug FROM platform.workspaces")}


def decisions(cluster: HostedCluster) -> int:
    with cluster.connect("admin") as conn:
        row = conn.execute(
            "SELECT count(*) FROM platform.authorization_decisions"
        ).fetchone()
        assert row is not None
        return row[0]


def shape(cluster: HostedCluster) -> list[tuple]:
    """Keys, triggers, policies and grants: what a copy must leave as it was."""
    with cluster.connect("admin") as conn:
        return conn.execute(
            "SELECT 'key', conrelid::regclass::text, conname::text, pg_get_constraintdef(oid) || convalidated"
            " FROM pg_constraint WHERE contype = 'f'"
            " UNION ALL SELECT 'trigger', tgrelid::regclass::text, tgname::text, tgenabled::text"
            " FROM pg_trigger WHERE NOT tgisinternal"
            " UNION ALL SELECT 'policy', polrelid::regclass::text, polname::text, '' FROM pg_policy"
            " UNION ALL SELECT 'grants', oid::regclass::text, relrowsecurity::text || relforcerowsecurity,"
            " relacl::text FROM pg_class WHERE relkind = 'r' AND relnamespace::regnamespace::text !~ '^pg_'"
            " AND relname <> 'database_role' ORDER BY 1, 2, 3, 4"
        ).fetchall()


def test_copy_brings_every_row_and_changes_no_rule(pair: Pair) -> None:
    one, two = pair
    add(one, "alpha")
    before = shape(two)
    standby.copy(one, two, first=True)
    assert slugs(two) == {"alpha"}
    assert standby.compare(one, two) == []
    assert shape(two) == before
    # Again, with new rows and a removed difference: the log grows, nothing is doubled.
    add(one, "beta")
    assert standby.compare(one, two)
    standby.copy(one, two)
    assert standby.compare(one, two) == []
    assert decisions(two) == decisions(one) == 2


def test_a_standby_refuses_writes(pair: Pair) -> None:
    one, two = pair
    add(one, "alpha")
    standby.copy(one, two, first=True)
    with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
        add(two, "stray")


def test_switch_there_and_back_loses_nothing(pair: Pair) -> None:
    one, two = pair
    add(one, "alpha")
    standby.copy(one, two, first=True)
    add(one, "after-the-last-copy")
    session = one.connect("platform_api", autocommit=True)
    result = standby.switch(one, two)
    assert result["epoch"] == 2
    assert result["ended_sessions"] == 1
    with pytest.raises(psycopg.OperationalError):
        session.execute("SELECT 1")
    assert "after-the-last-copy" in slugs(two)
    with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
        add(one, "stray")
    add(two, "written-on-two")
    standby.switch(two, one)
    assert slugs(one) == {"alpha", "after-the-last-copy", "written-on-two"}
    add(one, "home-again")
    with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
        add(two, "stray")


def test_a_failed_switch_leaves_the_old_primary_writable(
    pair: Pair, monkeypatch: pytest.MonkeyPatch
) -> None:
    one, two = pair
    standby.copy(one, two, first=True)

    def broken(*_: object) -> dict[str, int]:
        raise StandbyError("no")

    monkeypatch.setattr(standby, "copy_rows", broken)
    with pytest.raises(StandbyError):
        standby.switch(one, two)
    add(one, "still-works")
    with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
        add(two, "stray")


def test_a_difference_rolls_the_copy_back(
    pair: Pair, monkeypatch: pytest.MonkeyPatch
) -> None:
    one, two = pair
    add(one, "alpha")
    standby.copy(one, two, first=True)
    before = shape(two)
    add(one, "beta")
    load = standby._load

    def lossy(source, target, query, params, into):
        if "workspaces" not in into.as_string(target):
            load(source, target, query, params, into)

    monkeypatch.setattr(standby, "_load", lossy)
    with pytest.raises(StandbyError, match="differs"):
        standby.copy(one, two)
    assert slugs(two) == {"alpha"}
    assert shape(two) == before


def test_primary_down_then_back(pair: Pair, server: Cluster) -> None:
    one, two = pair
    add(one, "alpha")
    standby.copy(one, two, first=True)
    with pytest.raises(StandbyError, match="answers"):
        standby.switch(one, two, source_is_down=True)
    add(one, "lost-row")
    gone = HostedCluster({"admin": "postgresql:///one?host=/nowhere&user=postgres"})
    assert standby.switch(gone, two, source_is_down=True)["last_copy_only"]
    add(two, "written-on-two")
    # The old primary came back and still thinks it leads: neither may overwrite the other.
    with pytest.raises(StandbyError, match="refused"):
        standby.copy(one, two)
    with pytest.raises(StandbyError, match="refused"):
        standby.copy(two, one)
    with pytest.raises(StandbyError, match="refused"):
        standby.rejoin(one, two)
    standby.rejoin(two, one)
    standby.copy(two, one)
    assert slugs(one) == {"alpha", "written-on-two"}


def test_refusals(pair: Pair) -> None:
    one, two = pair
    with pytest.raises(StandbyError, match="unmarked"):
        standby.copy(one, two)
    with pytest.raises(StandbyError, match="same database"):
        standby.copy(one, one, first=True)
    with one.connect("admin") as conn:
        conn.execute("DELETE FROM public.schema_migrations WHERE name LIKE '3002%'")
    with pytest.raises(StandbyError, match="migrations"):
        standby.copy(one, two, first=True)


def test_command_line_prints_no_secret(
    pair: Pair, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name, cluster in zip(("ONE", "TWO"), pair, strict=True):
        monkeypatch.setenv(name, json.dumps(cluster.urls))
    where = ["--source", "ONE", "--target", "TWO"]
    assert standby.main(["copy", *where, "--first"]) == 0
    assert standby.main(["compare", *where]) == 0
    assert standby.main(["status", *where]) == 0
    add(pair[0], "alpha")
    assert standby.main(["compare", *where]) == 1
    assert standby.main(["switch", *where]) == 0
    assert standby.main(["switch", *where]) == 1
    assert standby.main(["copy", "--source", "NONE", "--target", "TWO"]) == 1
    printed = capsys.readouterr()
    assert "postgresql://" not in printed.out + printed.err


def test_provision_writes_an_owner_only_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    urls = {"empire_migrator": "postgresql://made-up"}
    monkeypatch.setattr(standby, "provision_server", lambda *_: HostedCluster(urls))
    out = tmp_path / "urls.json"
    command = ["provision", "--host", "db.test", "--out", str(out)]
    assert standby.main([*command, "--admin-env", "MADE_UP"]) == 1
    monkeypatch.setenv("MADE_UP", "made-up")
    assert standby.main([*command, "--admin-env", "MADE_UP"]) == 0
    assert json.loads(out.read_text()) == urls
    assert out.stat().st_mode & 0o077 == 0
    assert standby.main([*command, "--neon-project", "both"]) == 1
    assert "made-up" not in capsys.readouterr().out
