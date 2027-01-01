"""MCP adapter: same authorization as the API, no escalation through arguments."""

from __future__ import annotations

import asyncio
import json

import pytest
from empire_mcp.server import build_server
from graph_world import (  # noqa: F401  (fixtures)
    apps,
    bearer,
    gkeys,
    gtoken,
    gworld,
    neighbors,
    run_publisher,
)
from mcp.server.mcpserver.exceptions import ToolError

IDENTITY_ARGUMENTS = [
    "actor",
    "workspace",
    "workspace_id",
    "delegation",
    "on_behalf_of",
    "token",
    "channel",
    "sub",
]


def server_for(apps, token: str):
    tasks, graph = apps
    return build_server(tasks, graph, lambda: token)


def call(server, name: str, arguments: dict):
    result = asyncio.run(server.call_tool(name, arguments))
    text = result.content[0].text
    return json.loads(text)


def superuser(cluster, query, params=()):
    with cluster.connect("postgres") as conn:
        return conn.execute(query, params).fetchall()


def test_tools_take_no_identity_arguments(apps, gworld, gtoken):
    server = server_for(apps, gtoken(gworld.owner, gworld.ws))
    tools = asyncio.run(server.list_tools())
    assert {tool.name for tool in tools} == {
        "tasks.list",
        "tasks.get",
        "tasks.get_many",
        "tasks.create",
        "tasks.update",
        "tasks.complete",
        "tasks.link",
        "tasks.depend",
        "tasks.dependencies",
        "catalog.concepts",
        "catalog.metrics",
        "catalog.review",
        "graph.search",
        "graph.neighbors",
    }
    for tool in tools:
        assert tool.input_schema["additionalProperties"] is False
        assert not set(tool.input_schema.get("properties", {})) & set(
            IDENTITY_ARGUMENTS
        ), tool.name


@pytest.mark.parametrize("field", IDENTITY_ARGUMENTS)
def test_identity_arguments_are_rejected_not_ignored(apps, gworld, gtoken, field):
    agent = gtoken(
        gworld.coach, gworld.ws, delegation=gworld.coach_read, obo=gworld.owner
    )
    server = server_for(apps, agent)
    with pytest.raises(ToolError, match=f"invalid_arguments: {field}"):
        asyncio.run(
            server.call_tool(
                "tasks.create", {"title": "Escalate", field: str(gworld.owner)}
            )
        )


def test_mcp_and_api_reach_the_same_decisions(cluster, apps, gworld, gtoken):
    tasks, _ = apps
    owner = gtoken(gworld.owner, gworld.ws)
    existing = tasks.post(
        "/v1/tasks", json={"title": "Parity"}, headers=bearer(owner)
    ).json()
    cases = [
        (
            gtoken(
                gworld.coach, gworld.ws, delegation=gworld.coach_read, obo=gworld.owner
            ),
            "tasks.create",
            {"title": "Nope"},
            ("POST", "/v1/tasks", {"title": "Nope"}),
        ),
        (
            gtoken(gworld.viewer, gworld.ws),
            "tasks.complete",
            {"task_id": existing["id"]},
            ("POST", f"/v1/tasks/{existing['id']}/complete", None),
        ),
        (
            gtoken(gworld.outsider, gworld.beta),
            "tasks.get",
            {"task_id": existing["id"]},
            ("GET", f"/v1/tasks/{existing['id']}", None),
        ),
        (gtoken(gworld.coach, gworld.ws), "tasks.list", {}, ("GET", "/v1/tasks", None)),
    ]
    for token, tool, arguments, (method, path, body) in cases:
        api = tasks.request(method, path, headers=bearer(token), json=body)
        with pytest.raises(ToolError) as failure:
            asyncio.run(server_for(apps, token).call_tool(tool, arguments))
        assert str(api.status_code) in str(failure.value), (
            tool,
            api.status_code,
            failure.value,
        )


def test_agent_writes_through_mcp_are_attributed_to_its_delegation(
    cluster, apps, gworld, gtoken
):
    agent = gtoken(
        gworld.coach,
        gworld.ws,
        delegation=gworld.coach_rw,
        obo=gworld.owner,
        act=gworld.owner,
    )
    task = call(
        server_for(apps, agent),
        "tasks.create",
        {"title": "Long run 20 km", "priority": 2},
    )
    row = superuser(
        cluster,
        "SELECT e.initiated_by, e.executed_by, e.on_behalf_of, e.delegation_id, e.channel FROM tasks.tasks t"
        " JOIN platform.executions e ON e.id = t.created_by_execution WHERE t.id = %s",
        (task["id"],),
    )[0]
    assert row == (gworld.owner, gworld.coach, gworld.owner, gworld.coach_rw, "mcp")


