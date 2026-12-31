"""A second database that can take over: copy, compare, switch.

    empire-standby provision --host HOST --port PORT --admin-env NAME --out FILE
    empire-standby provision --neon-project NAME --out FILE
    empire-standby copy    --source RAILWAY_URLS --target NEON_URLS
    empire-standby compare --source RAILWAY_URLS --target NEON_URLS
    empire-standby status  --source RAILWAY_URLS --target NEON_URLS
    empire-standby switch  --source RAILWAY_URLS --target NEON_URLS
                           [--source-is-down --services-are-stopped]

``--source`` and ``--target`` name environment variables, filled by the secret
store. Each holds one database as JSON, ``{"<role>": "<connection URL>"}``; the
role ``admin`` is the one that copies (a superuser, or on Neon the migrator,
which bypasses row-level security). ``provision`` writes that JSON to an
owner-only file for the secret store to take in.

Both databases get their tables, policies and grants from the migrations of this
repository; ``copy`` moves rows only. It works in one transaction on the target:
foreign keys are dropped and user triggers disabled, the rows are loaded, every
table is compared with the source snapshot, and the keys and triggers come back.
Any difference rolls everything back, so the standby is always one whole copy.

``public.database_role`` says which database is the primary. A copy is refused
unless the source is the primary and the target is not, so a stale database can
never overwrite the newer one. ``switch`` makes the old primary read-only first,
copies what is left, and only then lets the standby take writes. Pointing the
services at the new primary is a separate step (docs/runbooks/database-standby.md).
Nothing secret and no row content is ever printed.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psycopg
from psycopg import sql

from empire_platform.devdb import (
    BOOTSTRAP,
    DATABASE,
    AnyCluster,
    HostedCluster,
    migrate,
    migration_files,
    write_private_file,
)
from empire_platform.neon import (
    MIGRATOR,
    RUNTIME_ROLES,
    Neon,
    NeonError,
    ensure_migrator,
    ensure_project,
    ensure_runtime_roles,
    url,
)

ADMIN = "admin"
BACKUP = "db_backup"
STATE = "public.database_role"
# Appended to, never changed (a trigger refuses updates), and most of the bytes: only new rows are sent.
APPEND_ONLY = "platform.authorization_decisions"
APPEND_ONLY_TIME = "decided_at"
# A row can become visible later than its timestamp says (a long transaction): look back this far.
OVERLAP = "1 hour"
COPY_LOCK = 4_120_231  # one copy or switch at a time per target


class StandbyError(RuntimeError):
    pass


@dataclass(frozen=True)
class Table:
    schema: str
    name: str
    columns: tuple[str, ...]

    @property
    def label(self) -> str:
        return f"{self.schema}.{self.name}"

    @property
    def ident(self) -> sql.Composable:
        return sql.Identifier(self.schema, self.name)

    @property
    def cols(self) -> sql.Composable:
        return sql.SQL(", ").join(map(sql.Identifier, self.columns))


def connect(cluster: AnyCluster, **kwargs: Any) -> psycopg.Connection[Any]:
    role = ADMIN
    if isinstance(cluster, HostedCluster):
        if ADMIN not in cluster.urls:
            role = MIGRATOR
        kwargs.setdefault("connect_timeout", 15)
    conn = cluster.connect(role, **kwargs)
    # Text forms must be equal on both sides; a standby is read-only by default, this session is not.
    conn.execute("SET TIME ZONE 'UTC'")
    conn.execute("SET DateStyle = 'ISO, YMD'")
    conn.execute("SET IntervalStyle = 'postgres'")
    conn.execute("SET bytea_output = 'hex'")
    conn.execute("SET extra_float_digits = 1")
    conn.execute("SET search_path = pg_catalog")
    conn.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ WRITE")
    conn.commit()
    return conn


def _run(
    conn: psycopg.Connection[Any],
    statement: sql.SQL | sql.Composed,
    params: tuple[Any, ...] | None = None,
) -> psycopg.Cursor[Any]:
    """Run a statement whose names and literals psycopg.sql has quoted; plain strings do not type-check."""
    # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query -- takes only psycopg sql.SQL and sql.Composed, which quotes identifiers and literals
    return conn.execute(statement, params)


def tables(conn: psycopg.Connection[Any]) -> list[Table]:
    rows = conn.execute(
        """
        SELECT n.nspname, c.relname, array_agg(a.attname::text ORDER BY a.attname)
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0
             AND NOT a.attisdropped AND a.attgenerated = ''
        WHERE c.relkind = 'r' AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
          AND n.nspname || '.' || c.relname NOT IN ('public.schema_migrations', %s)
        GROUP BY 1, 2 ORDER BY 1, 2
        """,
        (STATE,),
    ).fetchall()
    return [Table(s, t, tuple(c)) for s, t, c in rows]


def fingerprint(conn: psycopg.Connection[Any], table: Table) -> tuple[int, str]:
    """Row count and an order-independent hash of every column of every row."""
    row = _run(
        conn,
        sql.SQL(
            "SELECT count(*), coalesce(sum(hashtextextended(ROW({})::text, 0)::numeric), 0)::text FROM {}"
        ).format(table.cols, table.ident),
    ).fetchone()
    assert row is not None
    return row[0], row[1]


def sequences(conn: psycopg.Connection[Any]) -> dict[tuple[str, str], int]:
    """The value each sequence gives next."""
    found = {}
    for schema, name, step in conn.execute(
        "SELECT schemaname, sequencename, increment_by FROM pg_sequences ORDER BY 1, 2"
    ).fetchall():
        row = _run(
            conn,
            sql.SQL("SELECT last_value, is_called FROM {}").format(
                sql.Identifier(schema, name)
            ),
        ).fetchone()
        assert row is not None
        found[schema, name] = row[0] + (step if row[1] else 0)
    return found


def migrations(conn: psycopg.Connection[Any]) -> set[tuple[str, str]]:
    return set(
        conn.execute("SELECT name, sha256 FROM public.schema_migrations").fetchall()
    )


def read_role(conn: psycopg.Connection[Any]) -> tuple[str, int]:
    """(role, epoch); a database nobody marked is ('unmarked', 0)."""
    found = conn.execute("SELECT to_regclass(%s) IS NOT NULL", (STATE,)).fetchone()
    if not found or not found[0]:
        return "unmarked", 0
    row = conn.execute("SELECT role, epoch FROM public.database_role").fetchone()
    return (row[0], row[1]) if row else ("unmarked", 0)


def last_change(conn: psycopg.Connection[Any]) -> str | None:
    """On a standby the time its last whole copy was kept; on a primary the time it took over."""
    if read_role(conn)[0] == "unmarked":
        return None
    row = conn.execute(
        "SELECT to_char(changed_at, 'YYYY-MM-DD HH24:MI:SS') || ' UTC' FROM public.database_role"
    ).fetchone()
    return row[0] if row else None


def write_role(conn: psycopg.Connection[Any], role: str, epoch: int) -> None:
    """Mark the database, and make every new session of a standby read-only."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS public.database_role ("
        " one boolean PRIMARY KEY DEFAULT true CHECK (one),"
        " role text NOT NULL CHECK (role IN ('primary', 'standby')),"
        " epoch bigint NOT NULL, changed_at timestamptz NOT NULL DEFAULT now())"
    )
    conn.execute(
        "INSERT INTO public.database_role (role, epoch) VALUES (%s, %s)"
        " ON CONFLICT (one) DO UPDATE SET role = excluded.role, epoch = excluded.epoch, changed_at = now()",
        (role, epoch),
    )
    _run(
        conn,
        sql.SQL("ALTER DATABASE {} SET default_transaction_read_only = {}").format(
            sql.Identifier(conn.info.dbname),
            sql.SQL("off" if role == "primary" else "on"),
        ),
    )


