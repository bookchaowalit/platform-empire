"""Lookup by task number, many at once, and pages in both directions."""

from __future__ import annotations

import psycopg
import pytest
from fastapi.testclient import TestClient
from tasks_api.app import create_app
from tasks_api.auth import TokenVerifier
from test_tasks_api import ISSUER, client, create, keys, superuser, token, world  # noqa: F401  (fixtures)
from test_tasks_contract import validator

LOOKUP = "/v1/tasks/lookup"


@pytest.fixture
def owner(token, world):
    return token(world.owner, world.alpha)


def look(client, headers, *numbers):
    response = client.get(LOOKUP, params={"numbers": numbers}, headers=headers)
    assert response.status_code == 200, response.text
    validator("TaskLookup").validate(response.json())
    return response.json()["items"]


def pages(client, headers, cursor, **params):
    seen, at = [], None
    while True:
        extra = {} if at is None else {cursor: at}
        response = client.get("/v1/tasks", params={**params, **extra}, headers=headers)
        assert response.status_code == 200, response.text
        body = response.json()
        seen.append([task["number"] for task in body["items"]])
        at = body["next_cursor"]
        if at is None:
            return seen


def test_lookup_answers_every_number_in_order_and_once(client, owner):
    first, second = create(client, owner), create(client, owner)
    missing = 9_000_000
    items = look(
        client, owner, second["number"], missing, first["number"], second["number"]
    )
    assert [(i["number"], i["outcome"]) for i in items] == [
        (second["number"], "found"),
        (missing, "not_found"),
        (first["number"], "found"),
    ]
    assert items[0]["task"] == second  # the same body, UUID included, as by UUID
    assert items[1]["task"] is None


def test_lookup_says_what_a_task_waits_for(client, owner):
    gate, done, task = (create(client, owner, title=t) for t in ("Gate", "Done", "T"))
    for other in (gate, done):
        response = client.put(
            f"/v1/tasks/{task['id']}/dependencies",
            json={"depends_on": other["number"]},
            headers=owner,
        )
        assert response.status_code == 200, response.text
    client.post(f"/v1/tasks/{done['id']}/complete", headers=owner)
    client.post(
        f"/v1/tasks/{task['id']}/links",
        json={
            "relation": "belongs-to",
            "target_type": "project",
            "target_ref": "empire:projects:project:p1",
        },
        headers=owner,
    )

    (item,) = look(client, owner, task["number"])
    assert [(d["number"], d["finished"]) for d in item["dependencies"]] == [
        (gate["number"], False),
        (done["number"], True),
    ]
    assert item["blocked_by"] == [gate["number"]]
    assert item["blocked_reasons"] == ["waiting_on_dependencies"]
    assert item["links"][0]["target_ref"] == "empire:projects:project:p1"
    assert item["links_truncated"] is False

    client.patch(f"/v1/tasks/{task['id']}", json={"status": "blocked"}, headers=owner)
    client.post(f"/v1/tasks/{gate['id']}/complete", headers=owner)
    (item,) = look(client, owner, task["number"])
    assert (item["blocked_by"], item["blocked_reasons"]) == ([], ["status_blocked"])


def test_a_finished_task_waits_for_nothing(client, owner):
    gate, task = create(client, owner), create(client, owner)
    client.put(
        f"/v1/tasks/{task['id']}/dependencies",
        json={"depends_on": gate["number"], "dependency_type": "start_to_start"},
        headers=owner,
    )
    (item,) = look(client, owner, task["number"])
    assert item["blocked_by"] == [gate["number"]]  # any type, as in the agent queue
    client.patch(f"/v1/tasks/{task['id']}", json={"status": "cancelled"}, headers=owner)
    (item,) = look(client, owner, task["number"])
    assert item["task"]["status"] == "cancelled"
    assert [d["number"] for d in item["dependencies"]] == [gate["number"]]
    assert (item["blocked_by"], item["blocked_reasons"]) == ([], [])


