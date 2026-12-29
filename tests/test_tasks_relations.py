"""Read filters, stats, links, assignments, role suggestions, and task types.

These are what the SQLite-era readers used; each must respect the caller's
workspace and the narrow write permissions.
"""

from __future__ import annotations

import json
import uuid
from datetime import date, timedelta
from pathlib import Path

import pytest
from conftest import add_member, create_workspace, delegate
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator, FormatChecker
from tasks_api.app import create_app
from tasks_api.auth import TokenVerifier

from empire_platform.devtoken import key_pair, mint
from empire_platform.permissions import TASKS_OWNER

ISSUER = "empire-relations-test"
GOAL = "empire:goals:goal:legacy-7"


@pytest.fixture(scope="module")
def setup(cluster, tmp_path_factory):
    private_pem, public_pem = key_pair(tmp_path_factory.mktemp("rel-keys"))
    client = TestClient(
        create_app(
            lambda: cluster.connect("tasks_api"), TokenVerifier(public_pem, ISSUER)
        )
    )
    with cluster.connect("platform_api") as conn:
        suffix = uuid.uuid4().hex[:8]
        ws = create_workspace(conn, f"rel-{suffix}", list(TASKS_OWNER))
        bot = add_member(conn, ws, "router", "automation")
        reader = delegate(conn, ws, ws.owner, bot, ["tasks.task:read"])
        router = delegate(
            conn,
            ws,
            ws.owner,
            bot,
            [
                "tasks.task:read",
                "tasks.assignment:write",
                "tasks.suggestion:write",
                "tasks.link:write",
            ],
        )
        other = create_workspace(conn, f"rel-other-{suffix}", list(TASKS_OWNER))
        conn.commit()

    def headers(sub=None, workspace=None, delegation=None):
        return {
            "Authorization": "Bearer "
            + mint(
                private_pem,
                sub=sub or ws.owner,
                ws=workspace or ws.id,
                delegation=delegation,
                obo=ws.owner if delegation else None,
                issuer=ISSUER,
            )
        }

    owner = headers()
    today = date.today()
    made = {}
    for key, body in {
        "a": {
            "title": "Write 100% report",
            "project": "alpha",
            "priority": 1,
            "due_date": str(today - timedelta(days=2)),
        },
        "b": {
            "title": "Review",
            "description": "book dev loop",
            "project": "alpha",
            "priority": 3,
            "due_date": str(today + timedelta(days=3)),
        },
        "c": {"title": "Other", "project": "beta", "category": "ops", "priority": 2},
    }.items():
        made[key] = client.post("/v1/tasks", json=body, headers=owner).json()
    child = client.post(
        "/v1/tasks",
        json={"title": "Child", "parent_task_id": made["a"]["id"]},
        headers=owner,
    ).json()
    made["child"] = child
    client.post(f"/v1/tasks/{made['c']['id']}/complete", headers=owner)
    return (
        client,
        headers,
        owner,
        made,
        {"bot": bot, "reader": reader, "router": router, "other": other},
    )


def numbers(response):
    assert response.status_code == 200, response.text
    return sorted(t["number"] for t in response.json()["items"])


def test_filters_match_the_legacy_queries(setup):
    client, _, owner, made, _ = setup
    a, b, c, child = (made[k]["number"] for k in ("a", "b", "c", "child"))
    today = date.today()

    def get(**params):
        return numbers(client.get("/v1/tasks", params=params, headers=owner))

    assert get(project="alpha") == [a, b]
    assert get(priority_max=2) == [a, c]
    assert get(due_from=str(today), due_before=str(today + timedelta(days=7))) == [b]
    assert get(numbers=[a, c, 999999]) == [a, c]
    assert get(parent=a) == [child]
    assert get(q="book DEV") == [b]
    assert get(q="100%") == [a]  # wildcards in the query are literal
    assert get(q="_") == []
    assert get(status=["done"], category="ops") == [c]
    assert get(no_external_source=True, numbers=[a]) == [a]
    assert (
        client.get(f"/v1/tasks/{made['child']['id']}", headers=owner).json()[
            "parent_number"
        ]
        == a
    )