def end_other_sessions(conn: psycopg.Connection[Any], timeout: float = 15.0) -> int:
    """End the runtime sessions that still have the old read-write default, and wait until they are gone."""
    where = sql.SQL(
        " FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid()"
        " AND backend_start < %s AND usename IN ('platform_api', 'tasks_api', 'tasks_publisher',"
        " 'graph_api', 'platform_monitor', 'identity_api')"
    )
    now = conn.execute("SELECT clock_timestamp()").fetchone()
    ended = len(
        _run(conn, sql.SQL("SELECT pg_terminate_backend(pid)") + where, now).fetchall()
    )
    deadline = time.monotonic() + timeout
    while True:
        conn.commit()  # pg_stat_activity is read afresh in each transaction
        left = _run(conn, sql.SQL("SELECT count(*)") + where, now).fetchone()
        if left and not left[0]:
            return ended
        if time.monotonic() > deadline:
            raise StandbyError("sessions of the old primary did not end")
        time.sleep(0.2)


def _load(
    source: psycopg.Connection[Any],
    target: psycopg.Connection[Any],
    query: sql.Composable,
    params: tuple[Any, ...],
    into: sql.Composable,
) -> None:
    with (
        source.cursor() as read,
        target.cursor() as write,
        read.copy(sql.SQL("COPY ({}) TO STDOUT").format(query), params) as rows,
        write.copy(sql.SQL("COPY {} FROM STDIN").format(into)) as sink,
    ):
        for chunk in rows:
            sink.write(chunk)