def test_lookup_caps_dependencies_and_keeps_the_unfinished_ones(
    client, owner, world, cluster
):
    task = create(client, owner)
    superuser(
        cluster,
        "WITH made AS (INSERT INTO tasks.tasks (workspace_id, title, status)"
        " SELECT %s, 'Dep ' || n, CASE WHEN n > 58 THEN 'todo' ELSE 'cancelled' END"
        " FROM generate_series(1, 60) n RETURNING id)"
        " INSERT INTO tasks.task_dependencies (workspace_id, task_id, depends_on_task_id)"
        " SELECT %s, %s, id FROM made RETURNING task_id",
        (world.alpha, world.alpha, task["id"]),
    )
    (item,) = look(client, owner, task["number"])
    assert len(item["dependencies"]) == 50
    assert item["dependencies_truncated"] is True
    assert len(item["blocked_by"]) == 2


def test_lookup_reads_one_snapshot_during_a_concurrent_write(
    client, cluster, keys, owner
):
    gate, task = create(client, owner), create(client, owner)
    client.put(
        f"/v1/tasks/{task['id']}/dependencies",
        json={"depends_on": gate["number"]},
        headers=owner,
    )
    raced = []

    class Interleaved(psycopg.Connection):
        def execute(self, query, params=None, **kwargs):
            if "FROM tasks.task_dependencies x" in str(query) and not raced:
                # Finish the gate after the tasks were read, before the dependencies are.
                raced.append(
                    client.post(f"/v1/tasks/{gate['id']}/complete", headers=owner)
                )
            return super().execute(query, params, **kwargs)

    _, public_pem = keys
    racing = TestClient(
        create_app(
            lambda: Interleaved.connect(cluster.conninfo("tasks_api")),
            TokenVerifier(public_pem, ISSUER),
        )
    )
    seen_gate, seen_task = look(racing, owner, gate["number"], task["number"])
    assert [r.status_code for r in raced] == [200]
    assert seen_gate["task"]["status"] == seen_task["dependencies"][0]["status"]
    assert seen_task["blocked_by"] == [gate["number"]]
    (after,) = look(client, owner, task["number"])
    assert after["blocked_by"] == []


def test_lookup_finds_archived_tasks(client, owner):
    task = create(client, owner)
    response = client.post(
        f"/v1/tasks/{task['id']}/archive", json={"reason": "old"}, headers=owner
    )
    assert response.status_code == 200, response.text
    (item,) = look(client, owner, task["number"])
    assert item["task"]["archived_at"] is not None


def test_another_workspace_looks_like_an_unused_number(client, token, world, owner):
    theirs = create(client, owner, title="Alpha only")["number"]
    unused = 9_000_001
    # Beta has no task yet in this module, so none of its numbers can match.
    beta_owner = token(world.outsider, world.beta)
    hidden, nobody = look(client, beta_owner, theirs, unused)
    assert {**hidden, "number": unused} == nobody
    # A signed token that names a workspace its caller is not a member of.
    foreign = token(world.outsider, world.alpha)
    refused = client.get(LOOKUP, params={"numbers": [theirs]}, headers=foreign)
    assert refused.status_code == 403
    assert "Alpha only" not in refused.text
    assert client.get(f"/v1/tasks/number/{theirs}", headers=foreign).status_code == 404


def test_lookup_needs_a_token_and_a_live_read_permission(client, token, world, owner):
    number = create(client, owner)["number"]
    params = {"numbers": [number]}
    assert client.get(LOOKUP, params=params).status_code == 401

    def coach(delegation):
        return token(world.coach, world.alpha, delegation=delegation, obo=world.owner)

    assert look(client, coach(world.coach_read), number)[0]["outcome"] == "found"
    for headers in (coach(world.coach_revoked), token(world.coach, world.alpha)):
        assert client.get(LOOKUP, params=params, headers=headers).status_code == 403


