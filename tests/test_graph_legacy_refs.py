"""A task link that names its target by the old id reaches the record the cell publishes (migration 2014)."""

from __future__ import annotations

import json
import uuid

import pytest
from conftest import create_workspace, use_workspace
from graph_service.consumer import GraphConsumer
from graph_world import event

from empire_platform.devdb import MIGRATION_DIRS

MIGRATION = MIGRATION_DIRS[2] / "2014_legacy_refs.sql"
READ = [
    "tasks.task:read",
    "goals.goal:read",
    "projects.project:read",
    "projects.portfolio-context:read",
    "roles-skills.skill:read",
]


@pytest.fixture
def ws(cluster):
    with cluster.connect("platform_api") as conn:
        return create_workspace(conn, f"legacy-{uuid.uuid4().hex[:8]}", READ)


@pytest.fixture
def number():
    """Node urns are global and the cluster is shared, so every test takes an id of its own."""
    return uuid.uuid4().int % 10**12


def send(cluster, ws, type_, subject, payload):
    return GraphConsumer(lambda: cluster.connect("graph_api"))(
        event(ws.id, type_, subject, payload)
    )


def link(cluster, ws, target, relation="supports-goal"):
    task = f"empire:tasks:task:{uuid.uuid4()}"
    send(cluster, ws, "tasks.task.created", task, {"title": "Task", "version": 1})
    out = send(
        cluster,
        ws,
        "tasks.task.linked",
        task,
        {"relation": relation, "target_ref": target, "version": 2},
    )
    assert out == "edge"
    return task


def neighbors(cluster, ws, urn):
    with cluster.connect("graph_api") as conn:
        use_workspace(conn, ws.id)
        rows = conn.execute(
            "SELECT urn, relation, direction FROM graph.neighbors(%s, %s)",
            (urn, ws.owner),
        ).fetchall()
    return {tuple(row) for row in rows}


@pytest.mark.parametrize(
    ("published", "linked", "relation"),
    [
        ("goals:goal", "goals:goal", "supports-goal"),
        ("projects:project", "projects:project", "belongs-to"),
        ("projects:portfolio-context", "projects:context", "related-to"),
        ("roles-skills:skill", "roles-skills:skill", "related-to"),
    ],
)
def test_old_reference_reaches_the_record(
    cluster, ws, number, published, linked, relation
):
    cell, type_ = published.split(":")
    record = f"empire:{published}:{number}"
    send(cluster, ws, f"{cell}.{type_}.created", record, {"title": "R", "version": 1})
    task = link(cluster, ws, f"empire:{linked}:legacy-{number}", relation)
    assert (task, relation, "in") in neighbors(cluster, ws, record)
    assert (record, relation, "out") in neighbors(cluster, ws, task)


def test_a_link_stored_before_the_record_arrived_is_found_too(cluster, ws, number):
    goal = f"empire:goals:goal:{number}"
    task = link(cluster, ws, f"empire:goals:goal:legacy-{number}")
    assert neighbors(cluster, ws, task) == set()
    send(cluster, ws, "goals.goal.created", goal, {"title": "Goal", "version": 1})
    assert neighbors(cluster, ws, task) == {(goal, "supports-goal", "out")}


def test_the_migration_fills_in_nodes_that_were_there_before(cluster, ws, number):
    """Undo the migration as its header says, store data, then apply it again."""
    goal = f"empire:goals:goal:{number}"
    with cluster.connect("empire_migrator") as conn:
        conn.execute("DROP TRIGGER nodes_alias_legacy_ref ON graph.nodes")
        conn.execute("DROP FUNCTION graph.alias_legacy_ref(), graph.legacy_ref(text)")
        conn.commit()
    send(cluster, ws, "goals.goal.created", goal, {"title": "Goal", "version": 1})
    task = link(cluster, ws, f"empire:goals:goal:legacy-{number}")
    assert neighbors(cluster, ws, goal) == set()  # what the graph shows today
    with cluster.connect("empire_migrator") as conn:
        conn.execute(MIGRATION.read_text(encoding="utf-8"))
        conn.commit()
    assert neighbors(cluster, ws, goal) == {(task, "supports-goal", "in")}
    with cluster.connect("postgres") as conn:
        forced = conn.execute(
            "SELECT bool_and(relforcerowsecurity) FROM pg_class"
            " WHERE oid IN ('graph.nodes'::regclass, 'graph.aliases'::regclass)"
        ).fetchone()
    assert forced == (True,)


def test_other_records_get_no_alias(cluster, ws, number):
    send(
        cluster,
        ws,
        "habits.habit.created",
        f"empire:habits:habit:{number}",
        {"title": "Habit", "version": 1},
    )
    with cluster.connect("postgres") as conn:
        rows = conn.execute(
            "SELECT alias_urn FROM graph.aliases WHERE urn = %s",
            (f"empire:habits:habit:{number}",),
        ).fetchall()
    assert rows == [], json.dumps(rows)