def _copy_append_only(
    source: psycopg.Connection[Any], target: psycopg.Connection[Any], table: Table
) -> int | None:
    """Send only the rows the target lacks: how many it then has, None when the tables are not equal."""
    row = _run(
        target,
        sql.SQL("SELECT max({}) - %s::interval FROM {}").format(
            sql.Identifier(APPEND_ONLY_TIME), table.ident
        ),
        (OVERLAP,),
    ).fetchone()
    if row is None or row[0] is None:
        return None
    _run(
        target,
        sql.SQL("CREATE TEMP TABLE new_rows (LIKE {}) ON COMMIT DROP").format(
            table.ident
        ),
    )
    _load(
        source,
        target,
        sql.SQL("SELECT {} FROM {} WHERE {} >= %s").format(
            table.cols, table.ident, sql.Identifier(APPEND_ONLY_TIME)
        ),
        (row[0],),
        sql.SQL("pg_temp.new_rows ({})").format(table.cols),
    )
    _run(
        target,
        sql.SQL(
            "INSERT INTO {} ({}) SELECT {} FROM pg_temp.new_rows ON CONFLICT DO NOTHING"
        ).format(table.ident, table.cols, table.cols),
    )
    ours = fingerprint(source, table)
    return ours[0] if ours == fingerprint(target, table) else None


def _same_schema(
    source: psycopg.Connection[Any], target: psycopg.Connection[Any]
) -> None:
    if migrations(source) != migrations(target):
        raise StandbyError("the databases do not have the same migrations")
    if tables(source) != tables(target):
        raise StandbyError("the databases do not have the same tables and columns")