def test_stats_count_and_group(setup):
    client, _, owner, _made, _ = setup
    stats = client.get(
        "/v1/tasks/stats",
        params={"group_by": "project", "project": "alpha"},
        headers=owner,
    ).json()
    assert stats["total"] == 2
    assert stats["groups"] == [{"key": "alpha", "count": 2}]
    by_status = client.get(
        "/v1/tasks/stats", params={"group_by": "status"}, headers=owner
    ).json()
    assert {g["key"]: g["count"] for g in by_status["groups"]} == {"todo": 3, "done": 1}
    assert (
        client.get(
            "/v1/tasks/stats", params={"group_by": "title"}, headers=owner
        ).status_code
        == 422
    )


def test_links_list_by_task_and_target_and_keep_attributes(setup):
    client, _, owner, made, _ = setup
    task = made["a"]
    link = {"relation": "supports-goal", "target_type": "goal", "target_ref": GOAL}
    client.post(
        f"/v1/tasks/{task['id']}/links",
        json={**link, "attributes": {"link_type": "primary"}},
        headers=owner,
    )
    client.post(
        f"/v1/tasks/{task['id']}/links", json=link, headers=owner
    )  # no attributes: keep stored ones
    items = client.get(
        "/v1/task-links", params={"target_ref": GOAL}, headers=owner
    ).json()["items"]
    assert [(i["task_number"], i["attributes"]) for i in items] == [
        (task["number"], {"link_type": "primary"})
    ]
    assert (
        client.get(
            "/v1/task-links", params={"task": made["b"]["number"]}, headers=owner
        ).json()["items"]
        == []
    )
    client.post(
        f"/v1/tasks/{task['id']}/links",
        json={**link, "attributes": {"link_type": "support"}},
        headers=owner,
    )
    items = client.get(
        "/v1/task-links", params={"task": task["number"]}, headers=owner
    ).json()["items"]
    assert items[0]["attributes"] == {"link_type": "support"}


def test_assignments_are_idempotent_and_need_their_permission(setup):
    client, headers, _owner, made, ids = setup
    task = made["b"]
    body = {
        "assignee_type": "role",
        "assignee_ref": "role.engineer",
        "assignee_name": "Engineer",
    }
    router = headers(sub=ids["bot"], delegation=ids["router"])
    reader = headers(sub=ids["bot"], delegation=ids["reader"])
    assert (
        client.put(
            f"/v1/tasks/{task['id']}/assignments", json=body, headers=reader
        ).status_code
        == 403
    )
    first = client.put(
        f"/v1/tasks/{task['id']}/assignments", json=body, headers=router
    ).json()
    second = client.put(
        f"/v1/tasks/{task['id']}/assignments", json=body, headers=router
    ).json()
    assert (first["outcome"], second["outcome"]) == ("created", "unchanged")
    items = client.get(
        "/v1/task-assignments", params={"assignee_type": "role"}, headers=reader
    ).json()["items"]
    assert [(i["task_number"], i["assignee_ref"]) for i in items] == [
        (task["number"], "role.engineer")
    ]
    # The router cannot change the task itself.
    assert (
        client.patch(
            f"/v1/tasks/{task['id']}", json={"title": "x"}, headers=router
        ).status_code
        == 403
    )


def test_role_suggestions_upsert_review_and_compare_and_set(setup):
    client, headers, owner, made, ids = setup
    task = made["a"]
    router = headers(sub=ids["bot"], delegation=ids["router"])
    suggestion = {
        "role_id": "role.writer",
        "source_registry": "docs/ROLE-TASK-ROUTING.yaml",
        "confidence": "high",
        "match_reason": "title mentions report",
    }

    def put(body):
        return client.put(
            f"/v1/tasks/{task['id']}/role-suggestions", json=body, headers=router
        ).json()

    assert put(suggestion)["outcome"] == "created"
    assert put(suggestion)["outcome"] == "unchanged"
    review = {
        "role_id": "role.writer",
        "source_registry": suggestion["source_registry"],
        "review_status": "accepted",
        "expected_status": "suggested",
    }

    def patch(body):
        return client.patch(
            f"/v1/tasks/{task['id']}/role-suggestions", json=body, headers=router
        ).json()

    assert patch(review)["outcome"] == "updated"
    assert patch(review)["outcome"] == "unchanged"  # no longer 'suggested'
    # A later resync with new evidence keeps the accepted decision.
    assert (
        put({**suggestion, "match_reason": "also in project"})["outcome"] == "updated"
    )
    items = client.get(
        "/v1/task-role-suggestions", params={"review_status": "accepted"}, headers=owner
    ).json()["items"]
    assert [(i["task_number"], i["role_id"], i["match_reason"]) for i in items] == [
        (task["number"], "role.writer", "also in project")
    ]


