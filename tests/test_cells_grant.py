"""FL-015: ``empire-cells grant`` gives a cell's permissions to the owner role of a workspace.

Workspaces are created in the throwaway test database with made-up slugs.
"""

from __future__ import annotations

import uuid

import pytest
from conftest import Workspace, create_workspace, has_permission, new_id, use_workspace

from empire_platform import cells
from empire_platform.permissions import (
    CELL_OWNERS,
    DECISIONS_OWNER,
    HABITS_OWNER,
    TASKS_OWNER,
)


@pytest.fixture
def grants(cluster, monkeypatch):
    monkeypatch.setattr(cells, "default_cluster", lambda: cluster)


def make(cluster, *permissions: str) -> tuple[str, Workspace]:
    slug = f"grant-{uuid.uuid4().hex[:10]}"
    with cluster.connect("platform_api") as conn:
        workspace = create_workspace(conn, slug, list(permissions))
        conn.commit()
    return slug, workspace


def owner_permissions(cluster, workspace: Workspace) -> list[str]:
    with cluster.connect("platform_api") as conn:
        use_workspace(conn, workspace.id)
        rows = conn.execute(
            "SELECT permission::text FROM platform.role_permissions WHERE role_id = %s ORDER BY permission::text",
            (workspace.owner_role,),
        ).fetchall()
    return [row[0] for row in rows]


def grant(capsys, slug: str, cell: str, *extra: str) -> tuple[int, str, str]:
    code = cells.main(["grant", "--workspace", slug, "--cell", cell, *extra])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_adds_the_cell_permissions_the_owner_role_lacks_and_lists_them(
    cluster, grants, capsys
):
    slug, workspace = make(cluster, *TASKS_OWNER)
    code, out, _ = grant(capsys, slug, "decisions")
    assert code == 0
    assert out.startswith(
        f"decisions: added {len(DECISIONS_OWNER)} owner permissions ("
    )
    for permission in DECISIONS_OWNER:
        assert permission in out
    assert owner_permissions(cluster, workspace) == sorted(
        {*TASKS_OWNER, *DECISIONS_OWNER}
    )


def test_the_owner_can_use_a_permission_only_after_it_is_granted(
    cluster, grants, capsys
):
    slug, workspace = make(cluster, *TASKS_OWNER)
    permission = HABITS_OWNER[0]
    with cluster.connect("platform_api") as conn:
        use_workspace(conn, workspace.id)
        assert has_permission(conn, workspace.owner, permission) is False
    grant(capsys, slug, "habits")
    with cluster.connect("platform_api") as conn:
        use_workspace(conn, workspace.id)
        assert has_permission(conn, workspace.owner, permission) is True


def test_a_second_run_adds_nothing_and_does_not_double_the_rows(
    cluster, grants, capsys
):
    slug, workspace = make(cluster, *TASKS_OWNER)
    grant(capsys, slug, "decisions")
    before = owner_permissions(cluster, workspace)
    code, out, _ = grant(capsys, slug, "decisions")
    assert (code, out) == (0, "decisions: added 0 owner permissions\n")
    assert owner_permissions(cluster, workspace) == before
    assert len(before) == len(set(before))


def test_adds_only_what_is_missing_when_some_are_there(cluster, grants, capsys):
    slug, workspace = make(cluster, *DECISIONS_OWNER[:2])
    _, out, _ = grant(capsys, slug, "decisions")
    assert f"added {len(DECISIONS_OWNER) - 2} owner permissions" in out
    for have in DECISIONS_OWNER[:2]:
        assert have not in out
    assert owner_permissions(cluster, workspace) == sorted(DECISIONS_OWNER)


def test_dry_run_says_what_it_would_add_and_changes_nothing(cluster, grants, capsys):
    slug, workspace = make(cluster, *TASKS_OWNER)
    before = owner_permissions(cluster, workspace)
    code, out, _ = grant(capsys, slug, "decisions", "--dry-run")
    assert code == 0
    assert out.startswith(
        f"decisions: would add {len(DECISIONS_OWNER)} owner permissions ("
    )
    assert owner_permissions(cluster, workspace) == before
    # A real run afterwards still has everything to add.
    _, real, _ = grant(capsys, slug, "decisions")
    assert f"added {len(DECISIONS_OWNER)} owner permissions" in real


def test_an_unknown_workspace_stops_with_code_2_and_writes_nothing(
    cluster, grants, capsys
):
    _, workspace = make(cluster, *TASKS_OWNER)
    before = owner_permissions(cluster, workspace)
    code, out, err = grant(capsys, f"nope-{uuid.uuid4().hex[:6]}", "decisions")
    assert (code, out) == (2, "")
    assert err.startswith("unknown workspace nope-")
    assert owner_permissions(cluster, workspace) == before


def test_a_workspace_without_an_owner_role_stops_the_command(cluster, grants):
    slug, workspace = make(cluster, *TASKS_OWNER)
    with cluster.connect("postgres") as conn:
        conn.execute(
            "DELETE FROM platform.membership_roles WHERE workspace_id = %s",
            (workspace.id,),
        )
        conn.execute(
            "DELETE FROM platform.role_permissions WHERE workspace_id = %s",
            (workspace.id,),
        )
        conn.execute(
            "DELETE FROM platform.roles WHERE workspace_id = %s", (workspace.id,)
        )
        conn.commit()
    with pytest.raises(SystemExit, match="workspace has no owner role"):
        cells.main(["grant", "--workspace", slug, "--cell", "decisions"])


def test_only_the_owner_role_of_the_named_workspace_changes(cluster, grants, capsys):
    slug, workspace = make(cluster, *TASKS_OWNER)
    _, other = make(cluster, *TASKS_OWNER)
    with cluster.connect("platform_api") as conn:
        use_workspace(conn, workspace.id)
        reader = new_id(conn)
        conn.execute(
            "INSERT INTO platform.roles (id, workspace_id, name) VALUES (%s, %s, 'reader')",
            (reader, workspace.id),
        )
        conn.commit()
    grant(capsys, slug, "decisions")
    assert owner_permissions(cluster, other) == sorted(TASKS_OWNER)
    with cluster.connect("platform_api") as conn:
        use_workspace(conn, workspace.id)
        count = conn.execute(
            "SELECT count(*) FROM platform.role_permissions WHERE role_id = %s",
            (reader,),
        ).fetchone()[0]
    assert count == 0


def test_a_cell_that_does_not_exist_is_refused_before_the_database_is_touched(
    cluster, monkeypatch, capsys
):
    def never():
        raise AssertionError("the database must not be opened")

    monkeypatch.setattr(cells, "default_cluster", never)
    with pytest.raises(SystemExit) as stopped:
        cells.main(["grant", "--workspace", "owner", "--cell", "not-a-cell"])
    assert stopped.value.code == 2
    assert "invalid choice" in capsys.readouterr().err


@pytest.mark.parametrize("cell", sorted(CELL_OWNERS))
def test_every_cell_can_be_granted_to_a_fresh_owner(cell, cluster, grants, capsys):
    """A permission name the database does not know would fail the insert; none may."""
    slug, workspace = make(cluster)
    code, out, _ = grant(capsys, slug, cell)
    assert code == 0, out
    assert owner_permissions(cluster, workspace) == sorted(CELL_OWNERS[cell])