def copy_rows(
    source: psycopg.Connection[Any], target: psycopg.Connection[Any]
) -> dict[str, int]:
    """Make the target's rows equal to one snapshot of the source; the caller commits.

    Raises before anything is kept when the schemas or the loaded rows differ."""
    source.commit()  # leave any open transaction, so the isolation level can be set
    source.execute(
        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY",
    )
    # Nobody's lock on either side may hold up a switch: give up and roll back instead.
    for conn in (source, target):
        conn.execute("SET LOCAL lock_timeout = '15s'")
    ours = tables(source)
    _same_schema(source, target)

    keys = target.execute(
        "SELECT n.nspname, c.relname, k.conname, pg_get_constraintdef(k.oid)"
        " FROM pg_constraint k JOIN pg_class c ON c.oid = k.conrelid"
        " JOIN pg_namespace n ON n.oid = c.relnamespace"
        " WHERE k.contype = 'f' AND k.conparentid = 0 ORDER BY 1, 2, 3"
    ).fetchall()
    triggers = target.execute(
        "SELECT n.nspname, c.relname, t.tgname, t.tgenabled FROM pg_trigger t"
        " JOIN pg_class c ON c.oid = t.tgrelid JOIN pg_namespace n ON n.oid = c.relnamespace"
        " WHERE NOT t.tgisinternal AND t.tgenabled <> 'D' AND n.nspname !~ '^pg_' ORDER BY 1, 2, 3"
    ).fetchall()
    for schema, name, trigger, _ in triggers:
        _run(
            target,
            sql.SQL("ALTER TABLE {} DISABLE TRIGGER {}").format(
                sql.Identifier(schema, name), sql.Identifier(trigger)
            ),
        )
    for schema, name, key, _ in keys:
        _run(
            target,
            sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(
                sql.Identifier(schema, name), sql.Identifier(key)
            ),
        )

    counts: dict[str, int] = {}
    for table in ours:
        count = (
            _copy_append_only(source, target, table)
            if table.label == APPEND_ONLY
            else None
        )
        if count is None:
            _run(target, sql.SQL("TRUNCATE {}").format(table.ident))
            _load(
                source,
                target,
                sql.SQL("SELECT {} FROM {}").format(table.cols, table.ident),
                (),
                sql.SQL("{} ({})").format(table.ident, table.cols),
            )
            mine = fingerprint(source, table)
            if mine != fingerprint(target, table):
                raise StandbyError(f"{table.label}: the copy differs from the source")
            count = mine[0]
        counts[table.label] = count

    for (schema, name), value in sequences(source).items():
        # Unlike setval, a restart is undone with the rest of the transaction.
        _run(
            target,
            sql.SQL("ALTER SEQUENCE {} RESTART WITH {}").format(
                sql.Identifier(schema, name), sql.Literal(value)
            ),
        )
    for schema, name, key, definition in keys:
        _run(
            target,
            sql.SQL("ALTER TABLE {} ADD CONSTRAINT {} {}").format(
                sql.Identifier(schema, name),
                sql.Identifier(key),
                sql.SQL(definition),  # PostgreSQL's own text of the constraint
            ),
        )
    modes = {"O": "ENABLE", "A": "ENABLE ALWAYS", "R": "ENABLE REPLICA"}
    for schema, name, trigger, enabled in triggers:
        _run(
            target,
            sql.SQL("ALTER TABLE {} {} TRIGGER {}").format(
                sql.Identifier(schema, name),
                sql.SQL(modes[enabled]),
                sql.Identifier(trigger),
            ),
        )
    # One that was applied since the first look may have changed rows that were just replaced.
    _same_schema(source, target)
    return counts


def _lock(conn: psycopg.Connection[Any], wait: float = 0) -> None:
    deadline = time.monotonic() + wait
    while True:
        row = conn.execute("SELECT pg_try_advisory_lock(%s)", (COPY_LOCK,)).fetchone()
        conn.commit()
        if row and row[0]:
            return
        if time.monotonic() >= deadline:
            raise StandbyError("another copy or switch is running")
        time.sleep(0.2)


def _same_database(a: psycopg.Connection[Any], b: psycopg.Connection[Any]) -> bool:
    question = "SELECT system_identifier, current_database() FROM pg_control_system()"
    return a.execute(question).fetchone() == b.execute(question).fetchone()


def copy(source: AnyCluster, target: AnyCluster, *, first: bool = False) -> dict:
    """Refresh the standby from the primary. ``first`` also accepts a database nobody marked."""
    started = time.monotonic()
    with connect(source) as src, connect(target) as dst:
        if _same_database(src, dst):
            raise StandbyError("source and target are the same database")
        _lock(dst)
        if first:  # a first copy the other way round would mark the same two databases
            _lock(src)
        (role, epoch), (other, other_epoch) = read_role(src), read_role(dst)
        if first and role == other == "unmarked":
            src.commit()
            write_role(src, "primary", 1)
            src.commit()
            role, epoch = "primary", 1
        if other == "unmarked" and not first:
            raise StandbyError(
                "refused: the target is unmarked, so it may be another database in use; a new standby needs"
                " --first, which replaces every row it has"
            )
        if role != "primary" or other == "primary" or other_epoch > epoch:
            raise StandbyError(
                f"refused: the source is {role} (epoch {epoch}), the target is {other} (epoch {other_epoch})"
            )
        if (
            not other_epoch
        ):  # new, given back by `rejoin`, or a first copy that broke off
            # Sessions from before the mark could still write, and the next copy would drop their rows.
            # Epoch 0 says that it holds no copy yet, so it cannot take over.
            _same_schema(src, dst)
            write_role(dst, "standby", 0)
            dst.commit()
            end_other_sessions(dst)
        counts = copy_rows(src, dst)
        write_role(dst, "standby", epoch)
        dst.commit()
    return {
        "tables": len(counts),
        "rows": sum(counts.values()),
        "seconds": round(time.monotonic() - started, 1),
    }


