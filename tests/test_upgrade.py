"""A database of an earlier release, with rows in it, upgrades in place.

The other tests build a new database, where every migration runs on empty tables.
"""

from __future__ import annotations

import uuid
from datetime import date

import pytest
from conftest import local_test_cluster, use_workspace

from empire_platform import devdb
from empire_platform.devdb import bootstrap, migrate

# The migration files each release shipped (from git): 0009 added tenancy, 0012 bound approvals.
TASKS_AND_GRAPH = (
    "1001",
    "1002",
    "1003",
    "1004",
    "1005",
    "2001",
    "2002",
    "2003",
    "2004",
    "2005",
    "3001",
    "3002",
)
RELEASES = {
    "before tenancy (0008)": [f"{n:04}" for n in range(1, 9)],
    "before approval binding (0009)": [f"{n:04}" for n in range(1, 10)],
}


@pytest.mark.parametrize("platform", RELEASES.values(), ids=RELEASES.keys())
def test_rows_survive_the_upgrade_and_numbering_goes_on(monkeypatch, platform):
    every = devdb.migration_files()
    shipped = [p for p in every if p.name[:4] in (*platform, *TASKS_AND_GRAPH)]
    assert len(shipped) == len(platform) + len(TASKS_AND_GRAPH)

    with local_test_cluster() as cluster:
        bootstrap(cluster)
        monkeypatch.setattr(devdb, "migration_files", lambda: shipped)
        assert len(migrate(cluster)) == len(shipped)

        ws, owner, approval = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        with cluster.connect("platform_api") as conn:
            use_workspace(conn, ws)
            conn.execute(
                "INSERT INTO platform.identities (id, kind, display_name) VALUES (%s, 'human', 'owner')",
                (owner,),
            )
            conn.execute(
                "INSERT INTO platform.workspaces (id, slug, name, owner_identity_id) VALUES (%s, 'old', 'Old', %s)",
                (ws, owner),
            )
            conn.execute(
                "INSERT INTO platform.memberships (workspace_id, identity_id) VALUES (%s, %s)",
                (ws, owner),
            )
            conn.execute(
                "INSERT INTO platform.approvals (id, workspace_id, requested_action, approver_identity_id, decision, decided_at)"
                " VALUES (%s, %s, 'tasks.task:delete', %s, 'approved', now())",
                (approval, ws, owner),
            )
            conn.commit()
        with cluster.connect("tasks_api") as conn:
            use_workspace(conn, ws)
            for title, number in (("imported", 41), ("new in the old release", None)):
                conn.execute(
                    "INSERT INTO tasks.tasks (workspace_id, title, legacy_id, tags, due_date, status)"
                    " VALUES (%s, %s, %s, '{a,b}', '2026-12-31', 'blocked')",
                    (ws, title, number),
                )
            conn.commit()

        monkeypatch.setattr(devdb, "migration_files", lambda: every)
        applied = migrate(cluster)
        assert sorted(applied) == sorted(p.name for p in every if p not in shipped)
        assert migrate(cluster) == []

        with cluster.connect("tasks_api") as conn:
            use_workspace(conn, ws)
            rows = conn.execute(
                "SELECT legacy_id, title, tags, due_date, status FROM tasks.tasks ORDER BY legacy_id"
            ).fetchall()
            old = (["a", "b"], date(2026, 12, 31), "blocked")
            assert rows == [
                (41, "imported", *old),
                (42, "new in the old release", *old),
            ]
            added = conn.execute(
                "INSERT INTO tasks.tasks (workspace_id, title) VALUES (%s, 'after') RETURNING legacy_id",
                (ws,),
            ).fetchone()
            assert added == (43,)
        with cluster.connect("platform_api") as conn:
            use_workspace(conn, ws)
            kept = conn.execute(
                "SELECT decision, consumed_at FROM platform.approvals WHERE id = %s",
                (approval,),
            ).fetchone()
            assert kept == ("approved", None)
