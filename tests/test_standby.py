"""The standby takes over with every row, and a stale database never overwrites a newer one."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import psycopg
import pytest
from conftest import create_workspace, local_test_cluster

from empire_platform import standby
from empire_platform.devdb import Cluster, HostedCluster, bootstrap, migrate
from empire_platform.neon import RUNTIME_ROLES, ensure_runtime_roles
from empire_platform.standby import StandbyError

Pair = tuple[HostedCluster, HostedCluster]
DOWN = {"source_is_down": True, "services_are_stopped": True}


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
    add_with(cluster.connect("platform_api"), slug)


def add_with(session: psycopg.Connection, slug: str) -> None:
    with session as conn:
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
    with one.connect("admin") as conn:
        assert standby.read_role(conn) == ("standby", 2)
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
    with pytest.raises(StandbyError, match="services"):
        standby.switch(one, two, source_is_down=True)
    with pytest.raises(StandbyError, match="answers"):
        standby.switch(one, two, **DOWN)
    add(one, "lost-row")
    gone = HostedCluster({"admin": "postgresql:///one?host=/nowhere&user=postgres"})
    assert standby.switch(gone, two, **DOWN)["last_copy_only"]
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
    capsys.readouterr()
    assert standby.main(["status", *where]) == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert lines[1]["target"] == "standby"
    assert lines[1]["at"].endswith("UTC")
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


def role_of(cluster: HostedCluster) -> tuple[str, int]:
    with cluster.connect("admin") as conn:
        return standby.read_role(conn)


def test_a_refused_login_is_not_an_outage(pair: Pair) -> None:
    one, two = pair
    standby.copy(one, two, first=True)
    wrong = "postgresql:///one?host=/nowhere&user=postgres"
    # The admin cannot get in, a service still can.
    with pytest.raises(StandbyError, match="answers"):
        standby.switch(HostedCluster({**one.urls, "admin": wrong}), two, **DOWN)
    stranger = one.urls["admin"].replace("user=postgres", "user=nobody_here")
    with pytest.raises(StandbyError, match="turned"):
        standby.switch(HostedCluster({"admin": stranger}), two, **DOWN)
    assert role_of(two)[0] == "standby"


def test_target_lost_before_promotion_gives_the_source_back(
    pair: Pair, monkeypatch: pytest.MonkeyPatch
) -> None:
    one, two = pair
    standby.copy(one, two, first=True)

    def cut(_source, target):
        target.close()
        raise psycopg.OperationalError("gone")

    monkeypatch.setattr(standby, "copy_rows", cut)
    with pytest.raises(psycopg.OperationalError):
        standby.switch(one, two)
    assert (role_of(one), role_of(two)) == (("primary", 1), ("standby", 1))
    add(one, "still-works")


def test_a_promotion_that_was_kept_counts_although_the_answer_was_lost(
    pair: Pair, monkeypatch: pytest.MonkeyPatch
) -> None:
    one, two = pair
    standby.copy(one, two, first=True)
    write = standby.write_role

    def kept_then_cut(conn, role, epoch):
        write(conn, role, epoch)
        if role == "primary":
            conn.commit()
            conn.close()

    monkeypatch.setattr(standby, "write_role", kept_then_cut)
    assert standby.switch(one, two)["epoch"] == 2
    assert (role_of(one), role_of(two)) == (("standby", 2), ("primary", 2))


def test_unknown_outcome_leaves_the_source_closed(
    pair: Pair, monkeypatch: pytest.MonkeyPatch
) -> None:
    one, two = pair
    standby.copy(one, two, first=True)
    connect, broken = standby.connect, []

    def cut(_source, target):
        target.close()
        broken.append(True)
        raise psycopg.OperationalError("gone")

    def gone(cluster, **kwargs):
        if broken and cluster is two:
            raise psycopg.OperationalError("gone")
        return connect(cluster, **kwargs)

    monkeypatch.setattr(standby, "copy_rows", cut)
    monkeypatch.setattr(standby, "connect", gone)
    with pytest.raises(StandbyError, match="not known"):
        standby.switch(one, two)
    assert (role_of(one)[0], role_of(two)[0]) == ("standby", "standby")
    # Nobody leads: the one with the newest rows is let back in.
    monkeypatch.undo()
    standby.switch(two, one, **DOWN)
    add(one, "leads-again")
    standby.copy(one, two)


def test_emergency_failback_after_a_planned_switch_can_rejoin(pair: Pair) -> None:
    one, two = pair
    standby.copy(one, two, first=True)
    standby.switch(one, two)
    gone = HostedCluster({"admin": "postgresql:///two?host=/nowhere&user=postgres"})
    assert standby.switch(gone, one, **DOWN)["epoch"] == 3
    standby.rejoin(one, two)
    standby.copy(one, two)


def test_dates_survive_different_date_styles(pair: Pair) -> None:
    one, two = pair
    for cluster, style in ((one, "SQL, MDY"), (two, "SQL, DMY")):
        with cluster.connect("admin", autocommit=True) as conn:
            conn.execute("CREATE TABLE public.days (id int PRIMARY KEY, day date)")
            conn.execute(f"ALTER DATABASE {conn.info.dbname} SET DateStyle = '{style}'")
    with one.connect("admin") as conn:
        conn.execute("INSERT INTO public.days VALUES (1, DATE '2026-02-03')")
    standby.copy(one, two, first=True)
    with two.connect("admin") as conn:
        row = conn.execute("SELECT day = DATE '2026-02-03' FROM public.days").fetchone()
    assert row == (True,)


def test_a_standby_takes_migrations(pair: Pair) -> None:
    one, two = pair
    standby.copy(one, two, first=True)
    with two.connect("admin") as conn:
        conn.execute("SET TRANSACTION READ WRITE")
        conn.execute("DROP TABLE platform.identity_service_clients")
        conn.execute(
            "DELETE FROM public.schema_migrations WHERE name LIKE '%0014%identity%'"
        )
    assert len(migrate(two)) == 1


def test_compare_names_a_table_only_the_target_has(pair: Pair) -> None:
    one, two = pair
    standby.copy(one, two, first=True)
    with two.connect("admin") as conn:
        conn.execute("SET TRANSACTION READ WRITE")
        conn.execute("CREATE TABLE public.extra (id int)")
    assert standby.compare(one, two) == ["public.extra"]


def test_sequences_go_along_and_come_back_with_a_failed_copy(
    pair: Pair, monkeypatch: pytest.MonkeyPatch
) -> None:
    one, two = pair
    for cluster in pair:
        with cluster.connect("admin") as conn:
            conn.execute("CREATE SEQUENCE public.used INCREMENT 5")
            conn.execute("CREATE SEQUENCE public.fresh START 7")
    with one.connect("admin") as conn:
        conn.execute("SELECT nextval('public.used'), nextval('public.used')")
    standby.copy(one, two, first=True)
    assert standby.compare(one, two) == []
    with two.connect("admin") as conn:
        assert standby.sequences(conn) == {
            ("public", "fresh"): 7,
            ("public", "used"): 11,
        }
    with one.connect("admin") as conn:
        conn.execute("SELECT nextval('public.used')")
    monkeypatch.setattr(standby, "write_role", lambda *_: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        standby.copy(one, two)
    with two.connect("admin") as conn:
        assert standby.sequences(conn)["public", "used"] == 11


def test_provision_checks_the_file_before_any_password_changes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    called = []
    monkeypatch.setattr(standby, "provision_server", lambda *_: called.append(1))
    monkeypatch.setenv("MADE_UP", "made-up")
    command = ["provision", "--host", "db.test", "--admin-env", "MADE_UP"]
    for out in (tmp_path / "missing" / "urls.json", tmp_path):
        assert standby.main([*command, "--out", str(out)]) == 1
    assert called == []


def test_recovery_waits_for_a_switch_that_is_under_way(
    pair: Pair, monkeypatch: pytest.MonkeyPatch
) -> None:
    one, two = pair
    standby.copy(one, two, first=True)
    real, seen = standby.copy_rows, []

    def meanwhile(src, dst):
        # Both are standbys now: the moment in which somebody could let the old primary back in.
        with pytest.raises(StandbyError, match="running"):
            standby.switch(two, one, **DOWN)
        seen.append(True)
        return real(src, dst)

    monkeypatch.setattr(standby, "copy_rows", meanwhile)
    standby.switch(one, two)
    assert seen
    assert (role_of(one), role_of(two)) == (("standby", 2), ("primary", 2))


def test_the_same_database_twice_is_refused(pair: Pair) -> None:
    one, two = pair
    standby.copy(one, two, first=True)
    with pytest.raises(StandbyError, match="same database"):
        standby.switch(two, two, **DOWN)
    assert role_of(two)[0] == "standby"


@pytest.mark.parametrize(
    ("text", "down"),
    [
        ("connection refused", True),
        ("connection timeout expired", True),
        ("ERROR:  Your account or project has exceeded the quota.", True),
        ("FATAL:  the database system is starting up", False),
        ("FATAL:  password authentication failed for user x", False),
        ("connection refused\nFATAL:  sorry, too many clients already", False),
        ("failed to resolve host", False),
        ("something new", False),
    ],
)
def test_only_an_outage_counts_as_one(text: str, down: bool) -> None:
    assert standby._is_down(psycopg.OperationalError(text)) is down


def test_the_first_copy_ends_sessions_that_could_still_write(pair: Pair) -> None:
    one, two = pair
    session = two.connect("platform_api", autocommit=True)
    standby.copy(one, two, first=True)
    with pytest.raises(psycopg.OperationalError):
        session.execute("SELECT 1")


def test_a_read_only_database_can_get_new_passwords(server: Cluster) -> None:
    with server.connect("postgres", "postgres", autocommit=True) as conn:
        conn.execute("DROP DATABASE IF EXISTS empire WITH (FORCE)")
        conn.execute("CREATE DATABASE empire OWNER empire_migrator")
        conn.execute("ALTER DATABASE empire SET default_transaction_read_only = on")
    made = ensure_runtime_roles(hosted(server, "empire").urls["admin"], {})
    assert set(made) == set(RUNTIME_ROLES)


def test_a_login_that_slipped_through_cannot_write_on_the_old_primary(
    pair: Pair, monkeypatch: pytest.MonkeyPatch
) -> None:
    one, two = pair
    standby.copy(one, two, first=True)
    real = standby.copy_rows
    late: list[Any] = []
    refused: list[psycopg.Error] = []

    def writes() -> None:
        try:
            add_with(late[0], "too-late")
        except psycopg.Error as error:
            refused.append(error)

    def slipped(src, dst):
        # A session with the old read-write default that no drain has seen.
        conn = one.connect("platform_api")
        conn.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ WRITE")
        conn.commit()
        late.append(conn)
        writer = threading.Thread(target=writes)
        writer.start()
        late.append(writer)
        return real(src, dst)

    monkeypatch.setattr(standby, "copy_rows", slipped)
    standby.switch(one, two)
    late[1].join(timeout=20)
    assert refused
    assert slugs(one) == slugs(two) == set()


def test_a_standby_without_a_whole_copy_cannot_take_over(
    pair: Pair, monkeypatch: pytest.MonkeyPatch
) -> None:
    one, two = pair
    add(one, "alpha")

    def broken(*_: object) -> dict[str, int]:
        raise StandbyError("no")

    monkeypatch.setattr(standby, "copy_rows", broken)
    with pytest.raises(StandbyError):
        standby.copy(one, two, first=True)
    gone = HostedCluster({"admin": "postgresql:///one?host=/nowhere&user=postgres"})
    with pytest.raises(StandbyError, match="never"):
        standby.switch(gone, two, **DOWN)
    monkeypatch.undo()
    standby.copy(one, two)
    assert slugs(two) == {"alpha"}


def test_a_failed_switch_does_not_undo_what_somebody_did_since(pair: Pair) -> None:
    one, two = pair
    standby.copy(one, two, first=True)
    standby.switch(one, two)
    standby.switch(two, one)
    standby.switch(one, two)
    # An older switch (epoch 1 to 2) that broke off now looks at what became of it.
    with pytest.raises(StandbyError, match="not known"):
        standby._settle(one, two, 1, 1)
    assert (role_of(one), role_of(two)) == (("standby", 4), ("primary", 4))


def test_new_passwords_are_saved_before_the_server_gets_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    saved: list[dict[str, str]] = []

    def fails(_admin: str, planned: dict[str, str]) -> None:
        assert saved
        assert saved[-1].items() >= planned.items()
        raise psycopg.OperationalError("gone")

    monkeypatch.setattr(standby, "ensure_runtime_roles", fails)
    with pytest.raises(psycopg.OperationalError):
        standby._finish("db.test", {"empire_migrator": "made-up"}, saved.append)
    assert set(RUNTIME_ROLES) < set(saved[-1])


def test_the_backup_login_reads_everything_and_writes_nothing(
    pair: Pair, server: Cluster, monkeypatch: pytest.MonkeyPatch
) -> None:
    one, _ = pair
    add(one, "alpha")
    monkeypatch.setattr(standby, "DATABASE", "one")
    with one.connect("admin", autocommit=True) as conn:
        standby._backup_role(conn, "made-up")
        standby._backup_role(conn, "made-up-again")
    where = one.urls["admin"].replace("user=postgres", "user=db_backup")
    with psycopg.connect(where) as conn:
        assert conn.execute("SELECT count(*) FROM platform.workspaces").fetchone() == (
            1,
        )
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("UPDATE platform.workspaces SET slug = slug")


def test_the_older_of_two_standbys_cannot_take_over(pair: Pair) -> None:
    one, two = pair
    standby.copy(one, two, first=True)
    with one.connect("admin") as conn:
        standby.write_role(
            conn, "standby", 2
        )  # a switch that broke off after this step
    with pytest.raises(StandbyError, match="newer"):
        standby.switch(one, two, **DOWN)
    assert standby.switch(two, one, **DOWN)["epoch"] == 3


def test_a_rejoined_database_needs_a_copy_before_it_can_lead(pair: Pair) -> None:
    one, two = pair
    standby.copy(one, two, first=True)
    gone = HostedCluster({"admin": "postgresql:///one?host=/nowhere&user=postgres"})
    standby.switch(gone, two, **DOWN)
    standby.rejoin(two, one)
    with pytest.raises(StandbyError, match="never"):
        standby.switch(gone, one, **DOWN)
    standby.copy(two, one)
    assert role_of(one) == ("standby", 2)


def test_an_interrupted_first_copy_still_ends_old_sessions(
    pair: Pair, monkeypatch: pytest.MonkeyPatch
) -> None:
    one, two = pair
    session = two.connect("platform_api", autocommit=True)
    monkeypatch.setattr(standby, "end_other_sessions", lambda *_: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        standby.copy(one, two, first=True)
    monkeypatch.undo()
    standby.copy(one, two)
    with pytest.raises(psycopg.OperationalError):
        session.execute("SELECT 1")


def test_a_waiting_write_is_ended_although_the_answer_to_the_promotion_was_lost(
    pair: Pair, monkeypatch: pytest.MonkeyPatch
) -> None:
    one, two = pair
    standby.copy(one, two, first=True)
    mark, writers, refused = standby.write_role, [], []

    def writes(session: psycopg.Connection) -> None:
        try:
            add_with(session, "too-late")
        except psycopg.Error as error:
            refused.append(error)

    def kept_then_cut(conn, role, epoch):
        mark(conn, role, epoch)
        if role == "primary":
            late = one.connect("platform_api")
            late.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ WRITE")
            late.commit()
            writers.append(threading.Thread(target=writes, args=(late,)))
            writers[0].start()
            conn.commit()
            conn.close()

    monkeypatch.setattr(standby, "write_role", kept_then_cut)
    assert standby.switch(one, two)["epoch"] == 2
    writers[0].join(timeout=20)
    assert refused
    assert slugs(one) == set()


def test_a_failed_switch_ends_sessions_that_would_stay_read_only(
    pair: Pair, monkeypatch: pytest.MonkeyPatch
) -> None:
    one, two = pair
    standby.copy(one, two, first=True)
    pooled = []

    def broken(*_: object) -> dict[str, int]:
        pooled.append(one.connect("platform_api", autocommit=True))
        raise StandbyError("no")

    monkeypatch.setattr(standby, "copy_rows", broken)
    with pytest.raises(StandbyError, match="no"):
        standby.switch(one, two)
    with pytest.raises(psycopg.OperationalError):
        pooled[0].execute("SELECT 1")
    add(one, "still-works")


def test_a_reader_on_the_standby_cannot_hold_up_a_switch(
    pair: Pair, monkeypatch: pytest.MonkeyPatch
) -> None:
    one, two = pair
    standby.copy(one, two, first=True)
    real = standby._same_schema

    def hurried(src, dst) -> None:
        dst.execute("SET LOCAL lock_timeout = '300ms'")
        real(src, dst)

    monkeypatch.setattr(standby, "_same_schema", hurried)
    with two.connect("admin") as reader:
        reader.execute("SELECT count(*) FROM tasks.tasks")
        with pytest.raises(psycopg.errors.LockNotAvailable):
            standby.switch(one, two)
    add(one, "still-works")


def test_provision_keeps_the_passwords_of_an_unfinished_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(standby, "provision_server", lambda *_: 1 / 0)
    monkeypatch.setenv("MADE_UP", "made-up")
    left = tmp_path / "urls.json.new"
    left.write_text("in use")
    command = ["provision", "--host", "db.test", "--admin-env", "MADE_UP"]
    assert standby.main([*command, "--out", str(tmp_path / "urls.json")]) == 1
    assert left.read_text() == "in use"
    left.unlink()
    monkeypatch.setattr(standby, "migration_files", list)
    assert standby.main([*command, "--out", str(tmp_path / "urls.json")]) == 1


def test_a_first_copy_waits_for_no_other_one(pair: Pair) -> None:
    one, two = pair
    with one.connect("admin") as busy:
        standby._lock(busy)  # what a first copy the other way round holds
        with pytest.raises(StandbyError, match="another copy"):
            standby.copy(one, two, first=True)
    assert role_of(one)[0] == role_of(two)[0] == "unmarked"
    standby.copy(one, two, first=True)


def test_a_lock_on_the_old_primary_cannot_hold_up_a_switch(
    pair: Pair, monkeypatch: pytest.MonkeyPatch
) -> None:
    one, two = pair
    standby.copy(one, two, first=True)
    seen: list[str] = []
    real = standby._same_schema

    def look(src, dst) -> None:
        seen.extend(
            c.execute("SELECT current_setting('lock_timeout')").fetchone()[0]
            for c in (src, dst)
        )
        real(src, dst)

    monkeypatch.setattr(standby, "_same_schema", look)
    standby.switch(one, two)
    assert set(seen) == {"15s"}


def test_two_provisions_do_not_share_a_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    out = tmp_path / "urls.json"
    monkeypatch.setenv("MADE_UP", "made-up")
    command = ["provision", "--host", "db.test", "--admin-env", "MADE_UP"]
    command += ["--out", str(out)]
    inner = []

    def slow(*_: object) -> None:
        inner.append(standby.main(command))  # a second run while this one goes on
        raise StandbyError("stopped before any password")

    monkeypatch.setattr(standby, "provision_server", slow)
    assert standby.main(command) == 1
    assert inner == [1]
    assert list(tmp_path.iterdir()) == []


def test_a_routine_copy_never_replaces_a_database_nobody_marked(pair: Pair) -> None:
    one, two = pair
    with one.connect("admin") as conn:
        standby.write_role(conn, "primary", 1)
    add(two, "not-a-standby")
    with pytest.raises(StandbyError, match="--first"):
        standby.copy(one, two)
    assert "not-a-standby" in slugs(two)
    assert role_of(two)[0] == "unmarked"
    standby.copy(one, two, first=True)
    assert role_of(two) == ("standby", 1)


def test_a_migration_during_the_copy_stops_it(
    pair: Pair, monkeypatch: pytest.MonkeyPatch
) -> None:
    one, two = pair
    standby.copy(one, two, first=True)
    real, asked = standby.migrations, []

    def later(conn: psycopg.Connection) -> set[tuple[str, str]]:
        asked.append(conn)
        # source, target, source, target: the last look finds one more on the target
        return real(conn) | ({("9999", "x")} if len(asked) == 4 else set())

    monkeypatch.setattr(standby, "migrations", later)
    with pytest.raises(StandbyError, match="migrations"):
        standby.switch(one, two)
    monkeypatch.undo()
    assert role_of(one)[0] == "primary"
    add(one, "still-works")


def test_a_failed_switch_waits_for_its_own_sessions_to_end(
    pair: Pair, monkeypatch: pytest.MonkeyPatch
) -> None:
    one, two = pair
    standby.copy(one, two, first=True)
    slow: list[threading.Thread] = []
    slow_sessions: list[psycopg.Connection] = []
    real_lock = standby._lock

    def broken(*_: object) -> dict[str, int]:
        # Stands for the server that has not yet noticed that the broken session is gone.
        def let_go() -> None:
            time.sleep(1)
            holder.close()

        for conn in slow_sessions:
            conn.close()
        holder = one.connect("admin")
        real_lock(holder, wait=5)
        slow.append(threading.Thread(target=let_go))
        slow[0].start()
        raise StandbyError("no")

    def remember(conn: psycopg.Connection, wait: float = 0) -> None:
        real_lock(conn, wait)
        slow_sessions.append(conn)

    monkeypatch.setattr(standby, "_lock", remember)
    monkeypatch.setattr(standby, "copy_rows", broken)
    with pytest.raises(StandbyError, match=r"^no$"):
        standby.switch(one, two)
    slow[0].join()
    assert role_of(one)[0] == "primary"
    add(one, "still-works")