def test_task_types_and_other_workspaces_see_nothing(setup, cluster):
    client, headers, owner, _made, ids = setup
    assert client.get("/v1/task-types", headers=owner).status_code == 200
    outsider = headers(sub=ids["other"].owner, workspace=ids["other"].id)
    for path, params in [
        ("/v1/tasks", {}),
        ("/v1/task-links", {}),
        ("/v1/task-assignments", {}),
        ("/v1/task-role-suggestions", {}),
        ("/v1/task-types", {}),
    ]:
        assert (
            client.get(path, params=params, headers=outsider).json()["items"] == []
        ), path
    assert client.get("/v1/tasks/stats", headers=outsider).json()["total"] == 0


def test_relation_writes_publish_events(setup, cluster):
    _, _, _, made, _ = setup
    with cluster.connect("postgres") as conn:
        types = {
            row[0]
            for row in conn.execute(
                "SELECT type FROM tasks.outbox WHERE subject = ANY(%s)",
                ([f"empire:tasks:task:{made[k]['id']}" for k in ("a", "b")],),
            )
        }
    assert {
        "tasks.task.linked",
        "tasks.task.assigned",
        "tasks.task.role-suggested",
    } <= types


def test_withdrawals_remove_only_what_is_asked(setup):
    client, headers, owner, made, ids = setup
    task = made["b"]
    router = headers(sub=ids["bot"], delegation=ids["router"])
    link = {
        "relation": "related-to",
        "target_type": "skill",
        "target_ref": "empire:roles-skills:skill:legacy-11",
    }
    client.post(f"/v1/tasks/{task['id']}/links", json=link, headers=router)
    params = {"relation": link["relation"], "target_ref": link["target_ref"]}
    assert (
        client.delete(
            f"/v1/tasks/{task['id']}/links", params=params, headers=router
        ).json()["outcome"]
        == "removed"
    )
    assert (
        client.delete(
            f"/v1/tasks/{task['id']}/links", params=params, headers=router
        ).json()["outcome"]
        == "absent"
    )
    registry = "docs/ROLE-TASK-ROUTING.yaml"
    for role in ("role.a", "role.b"):
        client.put(
            f"/v1/tasks/{task['id']}/role-suggestions",
            headers=router,
            json={
                "role_id": role,
                "source_registry": registry,
                "confidence": "low",
                "match_reason": "x",
            },
        )
    client.patch(
        f"/v1/tasks/{task['id']}/role-suggestions",
        headers=router,
        json={
            "role_id": "role.b",
            "source_registry": registry,
            "review_status": "accepted",
        },
    )

    def withdraw(role):
        return client.delete(
            f"/v1/tasks/{task['id']}/role-suggestions",
            headers=router,
            params={
                "role_id": role,
                "source_registry": registry,
                "only_status": "suggested",
            },
        ).json()["outcome"]

    assert (withdraw("role.a"), withdraw("role.b")) == (
        "removed",
        "absent",
    )  # the accepted one stays
    left = client.get(
        "/v1/task-role-suggestions",
        params={"task": task["number"], "source_registry": registry},
        headers=owner,
    ).json()["items"]
    assert [i["role_id"] for i in left] == ["role.b"]
    reader = headers(sub=ids["bot"], delegation=ids["reader"])
    assert (
        client.delete(
            f"/v1/tasks/{task['id']}/links", params=params, headers=reader
        ).status_code
        == 403
    )


def test_unlink_retracts_the_graph_edge(setup, cluster):
    from graph_world import run_publisher

    client, _, owner, made, _ = setup
    task = made["c"]
    link = {
        "relation": "supports-goal",
        "target_type": "goal",
        "target_ref": "empire:goals:goal:legacy-9",
    }
    client.post(f"/v1/tasks/{task['id']}/links", json=link, headers=owner)
    run_publisher(cluster)
    client.delete(
        f"/v1/tasks/{task['id']}/links",
        params={"relation": link["relation"], "target_ref": link["target_ref"]},
        headers=owner,
    )
    run_publisher(cluster)
    with cluster.connect("postgres") as conn:
        retracted = conn.execute(
            "SELECT retracted_at IS NOT NULL FROM graph.edges WHERE from_urn = %s AND to_urn = %s",
            (task["urn"], link["target_ref"]),
        ).fetchall()
    assert retracted == [(True,)]