def compare(source: AnyCluster, target: AnyCluster) -> list[str]:
    """The tables whose rows differ now; empty means equal."""
    with connect(source) as src, connect(target) as dst:
        for conn in (src, dst):
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        if migrations(src) != migrations(dst):
            return ["public.schema_migrations"]
        ours, theirs = tables(src), {t.label: t for t in tables(dst)}
        differ = [
            t.label
            for t in ours
            if theirs.get(t.label) != t or fingerprint(src, t) != fingerprint(dst, t)
        ]
        differ += sorted(set(theirs) - {t.label for t in ours})
        if sequences(src) != sequences(dst):
            differ.append("sequences")
        return differ


# What a database that cannot be reached looks like; anything else is no proof that it is down.
OUT_OF_REACH = (
    "connection refused",
    "timeout expired",
    "no route to host",
    "network is unreachable",
    "no such file or directory",
    "server closed the connection",
    "connection reset",
)


def _is_down(error: psycopg.OperationalError) -> bool:
    text = str(error).lower()
    answers = [x for x in text.splitlines() if "fatal:" in x or "error:" in x]
    # A server that answers is up, except Neon's gateway for a project out of free hours.
    if any("exceeded" not in x or "quota" not in x for x in answers):
        return False
    return bool(answers) or any(words in text for words in OUT_OF_REACH)


def _reach(source: AnyCluster) -> psycopg.Connection[Any] | None:
    """A session on the source, or None when it is down for every role.

    Every role is tried: an old key of one of them does not mean the others cannot write."""
    roles = list(source.urls) if isinstance(source, HostedCluster) else [ADMIN]
    for role in roles:
        try:
            source.connect(role, connect_timeout=5).close()
        except psycopg.OperationalError as error:
            if not _is_down(error):
                raise StandbyError(
                    f"refused: the source turned {role} away, which does not show that it is down"
                ) from None
        else:
            try:
                return connect(source)
            except psycopg.OperationalError:
                raise StandbyError(
                    f"refused: the source answers {role}, so it is not down"
                ) from None
    return None


def _take_over(source: AnyCluster, target: AnyCluster) -> int:
    """Promote the standby when nothing else leads; the locks stay until that is kept."""
    with connect(target) as dst:
        _lock(dst)
        role, epoch = read_role(dst)
        if role != "standby":
            raise StandbyError(f"refused: the target is {role}, not a standby")
        if not epoch:
            raise StandbyError("refused: the target never got a whole copy")
        src = _reach(source)
        try:
            if src is not None:
                if _same_database(src, dst):
                    raise StandbyError("source and target are the same database")
                _lock(src)  # a switch between the two holds it while both are standbys
                old, old_epoch = read_role(src)
                if old != "standby":
                    raise StandbyError(
                        "the source answers: switch without --source-is-down, or two databases take writes"
                    )
                if old_epoch > epoch:
                    raise StandbyError(
                        "refused: both are standbys and the source has the newer rows; exchange the two names"
                    )
            write_role(dst, "primary", epoch + 1)
            dst.commit()
        finally:
            if src is not None:
                src.close()
    return epoch + 1


def _settle(
    source: AnyCluster, target: AnyCluster, epoch: int, target_epoch: int
) -> bool:
    """After a switch broke off: did the target take over? If it did not, the source takes writes again.

    Asked on new connections, since a broken one is a usual reason to be here."""
    try:
        with connect(target) as dst, connect(source) as src:
            # Free only when the broken sessions, and any commit they were in, have ended. The server
            # needs a moment for that after we closed them.
            _lock(dst, wait=15)
            _lock(src, wait=15)
            now, old = read_role(dst), read_role(src)
            if now == ("primary", epoch + 1):
                return True
            # Give the source back only when nobody else changed anything since.
            if now != ("standby", target_epoch) or old not in (
                ("standby", epoch + 1),
                ("primary", epoch),
            ):
                raise StandbyError("changed meanwhile")
            write_role(src, "primary", epoch)
    except (psycopg.Error, StandbyError):
        raise StandbyError(
            "the switch broke off and it is not known which database leads: both may refuse writes;"
            " see `status` and the runbook"
        ) from None
    return False