def test_dependency_tools_make_a_task_wait(apps, gworld, gtoken):
    """tasks.depend records a finish-to-start dependency the agent queue reads back."""
    server = server_for(apps, gtoken(gworld.owner, gworld.ws))
    first = call(server, "tasks.create", {"title": "Run history first"})
    second = call(server, "tasks.create", {"title": "Dashboard after it"})
    made = call(
        server,
        "tasks.depend",
        {"task_id": second["id"], "depends_on": first["number"]},
    )
    assert made["outcome"] == "created"
    again = call(
        server,
        "tasks.depend",
        {"task_id": second["id"], "depends_on": first["number"]},
    )
    assert again["outcome"] == "unchanged"
    listed = call(server, "tasks.dependencies", {"task": second["number"]})["items"]
    assert [(d["task_number"], d["depends_on_number"]) for d in listed] == [
        (second["number"], first["number"])
    ]


def test_get_takes_a_number_or_a_uuid_but_not_both(apps, gworld, gtoken):
    server = server_for(apps, gtoken(gworld.owner, gworld.ws))
    made = call(server, "tasks.create", {"title": "Find me by number"})
    by_number = call(server, "tasks.get", {"number": made["number"]})
    assert by_number == call(server, "tasks.get", {"task_id": made["id"]})
    assert by_number["id"] == made["id"]
    for bad in ({}, {"number": made["number"], "task_id": made["id"]}, {"number": -1}):
        with pytest.raises(ToolError, match="invalid_arguments"):
            asyncio.run(server.call_tool("tasks.get", bad))
    with pytest.raises(ToolError, match="404: not_found"):
        asyncio.run(server.call_tool("tasks.get", {"number": 9_000_000}))


def test_tool_schemas_stay_usable_by_model_providers(apps, gworld, gtoken):
    server = server_for(apps, gtoken(gworld.owner, gworld.ws))
    tools = {tool.name: tool for tool in asyncio.run(server.list_tools())}
    for tool in tools.values():
        assert not {"oneOf", "anyOf", "allOf"} & set(tool.input_schema), tool.name
    assert "exactly one" in tools["tasks.get"].description


def test_get_many_explains_waiting_and_never_claims_a_run(apps, gworld, gtoken):
    server = server_for(apps, gtoken(gworld.owner, gworld.ws))
    gate = call(server, "tasks.create", {"title": "Gate"})
    task = call(server, "tasks.create", {"title": "After the gate"})
    call(
        server,
        "tasks.depend",
        {"task_id": task["id"], "depends_on": gate["number"]},
    )
    read = call(server, "tasks.get_many", {"numbers": [task["number"], 9_000_000]})
    waiting, missing = read["items"]
    assert read["as_of"]
    assert waiting["task"]["id"] == task["id"]
    assert waiting["blocked_by"] == [gate["number"]]
    assert waiting["blocked_reasons"] == ["waiting_on_dependencies"]
    assert waiting["execution"] == {"status": "unknown", "host": None}
    assert missing["outcome"] == "not_found"
    assert "execution" not in missing
    for bad in ([], list(range(101)), [-1]):
        with pytest.raises(ToolError, match="invalid_arguments: numbers"):
            asyncio.run(server.call_tool("tasks.get_many", {"numbers": bad}))


def test_other_workspaces_and_agents_without_a_grant_read_nothing(apps, gworld, gtoken):
    owner = server_for(apps, gtoken(gworld.owner, gworld.ws))
    number = call(owner, "tasks.create", {"title": "Not yours"})["number"]
    foreign = server_for(apps, gtoken(gworld.outsider, gworld.ws))
    ungranted = server_for(apps, gtoken(gworld.coach, gworld.ws))
    for server in (foreign, ungranted):
        with pytest.raises(ToolError, match="404: not_found"):
            asyncio.run(server.call_tool("tasks.get", {"number": number}))
        with pytest.raises(ToolError, match="403: forbidden"):
            asyncio.run(server.call_tool("tasks.get_many", {"numbers": [number]}))