def test_reopening_clears_completion(setup):
    client, _, owner, _, _ = setup
    task = client.post("/v1/tasks", json={"title": "Reopen me"}, headers=owner).json()
    client.post(f"/v1/tasks/{task['id']}/complete", headers=owner)
    reopened = client.patch(
        f"/v1/tasks/{task['id']}", json={"status": "todo"}, headers=owner
    ).json()
    assert reopened["status"] == "todo"
    assert reopened["completed_at"] is None
    key = f"/v1/tasks/external/probe/{uuid.uuid4().hex[:8]}"
    assert client.put(
        key, json={"title": "Upstream", "status": "done"}, headers=owner
    ).json()["task"]["completed_at"]
    again = client.put(
        key, json={"title": "Upstream", "status": "in_progress"}, headers=owner
    ).json()["task"]
    assert again["status"] == "in_progress"
    assert again["completed_at"] is None


def test_external_identity_is_set_once(setup):
    client, _, owner, _, _ = setup
    first = client.post("/v1/tasks", json={"title": "Pushed out"}, headers=owner).json()
    other = client.post("/v1/tasks", json={"title": "Another"}, headers=owner).json()
    ref = f"td-{uuid.uuid4().hex[:8]}"

    def put(task, ext):
        return client.put(
            f"/v1/tasks/{task['id']}/external-identity",
            json={"source": "todoist", "external_id": ext},
            headers=owner,
        )

    bound = put(first, ref)
    assert bound.status_code == 200
    assert (
        bound.json()["external_source"],
        bound.json()["external_id"],
    ) == ("todoist", ref)
    assert put(first, ref).status_code == 200  # same identity: no-op
    assert put(first, "different").status_code == 409  # already bound
    assert put(other, ref).status_code == 409  # identity used by another task
    found = client.get(f"/v1/tasks/external/todoist/{ref}", headers=owner).json()
    assert found["id"] == first["id"]


def test_upsert_with_if_match_never_clobbers_a_newer_edit(setup):
    client, _, owner, _, _ = setup
    key = f"/v1/tasks/external/probe/{uuid.uuid4().hex[:8]}"
    task = client.put(key, json={"title": "Remote v1"}, headers=owner).json()["task"]
    seen = task["version"]
    client.patch(
        f"/v1/tasks/{task['id']}", json={"title": "Edited locally"}, headers=owner
    )
    stale = client.put(
        key, json={"title": "Remote v2"}, headers={**owner, "If-Match": str(seen)}
    )
    assert stale.status_code == 412
    current = client.get(f"/v1/tasks/{task['id']}", headers=owner).json()
    assert current["title"] == "Edited locally"
    fresh = client.put(
        key,
        json={"title": "Remote v2"},
        headers={**owner, "If-Match": str(current["version"])},
    )
    assert fresh.status_code == 200
    assert fresh.json()["task"]["title"] == "Remote v2"
    missing = f"/v1/tasks/external/probe/{uuid.uuid4().hex[:8]}"
    assert (
        client.put(
            missing, json={"title": "x"}, headers={**owner, "If-Match": "1"}
        ).status_code
        == 412
    )
    assert (
        client.get(
            missing.replace("/v1/tasks/external", "/v1/tasks/external"), headers=owner
        ).status_code
        == 404
    )


def test_dependencies_are_idempotent_and_validated(setup):
    client, headers, owner, made, ids = setup
    a, b = made["a"], made["b"]

    def put(task, body):
        return client.put(
            f"/v1/tasks/{task['id']}/dependencies", json=body, headers=owner
        )

    assert put(b, {"depends_on": a["number"]}).json()["outcome"] == "created"
    assert put(b, {"depends_on": a["number"]}).json()["outcome"] == "unchanged"
    assert put(b, {"depends_on": b["number"]}).status_code == 422  # no self dependency
    assert put(b, {"depends_on": 999999}).status_code == 422
    items = client.get(
        "/v1/task-dependencies", params={"task": b["number"]}, headers=owner
    ).json()["items"]
    assert items == [
        {
            "task_number": b["number"],
            "depends_on_number": a["number"],
            "dependency_type": "finish_to_start",
        }
    ]
    reader = headers(sub=ids["bot"], delegation=ids["reader"])
    assert put.__call__
    assert (
        client.put(
            f"/v1/tasks/{a['id']}/dependencies",
            json={"depends_on": b["number"]},
            headers=reader,
        ).status_code
        == 403
    )


