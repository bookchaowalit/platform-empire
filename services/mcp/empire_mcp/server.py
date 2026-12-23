"""MCP adapter for the tasks and graph cells.

Every tool calls the cell's HTTP API with the caller's own platform token, so
MCP uses exactly the same authorization as the API: no tool reads the
database, and no tool accepts an actor, workspace, delegation, or token
argument. Unknown arguments are rejected rather than ignored, so a model
cannot change who it acts as by adding fields to a tool call.

    EMPIRE_TOKEN=... empire-mcp      # stdio, local development
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Callable
from datetime import date
from typing import Annotated, Any, Literal

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

MAX_TASK_NUMBER = 2**63 - 1
URN = r"^empire:[a-z0-9-]+:[a-z0-9-]+:[A-Za-z0-9:._-]+$"


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ListArgs(Strict):
    status: Literal["todo", "in_progress", "done", "blocked", "cancelled"] | None = None
    limit: int = Field(default=50, ge=1, le=200)
    newest_first: bool = Field(
        default=False, description="Highest task number first; oldest first otherwise"
    )
    cursor: int | None = Field(
        default=None,
        ge=0,
        le=MAX_TASK_NUMBER,
        description="next_cursor of the page before, with the same other arguments",
    )


class TaskRef(Strict):
    task_id: str = Field(pattern=r"^[0-9a-f-]{36}$")


class GetArgs(Strict):
    # The "exactly one" rule is in the descriptions, not in the published schema: model
    # providers refuse a tool whose schema has oneOf/anyOf at the top level.
    task_id: str | None = Field(
        default=None, pattern=r"^[0-9a-f-]{36}$", description="Task UUID"
    )
    number: int | None = Field(
        default=None,
        ge=0,
        le=MAX_TASK_NUMBER,
        description="Task number, as in #721 (give this or task_id, not both)",
    )

    @model_validator(mode="after")
    def one_reference(self) -> GetArgs:
        if (self.task_id is None) == (self.number is None):
            raise ValueError("give either task_id or number")
        return self


class GetManyArgs(Strict):
    numbers: list[Annotated[int, Field(ge=0, le=MAX_TASK_NUMBER)]] = Field(
        min_length=1, max_length=100, description="Task numbers, as in #721"
    )


class CreateArgs(Strict):
    title: str = Field(min_length=1, max_length=500)
    description: str | None = None
    priority: int = Field(default=3, ge=1, le=5)
    project: str | None = None
    tags: list[str] = Field(default_factory=list)
    due_date: date | None = None


class UpdateArgs(TaskRef):
    title: str | None = Field(default=None, min_length=1, max_length=500)
    description: str | None = None
    status: Literal["todo", "in_progress", "blocked", "cancelled"] | None = None
    priority: int | None = Field(default=None, ge=1, le=5)
    due_date: date | None = None
    tags: list[str] | None = None


class LinkArgs(TaskRef):
    relation: Literal[
        "supports-goal", "belongs-to", "related-to", "depends-on", "part-of"
    ]
    target_type: Literal["goal", "project", "context", "skill", "task"]
    target_ref: str = Field(pattern=URN)


class DependArgs(TaskRef):
    depends_on: int = Field(ge=0, description="Task number this task waits for")
    dependency_type: Literal[
        "finish_to_start", "start_to_start", "finish_to_finish", "start_to_finish"
    ] = "finish_to_start"


class DependenciesArgs(Strict):
    task: int | None = Field(
        default=None, ge=0, description="Task number; all when omitted"
    )
    limit: int = Field(default=200, ge=1, le=500)


class SearchArgs(Strict):
    query: str = Field(min_length=1, max_length=200)
    limit: int = Field(default=20, ge=1, le=200)


class ConceptsArgs(Strict):
    kind: Literal["domain", "value"] | None = None
    status: Literal["active", "merged", "split", "retired"] | None = None


class MetricsArgs(Strict):
    key: str | None = Field(
        default=None, pattern=r"^[a-z][a-z0-9-]*\.[a-z][a-z0-9_]*$", max_length=80
    )
    domain: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9-]{1,40}$")
    kind: Literal["leading", "lagging", "guardrail", "descriptive"] | None = None


class NoArgs(Strict):
    pass


class NeighborsArgs(Strict):
    urn: str = Field(pattern=URN)
    limit: int = Field(default=50, ge=1, le=500)


class ToolFailed(ToolError):
    """Reaches the MCP client as a tool error carrying only the API's error code."""