def test_a_number_only_reaches_the_callers_own_workspace(cluster, apps, gworld, gtoken):
    """Numbers are counted per workspace, so the same one can exist in both."""
    owner = server_for(apps, gtoken(gworld.owner, gworld.ws))
    other = server_for(apps, gtoken(gworld.outsider, gworld.beta))
    alpha = call(owner, "tasks.create", {"title": "Alpha only"})
    number = alpha["number"]
    with pytest.raises(ToolError, match="404: not_found"):
        asyncio.run(other.call_tool("tasks.get", {"number": number}))
    (hidden,) = call(other, "tasks.get_many", {"numbers": [number]})["items"]
    assert (hidden["outcome"], hidden["task"]) == ("not_found", None)

    ((beta_id,),) = superuser(
        cluster,
        "INSERT INTO tasks.tasks (workspace_id, legacy_id, title)"
        " VALUES (%s, %s, 'Beta only') RETURNING id::text",
        (gworld.beta, number),
    )
    for server, task_id in ((owner, alpha["id"]), (other, beta_id)):
        assert call(server, "tasks.get", {"number": number})["id"] == task_id
        (found,) = call(server, "tasks.get_many", {"numbers": [number]})["items"]
        assert found["task"]["id"] == task_id


@pytest.mark.parametrize("newest_first", [False, True])
def test_list_walks_past_200_tasks(cluster, apps, gworld, gtoken, newest_first):
    server = server_for(apps, gtoken(gworld.owner, gworld.ws))
    superuser(
        cluster,
        "INSERT INTO tasks.tasks (workspace_id, title, status)"
        " SELECT %s, 'Bulk ' || n, 'in_progress' FROM generate_series(1, 205) n RETURNING id",
        (gworld.ws,),
    )
    walked, cursor = [], None
    while True:
        page = call(
            server,
            "tasks.list",
            {
                "status": "in_progress",
                "limit": 200,
                "newest_first": newest_first,
                "cursor": cursor,
            },
        )
        walked += [task["number"] for task in page["items"]]
        if page["next_cursor"] is None:
            break
        assert page["next_cursor"] != cursor, "the same page came back"
        cursor = page["next_cursor"]
    assert len(walked) >= 205
    assert walked == sorted(set(walked), reverse=newest_first)


def test_end_to_end_task_from_mcp_to_graph(cluster, apps, gworld, gtoken):
    """A task created and linked over MCP shows up in the Empire Graph, and only for permitted callers."""
    agent = gtoken(
        gworld.coach,
        gworld.ws,
        delegation=gworld.coach_rw,
        obo=gworld.owner,
        act=gworld.owner,
    )
    server = server_for(apps, agent)
    task = call(server, "tasks.create", {"title": "Book race hotel"})
    call(
        server,
        "tasks.link",
        {
            "task_id": task["id"],
            "relation": "supports-goal",
            "target_type": "goal",
            "target_ref": gworld.goal,
        },
    )
    run_publisher(cluster)

    seen = call(server, "graph.neighbors", {"urn": gworld.goal})["items"]
    assert {(item["urn"], item["relation"]) for item in seen} >= {
        (task["urn"], "supports-goal")
    }
    assert all(
        item["cell"] == "tasks" for item in seen
    )  # no finance or diary for the agent
    found = call(server, "graph.search", {"query": "race hotel"})["items"]
    assert [item["urn"] for item in found] == [task["urn"]]

    outsider = server_for(apps, gtoken(gworld.outsider, gworld.beta))
    assert call(outsider, "graph.neighbors", {"urn": gworld.goal})["items"] == []
    assert call(outsider, "graph.search", {"query": "race hotel"})["items"] == []
    _, graph = apps
    assert (task["urn"], "supports-goal", "in") in neighbors(
        graph, gtoken(gworld.owner, gworld.ws), gworld.goal
    )


def test_one_correlation_id_links_mcp_api_outbox_and_graph(
    cluster, apps, gworld, gtoken
):
    agent = gtoken(
        gworld.coach, gworld.ws, delegation=gworld.coach_rw, obo=gworld.owner
    )
    task = call(server_for(apps, agent), "tasks.create", {"title": "Traced task"})
    run_publisher(cluster)
    row = superuser(
        cluster,
        "SELECT e.correlation_id, o.correlation_id, i.correlation_id FROM tasks.tasks t"
        " JOIN platform.executions e ON e.id = t.created_by_execution"
        " JOIN tasks.outbox o ON o.execution_id = e.id"
        " JOIN graph.inbox i ON i.event_id = o.id WHERE t.id = %s",
        (task["id"],),
    )
    assert len(row) == 1
    execution, outbox, graph = row[0]
    assert execution.startswith("mcp-")
    assert execution == outbox == graph