def test_decision_queue_lists_what_waits_for_a_person(setup, cluster):
    client, headers, owner, _made, ids = setup
    router = headers(sub=ids["bot"], delegation=ids["router"])
    reader = headers(sub=ids["bot"], delegation=ids["reader"])
    registry = "docs/ROLE-TASK-ROUTING.yaml"

    def new(**body):
        made = client.post("/v1/tasks", json=body, headers=owner)
        assert made.status_code == 201, made.text
        return made.json()

    routed = new(title="Queue: needs a role")
    blocked = new(
        title="Queue: stuck",
        status="blocked",
        notes="Pick the vendor",
        external_url="https://example.test/issue/1",
    )
    for role in ("role.a", "role.b"):
        client.put(
            f"/v1/tasks/{routed['id']}/role-suggestions",
            headers=router,
            json={
                "role_id": role,
                "source_registry": registry,
                "confidence": "high",
                "match_reason": f"title names {role}",
            },
        )

    def queue(caller=owner, **params):
        response = client.get("/v1/decision-queue", params=params, headers=caller)
        assert response.status_code == 200, response.text
        return response.json()["items"]

    def side_effects():
        with cluster.connect("postgres") as conn:
            return conn.execute(
                "SELECT (SELECT count(*) FROM tasks.outbox), (SELECT count(*) FROM platform.executions),"
                " (SELECT count(*) FROM platform.approvals), (SELECT count(*) FROM platform.delegations),"
                " (SELECT max(version) FROM tasks.tasks WHERE id = ANY(%s::uuid[])),"
                " (SELECT max(updated_at) FROM tasks.task_role_suggestions WHERE task_id = %s)",
                ([routed["id"], blocked["id"]], routed["id"]),
            ).fetchone()

    before = side_effects()
    mine = [routed["number"], blocked["number"]]
    pending = [i for i in queue() if i["task_number"] in mine]
    assert [
        (i["kind"], i["status"], i["requested_action"], i["role_id"]) for i in pending
    ] == [
        ("role-review", "pending", "review-role-suggestion", "role.a"),
        ("role-review", "pending", "review-role-suggestion", "role.b"),
        ("blocked-task", "pending", "unblock-task", None),
    ]
    first, second, stuck = pending
    assert first["reason"] == "title names role.a"
    assert first["evidence_ref"] == registry
    assert first["decision"] is None
    assert (first["task_id"], first["task_urn"], first["task_title"]) == (
        routed["id"],
        routed["urn"],
        "Queue: needs a role",
    )
    assert stuck == {
        "id": f"blocked-task:{blocked['id']}",
        "kind": "blocked-task",
        "status": "pending",
        "decision": None,
        "requested_action": "unblock-task",
        "reason": "Pick the vendor",
        "evidence_ref": "https://example.test/issue/1",
        "role_id": None,
        "task_id": blocked["id"],
        "task_urn": blocked["urn"],
        "task_number": blocked["number"],
        "task_title": "Queue: stuck",
        "task_status": "blocked",
        "updated_at": stuck["updated_at"],
    }
    # A delegated reader sees the same queue; filters narrow it.
    assert [
        i["id"] for i in queue(reader, task=routed["number"], kind="role-review")
    ] == [first["id"], second["id"]]
    assert [i["id"] for i in queue(kind="blocked-task", task=blocked["number"])] == [
        stuck["id"]
    ]
    assert [i["id"] for i in queue(task=routed["number"], limit=1, offset=1)] == [
        second["id"]
    ]
    assert queue(task=999_999_999) == []
    assert queue(task=routed["number"], status="decided") == []
    assert (
        client.get(
            "/v1/decision-queue", params={"status": "granted"}, headers=owner
        ).status_code
        == 422
    )
    # Reading the queue did nothing: no execution, event, approval, delegation, task or review change.
    assert side_effects() == before

    # A review keeps the identifier and moves the item from the queue to the history;
    # a resync with new evidence keeps the identifier too.
    client.patch(
        f"/v1/tasks/{routed['id']}/role-suggestions",
        headers=router,
        json={
            "role_id": "role.a",
            "source_registry": registry,
            "review_status": "dismissed",
        },
    )
    client.put(
        f"/v1/tasks/{routed['id']}/role-suggestions",
        headers=router,
        json={
            "role_id": "role.b",
            "source_registry": registry,
            "confidence": "low",
            "match_reason": "resynced",
        },
    )
    assert [(i["id"], i["reason"]) for i in queue(task=routed["number"])] == [
        (second["id"], "resynced")
    ]
    history = queue(task=routed["number"], status="decided")
    assert [
        (i["status"], i["decision"], i["role_id"], i["reason"], i["evidence_ref"])
        for i in history
    ] == [("decided", "dismissed", "role.a", "title names role.a", registry)]
    dismissed = history[0]["id"]
    assert dismissed.startswith(first["id"] + "@")
    assert [i["id"] for i in queue(task=routed["number"], status="all")] == [
        dismissed,
        second["id"],
    ]

    # The history outlives the row's status: a reopened review is pending again under its own
    # identifier and its earlier decision stays; a second decision and a withdrawal keep both.
    def review(status):
        done = client.patch(
            f"/v1/tasks/{routed['id']}/role-suggestions",
            headers=router,
            json={
                "role_id": "role.a",
                "source_registry": registry,
                "review_status": status,
            },
        )
        assert done.status_code == 200, done.text

    review("suggested")
    assert [i["id"] for i in queue(task=routed["number"])] == [
        first["id"],
        second["id"],
    ]
    assert [i["id"] for i in queue(task=routed["number"], status="decided")] == [
        dismissed
    ]
    review("accepted")
    review("accepted")  # nothing changes, so nothing is added to the history
    withdrawn = client.delete(
        f"/v1/tasks/{routed['id']}/role-suggestions",
        params={"role_id": "role.a", "source_registry": registry},
        headers=router,
    )
    assert withdrawn.json() == {"outcome": "removed"}
    history = queue(task=routed["number"], status="decided")
    assert sorted((i["decision"], i["id"] == dismissed) for i in history) == [
        ("accepted", False),
        ("dismissed", True),
    ]
    assert all(i["id"].startswith(first["id"] + "@") for i in history)
    assert [i["id"] for i in queue(task=routed["number"])] == [second["id"]]
    for huge in (2**63, 10**30):
        assert (
            client.get(
                "/v1/decision-queue", params={"offset": huge}, headers=owner
            ).status_code
            == 422
        )
    assert queue(offset=2**63 - 1) == []

    # Archived tasks are left out unless asked for; a task that is no longer blocked leaves the queue.
    archived = client.post(
        f"/v1/tasks/{routed['id']}/archive", json={"reason": "done"}, headers=owner
    )
    assert archived.status_code == 200, archived.text
    assert queue(task=routed["number"], status="all") == []
    assert len(queue(task=routed["number"], status="all", include_archived=True)) == 3
    moved = client.patch(
        f"/v1/tasks/{blocked['id']}", json={"status": "in_progress"}, headers=owner
    )
    assert moved.status_code == 200, moved.text
    assert queue(task=blocked["number"], status="all") == []