def _end_late_sessions(source: AnyCluster) -> None:
    try:
        with connect(source) as src:
            end_other_sessions(src)
    except (psycopg.Error, StandbyError) as error:
        print(
            f"warning: could not end the last sessions of the old primary ({type(error).__name__})",
            file=sys.stderr,
        )


def _fence(source: AnyCluster) -> psycopg.Connection[Any]:
    """Hold off every write to the source until this connection closes.

    A login that was under way during the change to read-only may still have the old default. Whatever it
    writes waits for these locks, where the next ``end_other_sessions`` finds and ends it. What stays open:
    a server process that froze between reading that default and showing itself, for as long as the whole
    switch takes. Stop the services first where even that is too much."""
    conn = connect(source)
    try:
        conn.execute("SET LOCAL lock_timeout = '15s'")
        for table in tables(conn):
            _run(conn, sql.SQL("LOCK TABLE {} IN SHARE MODE").format(table.ident))
    except BaseException:
        conn.close()
        raise
    return conn


def switch(
    source: AnyCluster,
    target: AnyCluster,
    *,
    source_is_down: bool = False,
    services_are_stopped: bool = False,
) -> dict:
    """Let the standby take over. With ``source_is_down`` the last copy is all there is."""
    started = time.monotonic()
    if source_is_down:
        if not services_are_stopped:
            raise StandbyError(
                "refused: from here nobody can see whether a service still reaches the source; stop the"
                " services that write to it, then add --services-are-stopped"
            )
        epoch = _take_over(source, target)
        return {
            "epoch": epoch,
            "last_copy_only": True,
            "seconds": round(time.monotonic() - started, 1),
        }
    ended, counts = 0, {}
    dst = connect(target)
    src = fence = None
    begun = False
    try:
        _lock(dst)
        role, epoch = read_role(dst)
        if role != "standby":
            raise StandbyError(f"refused: the target is {role}, not a standby")
        src = connect(source)
        if _same_database(src, dst):
            raise StandbyError("source and target are the same database")
        _lock(src)
        old, old_epoch = read_role(src)
        if old != "primary" or epoch > old_epoch:
            raise StandbyError(f"refused: the source is {old} (epoch {old_epoch})")
        # First no more writes on the old primary, then the last rows, then writes on the new one.
        # The old one already gets the new epoch, so if it must take over again it counts on from there.
        begun = True
        write_role(src, "standby", old_epoch + 1)
        src.commit()
        ended = end_other_sessions(src)
        fence = _fence(source)
        ended += end_other_sessions(src)
        counts = copy_rows(src, dst)
        write_role(dst, "primary", old_epoch + 1)
        dst.commit()
        src.commit()
        ended += end_other_sessions(src)
    except BaseException:
        for conn in (dst, src):
            if conn is not None:
                conn.close()
        promoted = False
        try:
            promoted = begun and _settle(source, target, old_epoch, epoch)
        finally:
            # While the fence still stands: what waits behind it must not write once it falls. When the
            # source leads again this ends the sessions that began while it was read-only and would stay so.
            if begun:
                _end_late_sessions(source)
        if not promoted:
            raise
    finally:
        for conn in (dst, src, fence):
            if conn is not None:
                conn.close()
    return {
        "epoch": old_epoch + 1,
        "last_copy_only": False,
        "ended_sessions": ended,
        "rows": sum(counts.values()),
        "seconds": round(time.monotonic() - started, 1),
    }