class StrictMCPServer(MCPServer):
    """MCPServer that validates arguments against a strict model before any tool runs."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.argument_models: dict[str, type[Strict]] = {}

    async def list_tools(self):
        tools = await super().list_tools()
        for tool in tools:
            model = self.argument_models.get(tool.name)
            if model is not None:
                tool.input_schema = {
                    **model.model_json_schema(),
                    "additionalProperties": False,
                }
        return tools

    async def call_tool(
        self, name: str, arguments: dict[str, Any], context: Any = None
    ):
        model = self.argument_models.get(name)
        if model is None:
            raise ToolFailed(f"unknown tool {name}")
        try:
            model.model_validate(arguments or {})
        except ValidationError as exc:
            fields = sorted(
                {str(error["loc"][0]) for error in exc.errors() if error["loc"]}
            )
            detail = ", ".join(fields) or "give exactly one of the references"
            raise ToolFailed(f"invalid_arguments: {detail}") from exc
        return await super().call_tool(name, arguments, context)


STATUS_WORDS = {
    400: "bad_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    409: "conflict",
    422: "invalid",
    429: "rate_limited",
}


def status_word(status: int) -> str:
    return STATUS_WORDS.get(status, "upstream_error" if status >= 500 else "error")


def build_server(
    tasks: httpx.Client,
    graph: httpx.Client | None,
    token: Callable[[], str] | None,
    exchange: Callable[[str, str], str] | None = None,
    *,
    mint: Callable[[str], str] | None = None,
    server: StrictMCPServer | None = None,
) -> StrictMCPServer:
    """Register the tools on ``server`` (a new stdio-style server by default).

    The bearer for each cell call comes from exactly one source: ``mint(audience)``
    (hosted mode: a fresh token for the authenticated caller), else
    ``exchange(token(), audience)``, else ``token()``. Without ``graph`` the
    graph tools are not registered.
    """
    if server is None:
        server = StrictMCPServer(
            "empire",
            instructions="Solo Empire tasks and graph. Acts as the authenticated caller only.",
        )

    def bearer_for(audience: str) -> str:
        if mint is not None:
            return mint(audience)
        assert token is not None, "build_server needs token or mint"
        return token() if exchange is None else exchange(token(), audience)

    def call(client: httpx.Client, method: str, path: str, **kwargs: Any) -> Any:
        # One correlation ID per tool call, carried through API, outbox, and graph.
        bearer = bearer_for("tasks-api" if client is tasks else "graph-api")
        headers = {
            "Authorization": f"Bearer {bearer}",
            "X-Empire-Channel": "mcp",
            "X-Correlation-Id": f"mcp-{uuid.uuid4().hex}",
        }
        try:
            response = client.request(method, path, headers=headers, **kwargs)
        except httpx.HTTPError:
            raise ToolFailed("unavailable") from None
        if response.status_code >= 400:
            # Fixed wording only: upstream bodies may carry data the caller must not see in tool output or logs.
            raise ToolFailed(
                f"{response.status_code}: {status_word(response.status_code)}"
            )
        return response.json() if response.content else None

    def tool(name: str, model: type[Strict], description: str):
        def register(function: Callable[..., Any]) -> Callable[..., Any]:
            server.argument_models[name] = model
            server.tool(name=name, description=description)(function)
            return function

        return register

    @tool(
        "tasks.list",
        ListArgs,
        "List tasks in the caller's workspace, one page at a time. While next_cursor is not "
        "null, more tasks follow: call again with it as cursor.",
    )
    def tasks_list(
        status: str | None = None,
        limit: int = 50,
        newest_first: bool = False,
        cursor: int | None = None,
    ) -> dict:
        params: dict[str, Any] = {"limit": limit}
        if status:
            params["status"] = status
        if newest_first:
            params["order"] = "-number"
        if cursor is not None:
            params["before" if newest_first else "after"] = cursor
        return call(tasks, "GET", "/v1/tasks", params=params)

    @tool(
        "tasks.get",
        GetArgs,
        "Get one task by its number (as in #721) or its UUID (task_id): give exactly one.",
    )
    def tasks_get(task_id: str | None = None, number: int | None = None) -> dict:
        path = f"number/{number}" if task_id is None else task_id
        return call(tasks, "GET", f"/v1/tasks/{path}")

    @tool(
        "tasks.get_many",
        GetManyArgs,
        "Read up to 100 tasks by number, with what each one waits for (blocked_by), why it is "
        "blocked and its links. A number the caller cannot see is not_found. execution is "
        "unknown: task data does not show whether an agent is running it, or on which host.",
    )
    def tasks_get_many(numbers: list[int]) -> dict:
        found = call(tasks, "GET", "/v1/tasks/lookup", params={"numbers": numbers})
        for item in found["items"]:
            if item["outcome"] == "found":
                item["execution"] = {"status": "unknown", "host": None}
        return found

    @tool("tasks.create", CreateArgs, "Create a task.")
    def tasks_create(
        title: str,
        description: str | None = None,
        priority: int = 3,
        project: str | None = None,
        tags: list[str] | None = None,
        due_date: str | None = None,
    ) -> dict:
        body = CreateArgs(
            title=title,
            description=description,
            priority=priority,
            project=project,
            tags=tags or [],
            due_date=due_date,  # type: ignore[arg-type]  # pydantic parses the ISO date string
        ).model_dump(mode="json", exclude_none=True)
        return call(tasks, "POST", "/v1/tasks", json=body)

    @tool("tasks.update", UpdateArgs, "Change fields of a task.")
    def tasks_update(
        task_id: str,
        title: str | None = None,
        description: str | None = None,
        status: str | None = None,
        priority: int | None = None,
        due_date: str | None = None,
        tags: list[str] | None = None,
    ) -> dict:
        body = UpdateArgs(
            task_id=task_id,
            title=title,
            description=description,
            status=status,  # type: ignore[arg-type]  # pydantic validates the str against the Literal
            priority=priority,
            due_date=due_date,  # type: ignore[arg-type]  # pydantic parses the ISO date string
            tags=tags,
        ).model_dump(mode="json", exclude_none=True, exclude={"task_id"})
        return call(tasks, "PATCH", f"/v1/tasks/{task_id}", json=body)

    @tool("tasks.complete", TaskRef, "Mark a task as done.")
    def tasks_complete(task_id: str) -> dict:
        return call(tasks, "POST", f"/v1/tasks/{task_id}/complete")

    @tool(
        "tasks.link",
        LinkArgs,
        "Link a task to another entity with a registered relation.",
    )
    def tasks_link(
        task_id: str, relation: str, target_type: str, target_ref: str
    ) -> dict:
        return call(
            tasks,
            "POST",
            f"/v1/tasks/{task_id}/links",
            json={
                "relation": relation,
                "target_type": target_type,
                "target_ref": target_ref,
            },
        )

    @tool(
        "tasks.depend",
        DependArgs,
        "Make a task wait for another task (by its number) to finish first. Agents "
        "leave a task until every task it depends on is done.",
    )
    def tasks_depend(
        task_id: str, depends_on: int, dependency_type: str = "finish_to_start"
    ) -> dict:
        return call(
            tasks,
            "PUT",
            f"/v1/tasks/{task_id}/dependencies",
            json={"depends_on": depends_on, "dependency_type": dependency_type},
        )

    @tool(
        "tasks.dependencies",
        DependenciesArgs,
        "List task dependencies (task number and the task number it waits for).",
    )
    def tasks_dependencies(task: int | None = None, limit: int = 200) -> dict:
        params: dict[str, Any] = {"limit": limit}
        if task is not None:
            params["task"] = task
        return call(tasks, "GET", "/v1/task-dependencies", params=params)

    # SPEC-002 catalog: read only (no write or admin tool), served by the tasks API.
    @tool(
        "catalog.concepts",
        ConceptsArgs,
        "List the workspace's life domains and values.",
    )
    def catalog_concepts(kind: str | None = None, status: str | None = None) -> dict:
        params = {k: v for k, v in {"kind": kind, "status": status}.items() if v}
        return call(tasks, "GET", "/v1/catalog/concepts", params=params)

    @tool(
        "catalog.metrics",
        MetricsArgs,
        "Metric definitions the caller may read (one by key, or filtered by domain/kind).",
    )
    def catalog_metrics(
        key: str | None = None, domain: str | None = None, kind: str | None = None
    ) -> dict:
        if key:
            return call(tasks, "GET", f"/v1/catalog/metrics/{key}")
        params = {k: v for k, v in {"domain": domain, "kind": kind}.items() if v}
        return call(tasks, "GET", "/v1/catalog/metrics", params=params)

    @tool(
        "catalog.review",
        NoArgs,
        "Entities still unclassified or linked to a split concept, counted by cell and type.",
    )
    def catalog_review() -> dict:
        return call(tasks, "GET", "/v1/catalog/review")

    if graph is None:
        return server

    @tool("graph.search", SearchArgs, "Find entities the caller may see by label.")
    def graph_search(query: str, limit: int = 20) -> dict:
        return call(
            graph, "GET", "/v1/graph/search", params={"q": query, "limit": limit}
        )

    @tool(
        "graph.neighbors",
        NeighborsArgs,
        "Entities directly linked to one entity, filtered by permission.",
    )
    def graph_neighbors(urn: str, limit: int = 50) -> dict:
        return call(
            graph, "GET", "/v1/graph/neighbors", params={"urn": urn, "limit": limit}
        )

    return server


def main() -> None:
    tasks = httpx.Client(
        base_url=os.environ.get("EMPIRE_TASKS_API", "http://127.0.0.1:3601")
    )
    graph = httpx.Client(
        base_url=os.environ.get("EMPIRE_GRAPH_API", "http://127.0.0.1:3602")
    )
    server = build_server(tasks, graph, lambda: os.environ["EMPIRE_TOKEN"])
    server.run("stdio")