def test_role_decisions_from_put_and_patch_follow_the_event_contract(setup, cluster):
    client, headers, owner, _made, ids = setup
    router = headers(sub=ids["bot"], delegation=ids["router"])
    task = client.post(
        "/v1/tasks", json={"title": "Queue: decided on arrival"}, headers=owner
    ).json()
    suggestion = {"role_id": "role.c", "source_registry": "docs/ROLES.yaml"}
    path = f"/v1/tasks/{task['id']}/role-suggestions"
    put = client.put(
        path,
        headers=router,
        json={
            **suggestion,
            "confidence": "high",
            "match_reason": "named in the title",
            "review_status": "accepted",
        },
    )
    assert put.json() == {"outcome": "created"}
    patched = client.patch(
        path, headers=router, json={**suggestion, "review_status": "dismissed"}
    )
    assert patched.json() == {"outcome": "updated"}
    withdrawn = client.delete(path, params=suggestion, headers=router)
    assert withdrawn.json() == {"outcome": "removed"}

    with cluster.connect("postgres") as conn:
        events = [
            json.loads(row[0])
            for row in conn.execute(
                "SELECT row_to_json(o)::text FROM tasks.outbox o"
                " WHERE subject = %s AND type = 'tasks.task.role-suggested' ORDER BY occurred_at, id",
                (task["urn"],),
            )
        ]
    contract = Path(__file__).parents[1] / "contracts/tasks/v1/event.schema.json"
    schema = json.loads(contract.read_text(encoding="utf-8"))
    checker = Draft202012Validator(schema, format_checker=FormatChecker())
    for event in events:
        checker.validate(event)
    decisions = [event["payload"].get("decision") for event in events]
    assert [d and d["review_status"] for d in decisions] == [
        "accepted",
        "dismissed",
        None,
    ]
    assert decisions[0]["suggestion_id"] == decisions[1]["suggestion_id"]
    history = client.get(
        "/v1/decision-queue",
        params={"task": task["number"], "status": "all"},
        headers=owner,
    ).json()["items"]
    seen = sorted((i["decision"], i["reason"], i["evidence_ref"]) for i in history)
    assert seen == [
        ("accepted", "named in the title", "docs/ROLES.yaml"),
        ("dismissed", "named in the title", "docs/ROLES.yaml"),
    ]