def rejoin(source: AnyCluster, target: AnyCluster) -> None:
    """Make an old primary that came back a standby again: its writes stop here.

    Rows it took after the last copy are lost by the next ``copy``; look at them first."""
    with connect(source) as src, connect(target) as dst:
        _lock(dst)
        _lock(src)
        (role, epoch), (other, other_epoch) = read_role(src), read_role(dst)
        if role != "primary" or other_epoch >= epoch:
            raise StandbyError(
                f"refused: the source is {role} (epoch {epoch}), the target is {other} (epoch {other_epoch})"
            )
        # Epoch 0: its rows are not a copy of the new primary, so it cannot take over before the next one.
        write_role(dst, "standby", 0)
        dst.commit()
        end_other_sessions(dst)


Save = Callable[[dict[str, str]], None]


def _backup_role(conn: psycopg.Connection[Any], key: str) -> None:
    """The nightly backup's login: reads every row, writes nothing."""
    present = conn.execute(
        "SELECT 1 FROM pg_roles WHERE rolname = %s", (BACKUP,)
    ).fetchone()
    _run(
        conn,
        sql.SQL(
            "{} ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE BYPASSRLS INHERIT PASSWORD {}"
        ).format(
            sql.SQL("ALTER" if present else "CREATE"),
            sql.Identifier(BACKUP),
            sql.Literal(key),
        ),
    )
    _run(
        conn,
        sql.SQL("GRANT pg_read_all_data TO {}").format(sql.Identifier(BACKUP)),
    )
    _run(
        conn,
        sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
            sql.Identifier(DATABASE), sql.Identifier(BACKUP)
        ),
    )


def provision_server(host: str, port: int, password: str, save: Save) -> HostedCluster:
    """Roles, grants and tables on an empty PostgreSQL server we are superuser of."""
    where = f"{host}:{port}"
    admin = url(where, "postgres", password)
    with psycopg.connect(
        re.sub(rf"/{DATABASE}\?", "/postgres?", admin), autocommit=True
    ) as conn:
        conn.execute(BOOTSTRAP.read_text(encoding="utf-8"))
        if not conn.execute(
            "SELECT 1 FROM pg_database WHERE datname = %s", (DATABASE,)
        ).fetchone():
            _run(
                conn,
                sql.SQL("CREATE DATABASE {} OWNER {}").format(
                    sql.Identifier(DATABASE), sql.Identifier(MIGRATOR)
                ),
            )
        migrator_key, backup_key = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        urls = {
            ADMIN: admin,
            MIGRATOR: url(where, MIGRATOR, migrator_key),
            BACKUP: url(where, BACKUP, backup_key),
        }
        save(urls)
        _backup_role(conn, backup_key)
        _run(
            conn,
            # As on Neon: the token rotation looks up its workspace as this role.
            sql.SQL("ALTER ROLE {} BYPASSRLS PASSWORD {}").format(
                sql.Identifier(MIGRATOR), sql.Literal(migrator_key)
            ),
        )
    return _finish(where, urls, save)


def provision_neon(neon: Neon, name: str, region: str, save: Save) -> HostedCluster:
    """The same on a Neon project, where the migrator is the strongest role we have."""
    project, branch, host = ensure_project(neon, name, region)
    return _finish(
        host,
        {MIGRATOR: url(host, MIGRATOR, ensure_migrator(neon, project, branch))},
        save,
    )


def _finish(where: str, urls: dict[str, str], save: Save) -> HostedCluster:
    """Give every runtime role a new key, then apply the migrations.

    The keys are saved before the server gets them: a step that fails later locks nobody out."""
    planned = {
        role: url(where, role, secrets.token_urlsafe(32)) for role in RUNTIME_ROLES
    }
    cluster = HostedCluster({**urls, **planned})
    save(cluster.urls)
    ensure_runtime_roles(urls.get(ADMIN, urls[MIGRATOR]), planned)
    migrate(cluster)
    return cluster