@pytest.mark.parametrize(
    "numbers",
    [[], [-1], ["seven"], [2**63], list(range(101))],
    ids=["none", "negative", "text", "too-large", "too-many"],
)
def test_lookup_refuses_bad_or_unbounded_input(client, owner, numbers):
    response = client.get(LOOKUP, params={"numbers": numbers}, headers=owner)
    assert response.status_code == 422


def test_number_routes_keep_their_answers(client, owner):
    task = create(client, owner)
    by_number = client.get(f"/v1/tasks/number/{task['number']}", headers=owner).json()
    assert by_number == client.get(f"/v1/tasks/{task['id']}", headers=owner).json()
    assert client.get("/v1/tasks/number/9000002", headers=owner).status_code == 404
    assert client.get("/v1/tasks/number/-1", headers=owner).status_code == 404
    assert client.get(f"/v1/tasks/number/{2**63}", headers=owner).status_code == 422


def test_pages_cover_more_than_200_tasks_both_ways(client, owner, world, cluster):
    superuser(
        cluster,
        "INSERT INTO tasks.tasks (workspace_id, title, project)"
        " SELECT %s, 'Bulk ' || n, 'bulk' FROM generate_series(1, 205) n RETURNING id",
        (world.alpha,),
    )
    up = pages(client, owner, "after", project="bulk", limit=100)
    assert [len(page) for page in up] == [100, 100, 5]
    numbers = [n for page in up for n in page]
    assert numbers == sorted(set(numbers))
    assert len(numbers) == 205

    down = pages(client, owner, "before", project="bulk", limit=100, order="-number")
    assert [n for page in down for n in page] == numbers[::-1]

    # A page that ends exactly at the last task has no next page.
    exact = pages(client, owner, "after", project="bulk", limit=41)
    assert [len(page) for page in exact] == [41] * 5


def test_new_tasks_do_not_disturb_a_newest_first_walk(client, owner):
    made = [create(client, owner, project="walk")["number"] for _ in range(4)]
    params = {"project": "walk", "order": "-number", "limit": 2}
    first = client.get("/v1/tasks", params=params, headers=owner).json()
    create(client, owner, project="walk")
    params["before"] = first["next_cursor"]
    second = client.get("/v1/tasks", params=params, headers=owner).json()
    walked = [task["number"] for page in (first, second) for task in page["items"]]
    assert walked == made[::-1]


def test_list_defaults_are_unchanged(client, owner):
    for _ in range(2):
        create(client, owner, project="legacy")
    body = client.get("/v1/tasks", params={"project": "legacy"}, headers=owner).json()
    numbers = [task["number"] for task in body["items"]]
    assert numbers == sorted(numbers)
    assert body["next_cursor"] is None
    for bad in ({"order": "title"}, {"before": -1}, {"after": 2**63}):
        response = client.get("/v1/tasks", params=bad, headers=owner)
        assert response.status_code == 422


def test_a_long_list_is_compressed_for_a_caller_that_takes_it(client, owner):
    for n in range(4):
        create(client, owner, title=f"Long list {n}", description="same words " * 100)
    zipped = client.get("/v1/tasks", headers={**owner, "Accept-Encoding": "gzip"})
    plain = client.get("/v1/tasks", headers={**owner, "Accept-Encoding": "identity"})
    assert zipped.headers["content-encoding"] == "gzip"
    assert "content-encoding" not in plain.headers
    assert int(zipped.headers["content-length"]) < len(plain.content) / 2
    assert zipped.json() == plain.json()
    for accept in ("gzip;q=0, identity;q=1", "example-gzip", "br"):
        other = client.get("/v1/tasks", headers={**owner, "Accept-Encoding": accept})
        assert "content-encoding" not in other.headers, accept
        assert other.headers["vary"] == "Accept-Encoding"
        assert other.json() == plain.json()
    for accept in ("GZip, identity;q=0", "br, *"):
        other = client.get("/v1/tasks", headers={**owner, "Accept-Encoding": accept})
        assert other.headers["content-encoding"] == "gzip", accept