def test_decision_history_keeps_earlier_reviews_and_outlives_the_task(setup, cluster):
    client, headers, owner, _made, ids = setup
    router = headers(sub=ids["bot"], delegation=ids["router"])
    registry = "docs/ROLES.yaml"
    task = client.post(
        "/v1/tasks", json={"title": "Queue: reviewed before events"}, headers=owner
    ).json()
    path = f"/v1/tasks/{task['id']}/role-suggestions"

    def history():
        response = client.get(
            "/v1/decision-queue",
            params={"task": task["number"], "status": "decided"},
            headers=owner,
        )
        assert response.status_code == 200, response.text
        return response.json()["items"]

    def decisions():
        return sorted((i["role_id"], i["decision"]) for i in history())

    # Reviews from before decision events were written: the row holds the only record.
    earlier = [
        ("role.p", "accepted"),
        ("role.q", "accepted"),
        ("role.r", "dismissed"),
        ("role.s", "accepted"),
    ]
    for role, status in earlier:
        made = client.put(
            path,
            headers=router,
            json={
                "role_id": role,
                "source_registry": registry,
                "confidence": "high",
                "match_reason": f"names {role}",
                "review_status": status,
            },
        )
        assert made.json() == {"outcome": "created"}
    with cluster.connect("postgres") as conn:
        conn.execute("DELETE FROM tasks.outbox WHERE subject = %s", (task["urn"],))
        conn.commit()
    assert decisions() == earlier
    decided_at = {i["role_id"]: i["updated_at"] for i in history()}
    first_ids = {i["role_id"]: i["id"] for i in history()}
    assert all(i.endswith("@0") for i in first_ids.values())

    # Reopened, decided again, withdrawn: the earlier decision stays each time.
    def review(role, status):
        done = client.patch(
            path,
            headers=router,
            json={
                "role_id": role,
                "source_registry": registry,
                "review_status": status,
            },
        )
        assert done.json() == {"outcome": "updated"}, done.text

    # A resync with new evidence keeps the reason and time the decision was made with.
    resynced = client.put(
        path,
        headers=router,
        json={
            "role_id": "role.s",
            "source_registry": registry,
            "confidence": "low",
            "match_reason": "resynced",
        },
    )
    assert resynced.json() == {"outcome": "updated"}
    assert [
        (i["id"], i["reason"], i["updated_at"])
        for i in history()
        if i["role_id"] == "role.s"
    ] == [(first_ids["role.s"], "names role.s", decided_at["role.s"])]

    review("role.p", "suggested")
    assert decisions() == earlier
    # The event written late carries the time of the decision.
    kept = {i["role_id"]: i["updated_at"] for i in history()}
    assert kept["role.p"] == decided_at["role.p"]
    review("role.q", "dismissed")
    assert decisions() == sorted([*earlier, ("role.q", "dismissed")])
    withdrawn = client.delete(
        path, params={"role_id": "role.r", "source_registry": registry}, headers=router
    )
    assert withdrawn.json() == {"outcome": "removed"}
    assert decisions() == sorted([*earlier, ("role.q", "dismissed")])
    review("role.p", "accepted")  # the late event is written once
    everything = sorted([*earlier, ("role.p", "accepted"), ("role.q", "dismissed")])
    assert decisions() == everything

    # The late event never changes the identifier the decision had before it.
    assert {
        i["role_id"]: i["id"] for i in history() if i["id"].endswith("@0")
    } == first_ids

    # Deleting the task keeps every decision under its identifier, and shows the task as it
    # last was: renamed and completed after the reviews, not as it was when an event was written.
    renamed = client.patch(
        f"/v1/tasks/{task['id']}",
        json={"title": "Queue: renamed after the reviews"},
        headers=owner,
    )
    assert renamed.status_code == 200, renamed.text
    completed = client.post(f"/v1/tasks/{task['id']}/complete", headers=owner)
    assert completed.status_code == 200, completed.text
    task = completed.json()
    before = history()
    deleted = client.delete(f"/v1/tasks/{task['id']}", headers=owner)
    assert deleted.status_code == 204, deleted.text
    after = history()
    assert decisions() == everything
    assert sorted(i["id"] for i in after) == sorted(i["id"] for i in before)
    assert len({i["id"] for i in after}) == len(after)
    assert {
        (
            i["task_id"],
            i["task_number"],
            i["task_title"],
            i["task_status"],
            i["task_urn"],
        )
        for i in after
    } == {(task["id"], task["number"], task["title"], "done", task["urn"])}
    pending = client.get(
        "/v1/decision-queue", params={"task": task["number"]}, headers=owner
    )
    assert pending.json()["items"] == []

    # A task deleted while archived stays out of the history unless archived ones are asked for.
    shelved = client.post(
        "/v1/tasks", json={"title": "Queue: archived, then deleted"}, headers=owner
    ).json()
    made = client.put(
        f"/v1/tasks/{shelved['id']}/role-suggestions",
        headers=router,
        json={
            "role_id": "role.p",
            "source_registry": registry,
            "confidence": "high",
            "match_reason": "names role.p",
            "review_status": "accepted",
        },
    )
    assert made.json() == {"outcome": "created"}
    archived = client.post(
        f"/v1/tasks/{shelved['id']}/archive", json={"reason": "done"}, headers=owner
    )
    assert archived.status_code == 200, archived.text
    assert client.delete(f"/v1/tasks/{shelved['id']}", headers=owner).status_code == 204
    for include_archived, count in ((False, 0), (True, 1)):
        seen = client.get(
            "/v1/decision-queue",
            params={
                "task": shelved["number"],
                "status": "all",
                "include_archived": include_archived,
            },
            headers=owner,
        )
        assert len(seen.json()["items"]) == count
    too_big = client.get("/v1/decision-queue", params={"task": 2**63}, headers=owner)
    assert too_big.status_code == 422

    with cluster.connect("postgres") as conn:
        events = [
            json.loads(row[0])
            for row in conn.execute(
                "SELECT row_to_json(o)::text FROM tasks.outbox o WHERE subject = %s",
                (task["urn"],),
            )
        ]
    contract = Path(__file__).parents[1] / "contracts/tasks/v1/event.schema.json"
    checker = Draft202012Validator(
        json.loads(contract.read_text(encoding="utf-8")), format_checker=FormatChecker()
    )
    for event in events:
        checker.validate(event)


def test_decision_queue_is_closed_to_other_workspaces_and_callers_without_read(setup):
    client, headers, owner, _made, ids = setup
    task = client.post(
        "/v1/tasks",
        json={"title": "Queue: private", "status": "blocked"},
        headers=owner,
    ).json()
    mine = client.get(
        "/v1/decision-queue", params={"task": task["number"]}, headers=owner
    ).json()["items"]
    assert [i["id"] for i in mine] == [f"blocked-task:{task['id']}"]
    outsider = headers(sub=ids["other"].owner, workspace=ids["other"].id)
    for params in ({}, {"status": "all"}, {"task": task["number"]}):
        seen = client.get("/v1/decision-queue", params=params, headers=outsider)
        assert (seen.status_code, seen.json()["items"]) == (200, []), params
    # A member with no delegation holds no read permission; no token gets no answer at all.
    assert (
        client.get("/v1/decision-queue", headers=headers(sub=ids["bot"])).status_code
        == 403
    )
    assert client.get("/v1/decision-queue").status_code == 401