def from_variable(name: str) -> HostedCluster:
    """The database whose URLs are in this environment variable."""
    try:
        urls = json.loads(os.environ.get(name) or "null")
    except ValueError:
        urls = None
    if not isinstance(urls, dict) or MIGRATOR not in urls:
        raise StandbyError(f"{name} does not hold the URLs of a database")
    return HostedCluster({str(role): str(value) for role, value in urls.items()})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="empire-standby", description=(__doc__ or "").splitlines()[0]
    )
    sub = parser.add_subparsers(dest="command", required=True)
    make = sub.add_parser("provision")
    make.add_argument("--host")
    make.add_argument("--port", type=int, default=5432)
    make.add_argument(
        "--admin-env",
        metavar="NAME",
        help="name of the environment variable with the superuser's password",
    )
    make.add_argument("--neon-project", metavar="NAME", help="with NEON_API_KEY set")
    make.add_argument("--region", default="aws-ap-southeast-1")
    make.add_argument("--out", type=Path, required=True)
    for name in ("copy", "compare", "status", "switch", "rejoin"):
        command = sub.add_parser(name)
        command.add_argument("--source", required=True, metavar="NAME")
        command.add_argument("--target", required=True, metavar="NAME")
        if name == "copy":
            command.add_argument("--first", action="store_true")
        if name == "switch":
            command.add_argument("--source-is-down", action="store_true")
            command.add_argument(
                "--services-are-stopped",
                action="store_true",
                help="you made sure that no service can still write to the source",
            )
    args = parser.parse_args(argv)

    try:
        if args.command == "provision":
            if bool(args.host) == bool(args.neon_project):
                raise StandbyError("give either --host or --neon-project")
            name = "NEON_API_KEY" if args.neon_project else args.admin_env
            key = os.environ.get(name or "", "")
            if not key:
                raise StandbyError(f"{name or '--admin-env'} is not set")
            # Find out that the file cannot be written before any password changes, not after.
            if args.out.is_dir():
                raise StandbyError("--out is a folder")
            waiting = args.out.with_name(args.out.name + ".new")
            if waiting.exists():
                raise StandbyError(
                    f"{waiting} is of a run that still goes on, or that did not finish and may hold the"
                    " passwords in use; store or move it first"
                )
            if not BOOTSTRAP.is_file() or not migration_files():
                raise StandbyError(
                    "the SQL files are not here: run this from a checkout, not from an installed package"
                )
            try:
                waiting.touch(mode=0o600, exist_ok=False)
            except FileExistsError:
                raise StandbyError(f"another run just made {waiting}") from None

            def save(urls: dict[str, str]) -> None:
                write_private_file(waiting, json.dumps(urls))

            try:
                made = (
                    provision_neon(Neon(key), args.neon_project, args.region, save)
                    if args.neon_project
                    else provision_server(args.host, args.port, key, save)
                )
            except BaseException:
                if waiting.stat().st_size:
                    print(
                        f"not finished: passwords that may already be in use are in {waiting}",
                        file=sys.stderr,
                    )
                else:  # no password was made yet
                    waiting.unlink()
                raise
            save(made.urls)
            os.replace(waiting, args.out)
            print(json.dumps({"provisioned": True}))
            return 0
        source, target = from_variable(args.source), from_variable(args.target)
        if args.command == "copy":
            print(json.dumps(copy(source, target, first=args.first)))
        elif args.command == "switch":
            print(
                json.dumps(
                    switch(
                        source,
                        target,
                        source_is_down=args.source_is_down,
                        services_are_stopped=args.services_are_stopped,
                    )
                )
            )
        elif args.command == "rejoin":
            rejoin(source, target)
            print(json.dumps({"rejoined": True}))
        elif args.command == "status":
            for name, cluster in (("source", source), ("target", target)):
                try:
                    with connect(cluster) as conn:
                        role, epoch = read_role(conn)
                        at = last_change(conn)
                    print(json.dumps({name: role, "epoch": epoch, "at": at}))
                except psycopg.OperationalError:
                    print(json.dumps({name: "does not answer"}))
        else:
            differ = compare(source, target)
            print(json.dumps({"equal": not differ, "differ": differ}))
            return 1 if differ else 0
    except (StandbyError, NeonError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    except OSError as error:
        print(f"error: {type(error).__name__}", file=sys.stderr)
        return 1
    except psycopg.Error as error:
        # Never the server's text: it can quote a row or a connection string.
        print(
            f"error: {type(error).__name__} {error.sqlstate or ''}".rstrip(),
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
