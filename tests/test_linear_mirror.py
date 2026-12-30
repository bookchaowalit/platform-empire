"""Linear mirror: a fake Linear server and a fake Tasks API, plus one run against the real API."""

from __future__ import annotations

import json
import re
import uuid
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from test_tasks_api import client, keys, token, world  # noqa: F401  (fixtures)

from empire_platform import linear_mirror as lm

FAKE_KEY = "fake-linear-key-for-tests"  # pragma: allowlist secret
STATES = [
    {"id": "s-backlog", "name": "Backlog", "type": "backlog", "position": 0},
    {"id": "s-todo", "name": "Todo", "type": "unstarted", "position": 1},
    {"id": "s-doing", "name": "In Progress", "type": "started", "position": 2},
    {"id": "s-review", "name": "In Review", "type": "started", "position": 3},
    {"id": "s-done", "name": "Done", "type": "completed", "position": 4},
    {"id": "s-no", "name": "Canceled", "type": "canceled", "position": 5},
]


class FakeLinear:
    def __init__(self) -> None:
        self.issues: dict[str, dict[str, Any]] = {}
        self.projects = [{"id": "p-client", "name": "Client X"}]
        self.states = list(STATES)
        self.other_teams: list[dict[str, Any]] = []  # listed before ours, one a page
        self.unseen: set[str] = set()  # ids even a lookup by id does not return
        self.writes: list[str] = []
        self.lose = 0  # answers lost after a write was applied
        self.limit_after: int | None = None  # writes accepted before the rate limit
        self.sent: set[str] = set()  # Authorization headers received

    def add(self, title: str, state: str = "s-todo", **more: Any) -> dict[str, Any]:
        issue_id = str(uuid.uuid4())
        self.issues[issue_id] = self.issue(
            issue_id, {"title": title, "stateId": state, "priority": 0, **more}
        )
        return self.issues[issue_id]

    def issue(self, issue_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        state_id = fields.pop("stateId")
        state = next(s for s in self.states if s["id"] == state_id)
        return {
            "id": issue_id,
            "identifier": f"SE-{len(self.issues) + 1}",
            "description": None,
            "url": f"https://linear.app/x/issue/{issue_id}",
            "trashed": None,
            "project": None,
            "team": {"id": "t1"},
            "state": state,
            **fields,
        }

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert str(request.url) == lm.LINEAR_URL
        self.sent.add(request.headers["Authorization"])
        body = json.loads(request.content)
        query, given = body["query"], body["variables"]
        assert not re.search(r"delete|archive\(", query, re.IGNORECASE)
        name = query.split()[1].split("(")[0]
        if name == "Create" and given["input"]["id"] in self.issues:
            error = {"message": "Entity already exists", "extensions": {}}
            return httpx.Response(200, json={"errors": [error]})
        if name == "IssueById":
            issue = self.issues.get(given["id"])
            if issue is None or given["id"] in self.unseen:
                error = {
                    "message": "Entity not found: Issue",
                    "extensions": {"code": "INPUT_ERROR"},
                }
                return httpx.Response(200, json={"errors": [error]})
            return httpx.Response(200, json={"data": {"issue": issue}})
        if name in ("Create", "Update"):
            if self.limit_after is not None and len(self.writes) >= self.limit_after:
                error = {"extensions": {"code": "RATELIMITED"}}
                return httpx.Response(400, json={"errors": [error]})
            self.write(name, given)
            if self.lose:
                self.lose -= 1
                raise httpx.ReadTimeout("lost", request=request)
            key = "issueCreate" if name == "Create" else "issueUpdate"
            return httpx.Response(200, json={"data": {key: {"success": True}}})
        if name == "Teams":
            team = {"id": "t1", "key": "SE", "states": {"nodes": self.states}}
            teams = [*self.other_teams, team]
            start = int(given.get("after") or 0)
            info = {"hasNextPage": start + 1 < len(teams), "endCursor": str(start + 1)}
            page = {"nodes": teams[start : start + 1], "pageInfo": info}
            return httpx.Response(200, json={"data": {"teams": page}})
        issues = list(self.issues.values())
        if name == "OpenIssues":
            closed = given["filter"]["state"]["type"]["nin"]
            issues = [i for i in issues if i["state"]["type"] not in closed]
        if name == "IssuesById":
            wanted = given["filter"]["id"]["in"]
            issues = [i for i in issues if i["id"] in wanted and not i["trashed"]]
        nodes = self.projects if name == "Projects" else issues
        page = {"nodes": nodes, "pageInfo": {"hasNextPage": False, "endCursor": None}}
        key = "projects" if name == "Projects" else "issues"
        return httpx.Response(200, json={"data": {key: page}})

    def write(self, name: str, given: dict[str, Any]) -> None:
        fields = dict(given["input"])
        if name == "Create":
            issue_id = fields.pop("id")
            assert uuid.UUID(issue_id).version == 4
            fields.pop("teamId")
            self.issues[issue_id] = self.issue(issue_id, fields)
        else:
            issue = self.issues[given["id"]]
            state = fields.pop("stateId")
            issue.update(fields, state=next(s for s in self.states if s["id"] == state))
        self.writes.append(name)


class FakeTasks:
    def __init__(self) -> None:
        self.tasks: list[dict[str, Any]] = []
        self.writes = 0
        self.lose = 0
        self.after_list: list[dict[str, Any]] = []  # made by another run

    def add(self, title: str = "Fix it", **more: Any) -> dict[str, Any]:
        task = {
            "id": str(uuid.uuid4()),
            "number": len(self.tasks) + 1,
            "title": title,
            "status": "todo",
            "priority": 2,
            "tags": [lm.TAG],
            "external_source": None,
            "external_id": None,
            "external_url": None,
            "archived_at": None,
            **more,
        }
        self.tasks.append(task)
        return task

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and "/external/" in request.url.path:
            external_id = request.url.path.rsplit("/", 1)[1]
            for task in self.tasks:
                if task["external_id"] == external_id:
                    return httpx.Response(200, json=task)
            return httpx.Response(404)
        if request.method == "GET":
            after = int(request.url.params["after"])
            rest = [t for t in self.tasks if t["number"] > after]
            cursor = rest[1]["number"] if len(rest) > 2 else None  # two per page
            answer = {"items": rest[:2], "next_cursor": cursor}
            if cursor is None:
                while self.after_list:
                    self.add(**self.after_list.pop())
            return httpx.Response(200, json=answer)
        assert request.method == "PUT"
        external_id = request.url.path.rsplit("/", 1)[1]
        body = json.loads(request.content)
        self.writes += 1
        task = self.add(**body, external_source="linear", external_id=external_id)
        if self.lose:
            self.lose -= 1
            raise httpx.ReadTimeout("lost", request=request)
        return httpx.Response(201, json={"outcome": "created", "task": task})


def environment(**extra: str) -> dict[str, str]:
    return {
        "LINEAR_API_KEY": FAKE_KEY,
        "EMPIRE_TASKS_API_URL": "https://tasks.test",
        "BACKLOG_SYNC_TOKEN": "fake",
        "LINEAR_DENY_PROJECTS": "client x",
        **extra,
    }


def run(linear: Any, tasks: Any, *argv: str, **env: str) -> int:
    return lm.main(
        list(argv),
        environment(**env),
        httpx.MockTransport(linear),
        httpx.MockTransport(tasks),
    )


@pytest.fixture
def fakes() -> tuple[FakeLinear, FakeTasks]:
    return FakeLinear(), FakeTasks()


def last(capsys) -> dict[str, Any]:
    """The run's summary line; the key is in no output."""
    out = capsys.readouterr().out
    assert FAKE_KEY not in out
    return json.loads(out.strip().splitlines()[-1])


# --- mirror -----------------------------------------------------------------------------


def test_dry_run_writes_nothing_then_apply_creates_once(fakes, capsys):
    linear, tasks = fakes
    for _ in range(3):  # more than one page of tasks
        tasks.add()
    tasks.add("Not tagged", tags=["x"])
    assert run(linear, tasks, "mirror") == 0
    assert last(capsys)["would_create"] == 3
    assert linear.writes == []
    assert run(linear, tasks, "mirror", "--apply") == 0
    assert last(capsys)["created"] == 3
    one = linear.issues[lm.copy_id(tasks.tasks[0]["id"])]
    assert (one["title"], one["priority"], one["state"]["id"]) == (
        "Fix it",
        2,
        "s-todo",
    )
    assert "https://tasks.test/v1/tasks/number/1" in one["description"]
    assert run(linear, tasks, "mirror", "--apply") == 0
    assert last(capsys)["unchanged"] == 3
    assert linear.writes == ["Create"] * 3
    assert linear.sent == {FAKE_KEY}


def test_a_lost_answer_never_makes_a_second_issue(fakes, capsys):
    linear, tasks = fakes
    task = tasks.add()
    linear.lose = 1
    assert run(linear, tasks, "mirror", "--apply") == 1
    assert last(capsys)["error"] == 1
    assert run(linear, tasks, "mirror", "--apply") == 0
    assert last(capsys)["unchanged"] == 1
    task["title"] = "New title"
    linear.lose = 1
    run(linear, tasks, "mirror", "--apply")
    assert run(linear, tasks, "mirror", "--apply") == 0
    assert linear.writes == ["Create", "Update"]
    assert len(linear.issues) == 1


def test_task_changes_update_the_copy_and_keep_text_added_in_linear(fakes):
    linear, tasks = fakes
    task = tasks.add()
    run(linear, tasks, "mirror", "--apply")
    (issue,) = linear.issues.values()
    issue["description"] = "My own note\n\n" + issue["description"]
    task.update(status="blocked", priority=5)
    assert run(linear, tasks, "mirror", "--apply") == 0
    assert (issue["state"]["id"], issue["priority"]) == ("s-doing", 4)
    assert issue["description"].startswith("My own note\n\nCopy of task #1 ")
    assert issue["description"].count("mirror-copy") == 1
    linear.states.append(
        {"id": "s-blocked", "name": "Blocked", "type": "started", "position": 1.5}
    )
    task["status"] = "in_progress"
    run(linear, tasks, "mirror", "--apply")
    assert issue["state"]["id"] == "s-doing"
    task["status"] = "blocked"
    run(linear, tasks, "mirror", "--apply")
    assert issue["state"]["id"] == "s-blocked"


@pytest.mark.parametrize(
    "edit",
    [
        {"title": "Renamed in Linear"},
        {"priority": 1},
        {"state": STATES[4]},
        {"description": "wiped"},
        {"trashed": True},
    ],
)
def test_an_edit_made_in_linear_is_drift_and_never_reaches_the_task(
    fakes, capsys, edit
):
    linear, tasks = fakes
    task = tasks.add()
    run(linear, tasks, "mirror", "--apply")
    (issue,) = linear.issues.values()
    issue.update(edit)
    before = dict(issue)
    capsys.readouterr()
    assert run(linear, tasks, "mirror", "--apply") == 0
    assert last(capsys)["drift"] == 1
    task["title"] = "Changed in the Tasks API too"
    run(linear, tasks, "mirror", "--apply")
    assert issue == before
    assert tasks.writes == 0


def test_a_removed_link_is_drift_and_an_edit_moved_into_the_task_is_settled(
    fakes, capsys
):
    linear, tasks = fakes
    task = tasks.add()
    run(linear, tasks, "mirror", "--apply")
    (issue,) = linear.issues.values()
    text = issue["description"]
    issue["description"] = text.replace("/v1/tasks/number/1", "/elsewhere")
    capsys.readouterr()
    run(linear, tasks, "mirror", "--apply")
    assert last(capsys)["drift"] == 1
    issue.update(description=text, title="Better title")
    task["title"] = "Better title"
    run(linear, tasks, "mirror", "--apply")
    assert last(capsys)["updated"] == 1
    run(linear, tasks, "mirror", "--apply")
    assert last(capsys)["unchanged"] == 1


def test_overwrite_drift_puts_the_task_values_back_once(fakes, capsys):
    linear, tasks = fakes
    tasks.add()
    run(linear, tasks, "mirror", "--apply")
    (issue,) = linear.issues.values()
    issue.update(title="Renamed", state=STATES[3])
    run(linear, tasks, "mirror", "--apply", "--overwrite-drift")
    assert (issue["title"], issue["state"]["id"]) == ("Fix it", "s-todo")
    capsys.readouterr()
    run(linear, tasks, "mirror", "--apply")
    assert last(capsys)["unchanged"] == 1


def test_create_stops_before_the_cap_and_updates_go_on(fakes, capsys):
    linear, tasks = fakes
    linear.add("already there")
    first, _, _ = tasks.add(), tasks.add(), tasks.add()
    assert run(linear, tasks, "mirror", "--apply", LINEAR_ISSUE_CAP="4") == 1
    assert (last(capsys)["capped"], len(linear.issues)) == (1, 3)
    first["title"] = "Still updated"
    run(linear, tasks, "mirror", "--apply", LINEAR_ISSUE_CAP="4")
    assert last(capsys)["updated"] == 1
    assert len(linear.issues) == 3


def test_the_default_cap_is_240(fakes, capsys):
    linear, tasks = fakes
    for _ in range(238):
        linear.add("x")
    tasks.add()
    tasks.add()
    run(linear, tasks, "mirror", "--apply")
    assert len(linear.issues) == 239
    assert last(capsys)["capped"] == 1


def test_a_rate_limit_stops_the_run_and_the_next_one_continues(fakes, capsys):
    linear, tasks = fakes
    for _ in range(3):
        tasks.add()
    linear.limit_after = 1
    assert run(linear, tasks, "mirror", "--apply") == 1
    assert last(capsys)["rate_limited"] == 1
    assert len(linear.issues) == 1
    linear.limit_after = None
    assert run(linear, tasks, "mirror", "--apply") == 0
    assert len(linear.issues) == 3


def test_an_unknown_status_is_reported_and_never_guessed(fakes, capsys):
    linear, tasks = fakes
    linear.states = [s for s in STATES if s["type"] != "completed"]
    tasks.add(status="someday")
    tasks.add(status="done")
    assert run(linear, tasks, "mirror", "--apply") == 1
    assert last(capsys)["unknown_status"] == 2
    assert linear.writes == []


def test_an_archived_task_gets_no_new_copy(fakes):
    linear, tasks = fakes
    tasks.add(archived_at="2026-12-01T00:00:00Z")
    assert run(linear, tasks, "mirror", "--apply") == 0
    assert linear.issues == {}


def test_a_deleted_copy_left_out_of_lists_is_drift_not_a_new_create(fakes, capsys):
    linear, tasks = fakes
    tasks.add()
    run(linear, tasks, "mirror", "--apply")
    (issue,) = linear.issues.values()
    issue["trashed"] = True
    for hidden in (False, True):  # then not even a lookup by id returns it
        linear.unseen = {issue["id"]} if hidden else set()
        capsys.readouterr()
        assert run(linear, tasks, "mirror", "--apply") == 0
        assert last(capsys)["drift"] == 1
    assert linear.writes == ["Create"]


def test_an_edited_link_is_drift_even_when_the_task_changed_too(fakes, capsys):
    linear, tasks = fakes
    task = tasks.add()
    run(linear, tasks, "mirror", "--apply")
    (issue,) = linear.issues.values()
    text = issue["description"].replace("/v1/tasks/number/1", "/elsewhere")
    issue["description"] = text
    task["title"] = "New title"
    capsys.readouterr()
    run(linear, tasks, "mirror", "--apply")
    assert last(capsys)["drift"] == 1
    assert issue["description"] == text


def test_any_state_that_shows_the_status_settles_an_edit(fakes, capsys):
    linear, tasks = fakes
    task = tasks.add()
    run(linear, tasks, "mirror", "--apply")
    (issue,) = linear.issues.values()
    issue["state"] = STATES[3]  # In Review
    task["status"] = "in_progress"
    capsys.readouterr()
    run(linear, tasks, "mirror", "--apply")
    assert last(capsys)["updated"] == 1
    assert issue["state"]["id"] == "s-review"


def test_a_blocked_copy_moves_when_the_team_gets_a_blocked_state(fakes):
    linear, tasks = fakes
    tasks.add(status="blocked")
    run(linear, tasks, "mirror", "--apply")
    (issue,) = linear.issues.values()
    linear.states.append(
        {"id": "s-blocked", "name": "Blocked", "type": "started", "position": 9}
    )
    run(linear, tasks, "mirror", "--apply")
    assert issue["state"]["id"] == "s-blocked"


def test_a_persons_own_copy_of_task_line_stays(fakes):
    linear, tasks = fakes
    task = tasks.add()
    run(linear, tasks, "mirror", "--apply")
    (issue,) = linear.issues.values()
    own = "Copy of task #1 is pinned on my wall"
    issue["description"] = f"{own}\n\n{issue['description']}"
    task["title"] = "New title"
    run(linear, tasks, "mirror", "--apply")
    assert issue["description"].startswith(f"{own}\n\nCopy of task #1 in ")
    assert issue["description"].count("Copy of task #1 in ") == 1


# --- intake -----------------------------------------------------------------------------


def test_intake_moves_each_open_issue_once_and_only_counts_denied_ones(fakes, capsys):
    linear, tasks = fakes
    linear.add("Mine", "s-doing", priority=1)
    linear.add("Secret client text", project=linear.projects[0])
    linear.add("Closed", "s-done")
    assert run(linear, tasks, "intake") == 0
    out = capsys.readouterr().out
    assert "Secret client" not in out
    assert "Client X" not in out
    assert tasks.writes == 0
    tasks.lose = 1
    assert run(linear, tasks, "intake", "--apply") == 1
    assert run(linear, tasks, "intake", "--apply") == 0
    assert "Secret client" not in capsys.readouterr().out
    assert tasks.writes == 1
    (task,) = tasks.tasks
    assert (task["status"], task["priority"], task["tags"]) == (
        "in_progress",
        1,
        ["source:linear"],
    )
    assert linear.writes == []


def test_intake_never_writes_over_a_task_another_run_just_made(fakes, capsys):
    linear, tasks = fakes
    issue = linear.add("Mine")
    tasks.after_list = [
        {"title": "Edited", "external_source": "linear", "external_id": issue["id"]}
    ]
    assert run(linear, tasks, "intake", "--apply") == 0
    assert last(capsys)["has_task"] == 1
    assert tasks.writes == 0
    assert [t["title"] for t in tasks.tasks] == ["Edited"]


def test_intake_never_takes_in_a_mirror_copy(fakes):
    linear, tasks = fakes
    task = tasks.add()
    run(linear, tasks, "mirror", "--apply")
    task["tags"] = []
    assert run(linear, tasks, "intake", "--apply", LINEAR_DENY_PROJECTS="") == 0
    assert tasks.writes == 0


def test_intake_names_a_copy_made_in_linear_and_leaves_it(fakes, capsys):
    linear, tasks = fakes
    tasks.add()
    run(linear, tasks, "mirror", "--apply")
    (issue,) = linear.issues.values()
    duplicate = linear.add("Fix it", description=issue["description"])
    capsys.readouterr()
    assert run(linear, tasks, "intake", "--apply") == 0
    out = capsys.readouterr().out
    named = {"event": "linear.copied_mirror", "key": f"linear/{duplicate['id']}"}
    assert named in [json.loads(line) for line in out.splitlines()]
    assert tasks.writes == 0


def test_intake_takes_a_started_blocked_state_as_blocked(fakes):
    linear, tasks = fakes
    linear.states.append(
        {"id": "s-blocked", "name": "Blocked", "type": "started", "position": 9}
    )
    linear.add("Stuck", "s-blocked")
    assert run(linear, tasks, "intake", "--apply") == 0
    assert [t["status"] for t in tasks.tasks] == ["blocked"]


@pytest.mark.parametrize(
    "shown", ["{0}", "<{0}>", "[{0}]({0})", "[{0}](<{0}>)"], ids=str
)
def test_a_link_with_brackets_is_unchanged_however_linear_wraps_it(
    fakes, capsys, shown
):
    linear, tasks = fakes
    tasks.add()
    template = {"LINEAR_MIRROR_TASK_URL": "https://tasks.test/a_(b)/[c]/{number}"}
    run(linear, tasks, "mirror", "--apply", **template)
    (issue,) = linear.issues.values()
    link = "https://tasks.test/a_(b)/[c]/1"
    issue["description"] = issue["description"].replace(link, shown.format(link))
    capsys.readouterr()
    run(linear, tasks, "mirror", "--apply", **template)
    assert last(capsys)["unchanged"] == 1
    other = f"[{link}](https://elsewhere.test)"
    issue["description"] = issue["description"].replace(shown.format(link), other)
    run(linear, tasks, "mirror", "--apply", **template)
    assert last(capsys)["drift"] == 1


def test_an_edited_status_in_our_line_is_drift(fakes, capsys):
    linear, tasks = fakes
    tasks.add(status="blocked")  # no Blocked state: only the text says so
    run(linear, tasks, "mirror", "--apply")
    (issue,) = linear.issues.values()
    text = issue["description"]
    for said in ("done", "on hold"):
        issue["description"] = text.replace("status: blocked", f"status: {said}")
        capsys.readouterr()
        run(linear, tasks, "mirror", "--apply")
        assert last(capsys)["drift"] == 1
        run(linear, tasks, "mirror", "--apply", "--overwrite-drift")
        assert issue["description"] == text


@pytest.mark.parametrize(
    "failure",
    [
        httpx.Response(503),
        httpx.Response(200, json={"errors": [{"message": "Internal error"}]}),
        httpx.ReadTimeout("lost"),
    ],
    ids=["503", "other error", "timeout"],
)
def test_a_failed_read_of_one_issue_is_an_error_not_drift(fakes, capsys, failure):
    linear, tasks = fakes
    tasks.add(external_source="linear", external_id=str(uuid.uuid4()))
    tasks.add()

    def flaky(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body["variables"].get("id") != tasks.tasks[0]["external_id"]:
            return linear(request)
        if isinstance(failure, Exception):
            raise failure
        return failure

    assert run(flaky, tasks, "mirror", "--apply") == 1
    summary = last(capsys)
    assert (summary["error"], summary.get("drift"), summary["created"]) == (1, None, 1)


def test_text_added_to_the_marker_line_is_drift(fakes, capsys):
    linear, tasks = fakes
    task = tasks.add()
    run(linear, tasks, "mirror", "--apply")
    (issue,) = linear.issues.values()
    issue["description"] += " and a note of mine"
    text = issue["description"]
    capsys.readouterr()
    run(linear, tasks, "mirror", "--apply")
    assert last(capsys)["drift"] == 1
    task["title"] = "New title"
    run(linear, tasks, "mirror", "--apply")
    assert issue["description"] == text
    run(linear, tasks, "mirror", "--apply", "--overwrite-drift")
    assert "and a note of mine" in issue["description"]


def test_leading_spaces_of_a_persons_text_stay(fakes):
    linear, tasks = fakes
    task = tasks.add()
    run(linear, tasks, "mirror", "--apply")
    (issue,) = linear.issues.values()
    own = "    indented code"
    issue["description"] = f"{own}\n\n{issue['description']}"
    task["title"] = "New title"
    run(linear, tasks, "mirror", "--apply")
    assert issue["description"].startswith(f"{own}\n\nCopy of task #1 ")


def test_a_new_link_template_never_accepts_an_edit(fakes, capsys):
    linear, tasks = fakes
    tasks.add(status="in_progress")
    run(linear, tasks, "mirror", "--apply")
    (issue,) = linear.issues.values()
    issue["state"] = STATES[3]  # In Review
    before = dict(issue)
    capsys.readouterr()
    new = {"LINEAR_MIRROR_TASK_URL": "https://new.test/{number}"}
    run(linear, tasks, "mirror", "--apply", **new)
    assert last(capsys)["drift"] == 1
    assert issue == before


def taken_in(linear: FakeLinear, tasks: FakeTasks, *args: Any, **more: Any):
    """An issue moved in by intake, its task tagged and mirrored once."""
    issue = linear.add(*args, **more)
    run(linear, tasks, "intake", "--apply")
    (task,) = tasks.tasks
    task["tags"] = [lm.TAG]
    run(linear, tasks, "mirror", "--apply")
    return issue, task


def test_overwriting_a_title_keeps_a_state_that_still_fits(fakes):
    linear, tasks = fakes
    issue, _ = taken_in(linear, tasks, "Mine", "s-review")
    issue["title"] = "Renamed"
    run(linear, tasks, "mirror", "--apply", "--overwrite-drift")
    assert (issue["title"], issue["state"]["id"]) == ("Mine", "s-review")


def test_an_imported_copy_with_no_priority_can_settle(fakes, capsys):
    linear, tasks = fakes
    issue, task = taken_in(linear, tasks, "Mine")
    issue["title"] = task["title"] = "Better"
    capsys.readouterr()
    run(linear, tasks, "mirror", "--apply")
    assert last(capsys)["updated"] == 1
    run(linear, tasks, "mirror", "--apply")
    assert last(capsys)["unchanged"] == 1


def test_an_imported_title_with_double_spaces_is_not_drift(fakes, capsys):
    linear, tasks = fakes
    capsys.readouterr()
    issue, task = taken_in(linear, tasks, "Mine  too")
    assert task["title"] == "Mine too"
    assert "linear.drift" not in capsys.readouterr().out
    assert linear.writes == ["Update"]
    run(linear, tasks, "mirror", "--apply")
    assert last(capsys)["unchanged"] == 1
    assert issue["title"] == "Mine  too"


def test_a_team_on_a_later_page_is_found(fakes):
    linear, tasks = fakes
    linear.other_teams = [{"id": "t0", "key": "OPS", "states": {"nodes": STATES}}]
    tasks.add()
    assert run(linear, tasks, "mirror", "--apply", LINEAR_TEAM_KEY="SE") == 0
    assert linear.writes == ["Create"]


def test_intake_reports_an_unknown_state_type(fakes, capsys):
    linear, tasks = fakes
    linear.states.append({"id": "s-new", "name": "?", "type": "parked", "position": 9})
    linear.add("x", "s-new")
    assert run(linear, tasks, "intake", "--apply") == 1
    assert last(capsys)["unknown_status"] == 1
    assert tasks.writes == 0


@pytest.mark.parametrize("state", ["s-backlog", "s-doing"])
def test_an_issue_taken_in_and_tagged_is_its_own_copy(fakes, capsys, state):
    linear, tasks = fakes
    issue = linear.add("Mine", state, description="original text")
    run(linear, tasks, "intake", "--apply")
    (task,) = tasks.tasks
    task["tags"] = [lm.TAG]
    run(linear, tasks, "mirror", "--apply")
    assert (issue["state"]["id"], issue["priority"]) == (state, 0)
    assert issue["description"].startswith("original text\n\nCopy of task #1 ")
    assert linear.writes == ["Update"]
    capsys.readouterr()
    run(linear, tasks, "mirror", "--apply")
    assert last(capsys)["unchanged"] == 1
    assert len(linear.issues) == 1


@pytest.mark.parametrize(
    ("env", "argv"),
    [
        ({"LINEAR_API_KEY": ""}, ("mirror",)),
        ({"LINEAR_API_KEY": f"{FAKE_KEY}\nX"}, ("mirror",)),
        ({"LINEAR_DENY_PROJECTS": "Client X,Clinet Y"}, ("intake", "--apply")),
        ({"EMPIRE_TASKS_API_URL": "http://tasks.test"}, ("mirror",)),
        ({"LINEAR_ISSUE_CAP": "many"}, ("mirror",)),
    ],
)
def test_bad_configuration_exits_2_and_shows_no_value(fakes, capsys, env, argv):
    linear, tasks = fakes
    linear.add("x")
    assert run(linear, tasks, *argv, **env) == 2
    out = capsys.readouterr().out
    assert FAKE_KEY not in out
    assert "Clinet" not in out
    assert tasks.writes == 0


def test_intake_refuses_to_run_without_a_deny_list(capsys):
    env = environment()
    del env["LINEAR_DENY_PROJECTS"]
    assert lm.main(["intake"], env) == 2
    assert last(capsys)["missing"] == ["LINEAR_DENY_PROJECTS"]


def test_an_error_answer_never_prints_its_message(fakes, capsys):
    _, tasks = fakes
    tasks.add()

    def refuse(request: httpx.Request) -> httpx.Response:
        error = {"message": f"bad {FAKE_KEY}", "extensions": {"code": "FORBIDDEN"}}
        return httpx.Response(400, json={"errors": [error]})

    assert run(refuse, tasks, "mirror", "--apply") == 1
    out = capsys.readouterr().out
    assert FAKE_KEY not in out
    assert "400 FORBIDDEN" in out


# --- against the real Tasks API ---------------------------------------------------------


def test_against_the_real_tasks_api(client, token, world, capsys):
    app = TestClient(client.app, headers=token(world.owner, world.alpha))

    def forward(request: httpx.Request) -> httpx.Response:
        response = app.request(
            request.method,
            request.url.raw_path.decode(),
            content=request.content,
            headers={"Content-Type": "application/json"},
        )
        return httpx.Response(response.status_code, content=response.content)

    linear = FakeLinear()
    issue = linear.add(f"Real API {uuid.uuid4().hex[:6]}")
    task = {"title": "Mirror me", "tags": [lm.TAG]}
    created = app.post("/v1/tasks", json=task).json()
    none = {"LINEAR_DENY_PROJECTS": ""}
    assert run(linear, forward, "intake", "--apply", **none) == 0
    assert app.get(f"/v1/tasks/external/linear/{issue['id']}").status_code == 200
    run(linear, forward, "mirror", "--apply")
    assert lm.copy_id(created["id"]) in linear.issues
    writes = list(linear.writes)
    capsys.readouterr()
    assert run(linear, forward, "intake", "--apply", **none) == 0
    assert "created" not in last(capsys)
    assert run(linear, forward, "mirror", "--apply") == 0
    assert linear.writes == writes
