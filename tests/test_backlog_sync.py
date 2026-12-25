"""Backlog sync: source mapping, Markdown parsing, and idempotent upserts against the real API."""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from test_tasks_api import client, keys, token, world  # noqa: F401  (fixtures)

from empire_platform import backlog_sync as sync

OWNER_REPO = "bookchaowalit-website/productivity-tracking-web"


def issue(number: int, **extra) -> dict:
    return {
        "repository_url": f"https://api.github.com/repos/{OWNER_REPO}",
        "number": number,
        "title": f"Issue {number}",
        "html_url": f"https://github.com/{OWNER_REPO}/issues/{number}",
        "state": "open",
        "state_reason": None,
        "labels": [{"name": "autopilot"}, {"name": "autopilot:todo"}, {"name": "P1"}],
        "author_association": "OWNER",
        **extra,
    }


SENTRY = {
    "id": "7798457520",
    "shortId": "ATLAS-1",
    "project": {"slug": "devtools-awesome-atlas"},
    "title": "ValueError: no repo for someone@example.com",
    "metadata": {"type": "ValueError", "value": "no repo for someone@example.com"},
    "culprit": "awesome_api.sync in _capture",
    "level": "error",
    "permalink": "https://personal-yu0.sentry.io/issues/7798457520/",
    "firstSeen": "2026-10-18T08:02:46Z",
    "substatus": "ongoing",
}

REVIEW = """---
status: current
---
# PRJ-042 — Outcome Review 1 (T+30)

| Field | Value |
|---|---|
| Review ID | OR-007 |
| Project / product ID | PRJ-042 |
| Status | decided |

## Decisions and actions

| # | Decision | Type | Owner | Due | Tracked in |
|---|---|---|---|---|---|
| 1 | Simplify sign-up step 2 | backlog item | Owner | 2026-11-30 | |
| 2 | Test a shorter onboarding | experiment | Owner | | EXP-003 |
| 3 | Keep the pricing page | persevere | Owner | | |
| 4 | [e.g. Simplify KYC step 2] | backlog item | [Owner] | [YYYY-MM-DD] | |
"""

INCIDENT = """# Incident Review

| Field | Value |
|---|---|
| Incident ID/severity | INC-03 / SEV2 |

## Review

| Action | Type/prevention-detection-recovery | Owner | Due date | Status/evidence |
|---|---|---|---|---|
| Add a timeout alert | detection | Owner | 2026-11-05 | open |
| Retry the README fetch | recovery | Owner | | done in abc123 |
|  |  |  |  |  |
"""


# --- mapping and parsing ------------------------------------------------------------


def test_github_issue_maps_state_labels_and_priority():
    item = sync.github_item(issue(9))
    assert item.key == f"github/{OWNER_REPO}#9"
    assert item.body["status"] == "todo"
    assert item.body["priority"] == 2  # P1
    assert item.body["project"] == "productivity-tracking-web"
    assert item.body["tags"] == ["autopilot", "autopilot:todo", "p1", "source:github"]
    doing = issue(9, labels=[{"name": "autopilot:doing"}])
    assert sync.github_item(doing).body["status"] == "in_progress"
    assert "priority" not in sync.github_item(doing).body
    done = sync.github_item(issue(9, state="closed", state_reason="completed"))
    assert (done.body["status"], done.archive_reason) == ("done", None)
    dropped = sync.github_item(issue(9, state="closed", state_reason="not_planned"))
    assert dropped.body["status"] == "cancelled"
    assert dropped.archive_reason


def test_sentry_title_never_falls_back_to_the_message_and_cleans_the_location():
    bare = {**SENTRY, "metadata": {}, "culprit": "/u/someone@example.com?token=abc"}
    title = sync.sentry_item(bare).body["title"]
    assert "@" not in title
    assert "token=" not in title
    assert ": error at" in title


def test_sentry_item_never_copies_the_exception_message():
    item = sync.sentry_item(SENTRY)
    assert item.key == "sentry/devtools-awesome-atlas/7798457520"
    assert "example.com" not in json.dumps(item.body)
    assert item.body["title"].startswith("[sentry] devtools-awesome-atlas: ValueError")
    assert "status" not in item.body  # tasks-api keeps a done task done
    regressed = sync.sentry_item({**SENTRY, "substatus": "regressed"})
    assert regressed.body["status"] == "todo"


def frame(file: str, line: Any, function: str, own: bool = True, **more: Any) -> dict:
    return {
        "filename": file,
        "absPath": f"/app/{file}",
        "lineNo": line,
        "function": function,
        "inApp": own,
        **more,
    }


def event(*frames: dict[str, Any]) -> dict[str, Any]:
    value = {
        "type": "ValueError",
        "value": "no repo for someone@example.com",
        "stacktrace": {"frames": list(frames)},
    }
    return {
        "entries": [
            {"type": "breadcrumbs", "data": {"values": [{"message": "u-123"}]}},
            {"type": "exception", "data": {"values": [value]}},
        ],
        "user": {"email": "someone@example.com"},
        "platform": "python",
    }


def test_sentry_item_names_the_places_in_the_projects_own_code():
    item = sync.sentry_item(
        SENTRY,
        event(
            frame("starlette/routing.py", 10, "app", own=False),
            frame("awesome_api/app.py", 44, "health", vars={"email": "a@example.com"}),
            frame("src/app/[locale]/page.tsx", 7, "Page", context=[[7, "secret line"]]),
        ),
    )
    text = item.body["description"]
    assert text.endswith(
        "- awesome_api/app.py:44 in health\n- src/app/[locale]/page.tsx:7 in Page"
    )
    assert "starlette" not in text
    for private in ("example.com", "u-123", "secret line"):
        assert private not in json.dumps(item.body)


@pytest.mark.parametrize(
    ("file", "full"),
    [
        ("alice/x.js", None),
        ("alice/x.js", "https://a.example/alice/x.js"),
        ("alice/x.js", "app:///alice/x.js"),
        ("alice/x.js", "webpack:///alice/x.js"),
        ("alice/x.py", "/home/alice/x.py"),
        ("alice/x.py", "/Users/alice/x.py"),
        ("alice/x.py", "C:\\Users\\alice\\x.py"),
        ("alice/x.py", "/app/../home/alice/x.py"),
        ("alice/x.py", "/app/%2e%2e/home/alice/x.py"),
        ("/home/alice/x.py", "/app//home/alice/x.py"),
        ("//cdn.example/users/alice/x.js", "/app///cdn.example/users/alice/x.js"),
        ("alice/x.py", "/app/a//alice/x.py"),
        ("someone@example.com/x.py", "/app/someone@example.com/x.py"),
        ("other/x.py", "/app/api/x.py"),
        ("i/x.py", "/app/api/x.py"),
        ("", "/app/api/x.py"),
    ],
)
def test_only_files_of_the_image_are_code_places(file, full):
    # one at a time: the list of places is cut to the last few
    assert sync.sentry_places(event(frame(file, 1, "f", absPath=full))) == []


@pytest.mark.parametrize("platform", ["javascript", "other", None])
def test_only_server_errors_have_code_places(platform):
    # in a browser a file name can be the address of the page
    one = event(frame("accounts/alice/x.js", 1, "f"))
    assert sync.sentry_places(one) == ["accounts/alice/x.js:1 in f"]
    assert sync.sentry_places({**one, "platform": platform}) == []


@pytest.mark.parametrize(
    ("file", "line", "function", "full", "place"),
    [
        ("app/ok.py", 3, "handler for a@example.com", "/app/app/ok.py", "app/ok.py:3"),
        ("app/host.py", 17, "alice.dev", "/app/app/host.py", "app/host.py:17"),
        ("server.py", 18, "get", "/app/server.py", "server.py:18 in get"),
        ("/app/dist/s.mjs", 8, "run", "/app/dist/s.mjs", "/app/dist/s.mjs:8 in run"),
        ("ssl.py", 9, "read", "/usr/local/lib/python3.12/ssl.py", "ssl.py:9 in read"),
        (
            "d/[...s]/page.tsx",
            13,
            "P",
            "/app/d/[...s]/page.tsx",
            "d/[...s]/page.tsx:13 in P",
        ),
        ("app/true.py", True, "f", "/app/app/true.py", None),
    ],
)
def test_sentry_places_name_plain_code(file, line, function, full, place):
    found = sync.sentry_places(event(frame(file, line, function, absPath=full)))
    assert found == ([place] if place else [])


def test_sentry_places_take_the_last_few_and_survive_any_shape():
    assert sync.sentry_places({}) == []
    for shape in ([None], [1], ["x"], [{"stacktrace": {"frames": [None]}}], 5):
        entry = {"type": "exception", "data": {"values": shape}}
        assert sync.sentry_places({"platform": "python", "entries": [entry]}) == []
    for entries in ([None], [{"type": "exception", "data": None}], 5):
        assert sync.sentry_places({"platform": "python", "entries": entries}) == []
    library = [frame(f"lib/m{n}.py", n, "f", own=False) for n in range(9)]
    assert sync.sentry_places(event(*library))[-1] == "lib/m8.py:8 in f"
    assert len(sync.sentry_places(event(*library))) == sync.PLACE_FRAMES


def test_a_task_keeps_the_places_it_has_when_the_first_event_expires():
    first = sync.sentry_item(SENTRY, event(frame("app/a.py", 5, "f")))
    later = sync.sentry_item(SENTRY, event(frame("app/b.py", 6, "g")))
    assert "description" not in sync.changes(later, first.body)
    assert "description" in sync.changes(later, sync.sentry_item(SENTRY).body)
    other = sync.Item("outcome-review", "OR-1#1", {"description": "new"})
    assert "description" in sync.changes(other, {"description": sync.PLACES_HEAD})


@pytest.mark.parametrize(
    ("status", "body", "changed"),
    [
        (200, event(frame("app/a.py", 5, "f")), ["description"]),
        (404, {}, []),
        (500, {}, []),
        (200, "not an event", []),
        (200, {}, []),
        (200, {"entries": [None]}, []),
        (200, {"entries": []}, []),
    ],
)
def test_an_event_that_cannot_be_read_leaves_the_description_alone(
    status, body, changed
):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/events/oldest/"):
            assert request.url.path.endswith("/issues/7798457520/events/oldest/")
            return httpx.Response(status, json=body)
        return httpx.Response(200, json=[SENTRY])

    report = sync.Report()
    items = sync.collect(["sentry"], None, mock(handler), [], "o", report)
    assert report.counts["errors"] == 0  # the issue still becomes a task
    assert items[0].body["description"]  # a new task is never without one
    have = {**items[0].body, "description": "places found on an earlier run"}
    assert list(sync.changes(items[0], have)) == changed


@pytest.mark.parametrize(("status", "reads"), [(500, sync.EVENT_FAILURES), (404, 9)])
def test_events_that_keep_failing_are_given_up_for_the_run(status, reads):
    asked = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/events/oldest/"):
            asked.append(request.url.path)
            return httpx.Response(status)
        return httpx.Response(200, json=[{**SENTRY, "id": str(n)} for n in range(9)])

    items = sync.collect(["sentry"], None, mock(handler), [], "o", sync.Report())
    assert (len(items), len(asked)) == (9, reads)


def test_every_issue_gets_its_turn_when_events_fail(monkeypatch):
    first = set()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/events/oldest/"):
            first.add(request.url.path)
            return httpx.Response(500)
        return httpx.Response(200, json=[{**SENTRY, "id": str(n)} for n in range(9)])

    for hour in range(9):
        monkeypatch.setattr(sync.time, "time", lambda hour=hour: hour * 3600.0)
        sync.collect(["sentry"], None, mock(handler), [], "o", sync.Report())
    assert len(first) == 9


def test_slow_events_never_cost_an_issue(monkeypatch):
    monkeypatch.setattr(sync, "EVENT_SECONDS", 0)
    order = []

    def handler(request: httpx.Request) -> httpx.Response:
        order.append(request.url.path)
        first = "cursor" not in str(request.url)
        link = (
            f'<https://test/next?cursor=1>; rel="next"; results="{str(first).lower()}"'
        )
        return httpx.Response(
            200, json=[{**SENTRY, "id": str(first)}], headers={"link": link}
        )

    items = sync.collect(["sentry"], None, mock(handler), [], "o", sync.Report())
    assert len(items) == 2
    assert not [p for p in order if p.endswith("/events/oldest/")]


def test_outcome_review_rows_become_tasks_and_placeholders_do_not():
    url = f"https://github.com/{OWNER_REPO}/blob/main/docs/or-007.md"
    items = sync.outcome_review_items(REVIEW, url, OWNER_REPO)
    assert [i.key for i in items] == [
        "outcome-review/OR-007#1",
        "outcome-review/OR-007#2",
    ]
    first, second = items
    assert first.body["due_date"] == "2026-11-30"
    assert first.body["tags"] == ["source:outcome-review", "type:feature"]
    assert second.body["tags"] == ["source:outcome-review", "type:experiment"]
    assert "PRJ-042" in first.body["description"]
    draft = REVIEW.replace("| Status | decided |", "| Status | reviewed |")
    assert sync.outcome_review_items(draft, url, OWNER_REPO) == []


def test_incident_actions_become_tasks():
    items = sync.incident_items(INCIDENT, "https://example.test/inc-03", OWNER_REPO)
    assert [i.key for i in items] == ["incident/INC-03#1", "incident/INC-03#2"]
    assert items[0].body["tags"] == ["source:incident", "type:chore"]
    assert items[0].body["due_date"] == "2026-11-05"
    assert items[1].body["status"] == "done"
    assert items[1].body["tags"] == ["source:incident", "type:fix"]


def test_templates_are_never_read_as_records():
    assert sync._is_template("templates/sdlc/outcome-review.md", REVIEW)
    assert sync._is_template("docs/x.md", "---\nstatus: template\n---\n")
    assert not sync._is_template("docs/reviews/or-007.md", REVIEW)


# --- sources over HTTP (mocked; never the live services) -------------------------------


def mock(handler) -> httpx.Client:
    return httpx.Client(
        base_url="https://api.test", transport=httpx.MockTransport(handler)
    )


def test_github_search_skips_pull_requests_and_pages():
    queries = []

    def handler(request: httpx.Request) -> httpx.Response:
        queries.append(request.url.params["q"])
        page = int(request.url.params["page"])
        if "is:open" in request.url.params["q"] and page == 1:
            items = [issue(n) for n in range(100)]
            items[0]["pull_request"] = {}
            return httpx.Response(200, json={"items": items})
        if page == 2:
            return httpx.Response(
                200,
                json={
                    "items": [
                        issue(500),
                        issue(501, author_association="NONE"),
                        issue(
                            502,
                            author_association="CONTRIBUTOR",
                            user={"login": "github-actions[bot]"},
                        ),
                        issue(  # the same bot in a repo that is not an autopilot repo
                            503,
                            author_association="CONTRIBUTOR",
                            user={"login": "github-actions[bot]"},
                            repository_url="https://api.github.com/repos/bookchaowalit/other",
                        ),
                    ]
                },
            )
        return httpx.Response(200, json={"items": []})

    found = list(sync.github_issues(mock(handler), ["a", "b"], [OWNER_REPO]))
    # 99 + 2 from page 2 (one by the autopilot repo's workflow bot); the PR, the
    # outside author's issue and the bot outside an autopilot repo are dropped
    assert len(found) == 101
    assert all("user:a user:b" in q and "label:autopilot,backlog" in q for q in queries)


def test_sentry_follows_the_cursor_only_while_results_remain():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if len(calls) == 1:
            nxt = '<https://api.test/next>; rel="next"; results="true"; cursor="1"'
            return httpx.Response(200, json=[SENTRY], headers={"link": nxt})
        nxt = '<https://api.test/end>; rel="next"; results="false"; cursor="2"'
        return httpx.Response(200, json=[SENTRY], headers={"link": nxt})

    assert len(list(sync.sentry_issues(mock(handler), "personal-yu0"))) == 2
    assert len(calls) == 2


def test_sentry_retries_a_page_that_times_out_once():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if len(calls) == 1:
            raise httpx.ReadTimeout("slow", request=request)
        return httpx.Response(200, json=[SENTRY])

    assert len(list(sync.sentry_issues(mock(handler), "personal-yu0"))) == 1
    assert len(calls) == 2


def test_sentry_gives_up_after_the_retry_times_out_too():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    with pytest.raises(httpx.ReadTimeout):
        list(sync.sentry_issues(mock(handler), "personal-yu0"))


def test_sentry_api_uses_the_organisation_region_host():
    # The global host proxies to the region and is the one that timed out in production.
    assert sync.SENTRY_API == "https://us.sentry.io/api/0"


def test_a_failing_source_is_reported_and_the_others_still_run(capsys):
    def down(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502)

    def sentry_ok(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[SENTRY])

    report = sync.Report()
    items = sync.collect(
        ["github", "sentry"], mock(down), mock(sentry_ok), ["a"], "o", report
    )
    assert [i.source for i in items] == ["sentry"]
    assert report.counts["errors"] == 1
    assert '"status": 502' in capsys.readouterr().out


def test_missing_configuration_exits_2(capsys):
    assert sync.main([], env={}) == 2
    out = json.loads(capsys.readouterr().out)
    assert out["error"] == "missing_config"
    assert "BACKLOG_SYNC_TOKEN" in out["missing"]
    assert (
        sync.main(["--dry-run", "--sources", "sentry"], env={"SENTRY_AUTH_TOKEN": " "})
        == 2
    )


# --- against the real tasks-api (embedded PostgreSQL) ---------------------------------


@pytest.fixture
def api(client, token, world):
    """A real httpx.Client (what production uses) whose transport is the tasks-api app."""
    owner = token(world.owner, world.alpha)
    app = TestClient(client.app, headers=owner)

    def forward(request: httpx.Request) -> httpx.Response:
        response = app.request(
            request.method,
            request.url.raw_path.decode(),  # keeps the percent-encoding the sync sent
            content=request.content,
            headers={
                "Content-Type": "application/json",
                **{k: v for k, v in request.headers.items() if k == "if-match"},
            },
        )
        return httpx.Response(response.status_code, content=response.content)

    http = httpx.Client(
        base_url="http://tasks.test", transport=httpx.MockTransport(forward)
    )
    return sync.TasksApi(http), owner


def unique(item: sync.Item) -> sync.Item:
    """Same item under a key no other test uses."""
    return sync.Item(
        item.source,
        f"{item.external_id}-{uuid.uuid4().hex[:6]}",
        item.body,
        item.archive_reason,
    )


def test_second_run_writes_nothing_and_dry_run_never_writes(api, client):
    tasks, _owner = api
    items = [unique(sync.github_item(issue(9))), unique(sync.sentry_item(SENTRY))]
    dry = sync.Report()
    sync.apply(items, tasks, dry, dry_run=True)
    assert dry.counts["would_create"] == 2
    assert all(tasks.get(i) is None for i in items)

    first, second = sync.Report(), sync.Report()
    sync.apply(items, tasks, first, dry_run=False)
    sync.apply(items, tasks, second, dry_run=False)
    assert first.counts["created"] == 2
    assert (
        second.counts["unchanged"],
        second.counts["updated"],
        second.counts["created"],
    ) == (2, 0, 0)
    stored = tasks.get(items[0])
    assert stored is not None
    assert stored["external_id"].endswith(items[0].external_id[-6:])
    assert stored["external_url"] == items[0].body["external_url"]


def test_source_edits_update_only_sync_fields_and_keep_owner_priority(api, client):
    tasks, owner = api
    item = unique(sync.github_item(issue(10)))
    sync.apply([item], tasks, sync.Report(), dry_run=False)
    task = tasks.get(item)
    assert task is not None
    assert task["priority"] == 2
    client.patch(
        f"/v1/tasks/{task['id']}", json={"priority": 1}, headers=owner
    ).raise_for_status()

    renamed = sync.Item(
        item.source, item.external_id, {**item.body, "title": "Renamed upstream"}
    )
    report = sync.Report()
    sync.apply([renamed], tasks, report, dry_run=False)
    after = tasks.get(item)
    assert report.counts["updated"] == 1
    assert after is not None
    assert (after["title"], after["priority"]) == (
        "Renamed upstream",
        1,
    )


def test_issue_closed_as_not_planned_is_cancelled_and_archived(api):
    tasks, _ = api
    open_item = unique(sync.github_item(issue(11)))
    sync.apply([open_item], tasks, sync.Report(), dry_run=False)
    closed = sync.github_item(issue(11, state="closed", state_reason="not_planned"))
    closed = sync.Item(
        closed.source, open_item.external_id, closed.body, closed.archive_reason
    )
    report = sync.Report()
    sync.apply(
        [closed, closed], tasks, report, dry_run=False
    )  # the duplicate is skipped
    task = tasks.get(closed)
    assert task is not None
    assert task["status"] == "cancelled"
    assert task["archived_at"]
    assert (report.counts["updated"], report.counts["archived"]) == (1, 1)


def test_sentry_regression_reopens_a_done_task_but_ongoing_does_not(api, client):
    tasks, owner = api
    item = unique(sync.sentry_item(SENTRY))
    sync.apply([item], tasks, sync.Report(), dry_run=False)
    task = tasks.get(item)
    assert task is not None
    client.post(f"/v1/tasks/{task['id']}/complete", headers=owner).raise_for_status()
    sync.apply([item], tasks, quiet := sync.Report(), dry_run=False)
    assert quiet.counts["unchanged"] == 1
    regressed = sync.Item(
        item.source, item.external_id, {**item.body, "status": "todo"}
    )
    sync.apply([regressed], tasks, sync.Report(), dry_run=False)
    reopened = tasks.get(item)
    assert reopened is not None
    assert reopened["status"] == "todo"


def test_an_api_error_on_one_item_does_not_stop_the_rest(api):
    tasks, _ = api
    bad = sync.Item(
        "github", "x#1", {"title": "", "status": "todo"}
    )  # empty title -> 422
    good = unique(sync.github_item(issue(12)))
    report = sync.Report()
    sync.apply([bad, good], tasks, report, dry_run=False)
    assert (report.counts["errors"], report.counts["created"]) == (1, 1)


def test_a_task_edited_after_the_read_is_not_overwritten(api, client):
    tasks, owner = api
    item = unique(sync.github_item(issue(13)))
    sync.apply([item], tasks, sync.Report(), dry_run=False)
    task = tasks.get(item)
    assert task is not None
    client.patch(
        f"/v1/tasks/{task['id']}", json={"title": "Owner's edit"}, headers=owner
    ).raise_for_status()
    with pytest.raises(httpx.HTTPStatusError) as stale:
        tasks.put(item, {"title": "From GitHub"}, task["version"])
    assert stale.value.response.status_code == 412
    kept = tasks.get(item)
    assert kept is not None
    assert kept["title"] == "Owner's edit"


# --- transient tasks-api failures (2026-11-18: RemoteProtocolError / ReadTimeout runs) ---


def tasks_api(handler, sleeps: list[float] | None = None) -> sync.TasksApi:
    http = httpx.Client(
        base_url="http://tasks.test", transport=httpx.MockTransport(handler)
    )
    return sync.TasksApi(
        http, sleep=(sleeps.append if sleeps is not None else lambda _s: None)
    )


ITEM = sync.Item("github", "o/r#1", {"title": "T", "status": "todo"})


@pytest.mark.parametrize(
    "error", [httpx.RemoteProtocolError, httpx.ReadTimeout, httpx.ConnectError]
)
def test_tasks_api_retries_a_transient_transport_error(error):
    calls, sleeps = [], []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        if len(calls) == 1:
            raise error("blip", request=request)
        return httpx.Response(200, json={"number": 1})

    assert tasks_api(handler, sleeps).get(ITEM) == {"number": 1}
    assert len(calls) == 2
    assert len(sleeps) == 1


def test_tasks_api_retries_a_503_then_succeeds():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(503) if len(calls) < 3 else httpx.Response(404)

    assert tasks_api(handler).get(ITEM) is None
    assert len(calls) == 3


def test_tasks_api_gives_up_after_the_last_attempt():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        raise httpx.ReadTimeout("slow", request=request)

    with pytest.raises(httpx.ReadTimeout):
        tasks_api(handler).get(ITEM)
    assert len(calls) == sync.TASKS_API_ATTEMPTS


def test_tasks_api_never_retries_a_client_error():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(412)

    with pytest.raises(httpx.HTTPStatusError):
        tasks_api(handler).put(ITEM, ITEM.body, version=3)
    assert len(calls) == 1


@pytest.mark.parametrize("error", [httpx.RemoteProtocolError, httpx.ReadTimeout])
def test_tasks_api_never_repeats_a_write_whose_outcome_is_unknown(error):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        raise error("lost", request=request)

    api = tasks_api(handler)
    with pytest.raises(error):
        api.put(ITEM, ITEM.body)
    with pytest.raises(error):
        api.archive("t1", "closed")
    assert calls == ["PUT", "POST"]


def test_tasks_api_never_repeats_a_write_even_if_it_never_connected():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(httpx.ConnectError):
        tasks_api(handler).put(ITEM, ITEM.body)
    assert calls == ["PUT"]


def test_a_request_timeout_never_reaches_past_the_deadline():
    clock, seen = FakeClock(), []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.extensions["timeout"]["read"])
        return httpx.Response(404)

    http = httpx.Client(
        base_url="http://tasks.test", transport=httpx.MockTransport(handler)
    )
    api = sync.TasksApi(http, sleep=lambda s: None, clock=clock, budget=12)
    api.get(ITEM)
    clock.now = 11.5
    api.get(ITEM)
    assert seen == [12, 1.0]


def test_tasks_api_never_repeats_a_write_on_a_5xx():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(503)

    with pytest.raises(httpx.HTTPStatusError):
        tasks_api(handler).put(ITEM, ITEM.body)
    assert len(calls) == 1


def test_tasks_api_stops_retrying_once_the_run_budget_is_spent():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        raise httpx.ReadTimeout("down", request=request)

    api = tasks_api(handler)
    for _ in range(10):
        with pytest.raises(httpx.ReadTimeout):
            api.get(ITEM)
    # 10 reads, 8 retries in total: the run cannot stretch past the hourly cron.
    assert len(calls) == 10 + sync.TASKS_API_RETRY_BUDGET
    assert api.retries_left == 0


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_no_request_starts_after_the_run_deadline():
    clock, calls = FakeClock(), []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        clock.now += 30  # every call times out after 30 s
        raise httpx.ReadTimeout("slow", request=request)

    http = httpx.Client(
        base_url="http://tasks.test", transport=httpx.MockTransport(handler)
    )
    api = sync.TasksApi(http, sleep=lambda s: None, clock=clock, budget=100)
    report = sync.Report()
    items = [
        sync.Item("github", f"o/r#{i}", {"title": "T", "status": "todo"})
        for i in range(20)
    ]
    sync.apply(items, api, report, dry_run=False)
    # 100 s of budget at 30 s per call: at most 4 calls, then the 20 items fail fast.
    assert len(calls) <= 4
    assert report.counts["errors"] == 20


def test_a_retry_that_cannot_finish_before_the_deadline_is_not_started():
    clock, calls = FakeClock(), []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        clock.now += 10
        raise httpx.ReadTimeout("slow", request=request)

    http = httpx.Client(
        base_url="http://tasks.test", transport=httpx.MockTransport(handler)
    )
    api = sync.TasksApi(http, sleep=lambda s: None, clock=clock, budget=40)
    with pytest.raises(httpx.ReadTimeout):
        api.get(ITEM)
    # after the first call (t=10) a retry needs 2 s backoff + 30 s timeout > 40 s left: none.
    assert len(calls) == 1


# --- one GitHub token per owner (a fine-grained PAT covers a single owner) ------------


def test_owner_tokens_fall_back_to_the_default_token():
    tokens = sync.owner_tokens(
        ["bookchaowalit", "bookchaowalit-website", "bookchaowalit-ai"],
        default="d",
        mapping=" bookchaowalit-website = w ,bookchaowalit-ai=a,stranger=s",
    )
    assert tokens == {
        "bookchaowalit": "d",
        "bookchaowalit-website": "w",
        "bookchaowalit-ai": "a",
    }


def test_owner_tokens_without_a_token_or_malformed_entries_never_echo_values():
    with pytest.raises(ValueError, match=r"^no GitHub token for owner\(s\): b$"):
        sync.owner_tokens(["a", "b"], default="", mapping="a=secret-a")
    with pytest.raises(
        ValueError, match=r"^BACKLOG_SYNC_GITHUB_TOKENS entry 1 is not owner=token$"
    ):
        sync.owner_tokens(["a"], default="d", mapping="secret-without-owner")


def test_each_owner_group_is_searched_with_its_own_client_and_failures_stay_local(
    capsys,
):
    seen: dict[str, list[str]] = {"default": [], "web": []}

    def handler(name: str, status: int = 200):
        def handle(request: httpx.Request) -> httpx.Response:
            seen[name].append(request.url.params["q"])
            if status != 200:
                return httpx.Response(status)
            return httpx.Response(200, json={"items": [issue(len(seen[name]))]})

        return handle

    default, web = mock(handler("default")), mock(handler("web", 403))
    report = sync.Report()
    items = sync.collect(
        ["github"],
        {"a": default, "b": default, "web": web},
        None,
        ["a", "b", "web"],
        "o",
        report,
        [OWNER_REPO],
    )
    # one search per state for the owners sharing a token; the other owner's own client
    assert all("user:a user:b" in q and "user:web" not in q for q in seen["default"])
    assert seen["web"]
    assert all(q.endswith("user:web") for q in seen["web"])
    assert len(items) == 2  # the 403 owner is skipped, the rest still sync
    assert report.counts["errors"] == 1
    out = capsys.readouterr().out
    assert '"owners": "web"' in out
    assert '"status": 403' in out


def test_main_reports_an_owner_without_a_token_as_missing_config(capsys):
    env = {
        "BACKLOG_SYNC_GITHUB_OWNERS": "a,b",
        "BACKLOG_SYNC_GITHUB_TOKENS": "a=sekrit-a",
    }
    assert sync.main(["--dry-run", "--sources", "github"], env=env) == 2
    out = json.loads(capsys.readouterr().out)
    assert out["error"] == "missing_config"
    assert out["detail"] == "no GitHub token for owner(s): b"
    assert "sekrit" not in json.dumps(out)


def test_owner_names_match_tokens_case_insensitively():
    tokens = sync.owner_tokens(
        ["BookChaowalit-Website"], default="", mapping="bookchaowalit-website=w"
    )
    assert tokens == {"BookChaowalit-Website": "w"}


def test_no_github_owners_is_missing_config_not_a_crash(capsys):
    with pytest.raises(ValueError, match=r"^no GitHub owners configured$"):
        sync.owner_tokens([], default="d", mapping="")
    env = {"BACKLOG_SYNC_GITHUB_OWNERS": " , ", "BACKLOG_SYNC_GITHUB_TOKEN": "d"}
    assert sync.main(["--dry-run", "--sources", "github"], env=env) == 2
    assert json.loads(capsys.readouterr().out)["error"] == "missing_config"


def test_a_group_that_fails_midway_contributes_no_items():
    def handler(request: httpx.Request) -> httpx.Response:
        if int(request.url.params["page"]) == 1:
            return httpx.Response(200, json={"items": [issue(n) for n in range(100)]})
        return httpx.Response(502)

    report = sync.Report()
    items = sync.collect(["github"], mock(handler), None, ["a"], "o", report)
    assert items == []  # page 1 was read, page 2 failed: the whole group is skipped
    assert report.counts["errors"] == 1


def test_code_search_is_paced_across_every_owner_client():
    now = [0.0]
    slept: list[float] = []

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    pace = sync.SearchPace(interval=6.0, clock=lambda: now[0], sleep=sleep)
    pace()  # the first search never waits
    now[0] += 1.0
    pace()  # 1 s later: waits the other 5 s
    now[0] += 10.0
    pace()  # past the interval: no wait
    assert slept == [5.0]

    searches = []

    def handler(request: httpx.Request) -> httpx.Response:
        searches.append(request.url.path)
        return httpx.Response(200, json={"items": []})

    calls = []
    sync.collect(
        ["files"],
        {"a": mock(handler), "b": mock(handler)},
        None,
        ["a", "b"],
        "o",
        sync.Report(),
        pace=lambda: calls.append(1),
    )
    # one shared pace for both owners' tokens: the quota is per GitHub account
    assert len(calls) == len(searches) == 2 * len(sync.FILE_KINDS)


def test_one_owner_listed_twice_with_different_tokens_is_refused():
    message = r"^BACKLOG_SYNC_GITHUB_TOKENS entries 1 and 2 name one owner twice$"
    with pytest.raises(ValueError, match=message):
        sync.owner_tokens(["org"], default="", mapping="Org=sekrit-1,org=sekrit-2")
    # a token pasted on the owner side is never echoed back
    with pytest.raises(ValueError, match=message) as pasted:
        sync.owner_tokens(["org"], default="d", mapping="sekrit=x,SEKRIT=y")
    assert "sekrit" not in str(pasted.value).lower()
    # the same token twice is harmless
    assert sync.owner_tokens(["org"], default="", mapping="Org=t,org=t") == {"org": "t"}


def test_issue_search_is_paced_across_every_owner_client():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"items": []})

    calls = []
    sync.collect(
        ["github"],
        {"a": mock(handler), "b": mock(handler)},
        None,
        ["a", "b"],
        "o",
        sync.Report(),
        issue_pace=lambda: calls.append(1),
    )
    assert len(calls) == 4  # open + closed for each of the two owner groups


def test_a_file_download_that_times_out_skips_only_that_file():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/search/code":
            hits = [
                {
                    "repository": {"full_name": "a/r"},
                    "path": f"docs/{name}.md",
                    "html_url": f"https://github.com/a/r/{name}",
                }
                for name in ("slow", "ok")
            ]
            return httpx.Response(200, json={"items": hits})
        if "slow" in request.url.path:
            raise httpx.ReadTimeout("slow", request=request)
        return httpx.Response(200, text=INCIDENT)

    report = sync.Report()
    items = sync.collect(
        ["files"], mock(handler), None, ["a"], "o", report, pace=lambda: None
    )
    assert items  # the file that downloaded still syncs
    assert report.counts["errors"] == len(sync.FILE_KINDS)  # one per search's slow hit


def test_file_downloads_stop_after_repeated_failures_and_decode_errors_skip_one(
    monkeypatch,
):
    captured = []
    monkeypatch.setattr(sync, "capture", captured.append)
    downloads = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/search/code":
            hits = [
                {
                    "repository": {"full_name": "a/r"},
                    "path": f"docs/{name}.md",
                    "html_url": f"https://github.com/a/r/{name}",
                }
                for name in (
                    ("ok", "s1", "s2", "s3", "s4")
                    if "Incident" in request.url.params["q"]
                    else ("bad",)
                )
            ]
            return httpx.Response(200, json={"items": hits})
        downloads.append(request.url.path)
        if "bad" in request.url.path:  # a corrupt gzip body: DecodingError
            return httpx.Response(
                200, content=b"not gzip", headers={"Content-Encoding": "gzip"}
            )
        if "/s" in request.url.path:
            raise httpx.ReadTimeout("slow", request=request)
        return httpx.Response(200, text=INCIDENT)

    report = sync.Report()
    items = sync.collect(
        ["files"], mock(handler), None, ["a"], "o", report, pace=lambda: None
    )
    assert items  # "ok" still syncs after the decode error
    # outcome reviews: bad (1 failure); incidents: ok + 3 timeouts, then that kind stops
    assert len(downloads) == 2 + sync.FILE_DOWNLOAD_FAILURES
    assert report.counts["errors"] == 1 + sync.FILE_DOWNLOAD_FAILURES
    assert captured  # failures still reach Sentry


def test_a_group_out_of_download_budget_never_stops_the_next_group():
    downloads = []

    def handler(name: str):
        def handle(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/search/code":
                hits = [
                    {
                        "repository": {"full_name": f"{name}/r"},
                        "path": f"docs/f{n}.md",
                        "html_url": f"https://github.com/{name}/r/f{n}",
                    }
                    for n in range(4)
                ]
                return httpx.Response(200, json={"items": hits})
            downloads.append(name)
            if name == "a":
                raise httpx.ReadError("reset", request=request)
            return httpx.Response(200, text=INCIDENT)

        return handle

    report = sync.Report()
    items = sync.collect(
        ["files"],
        {"a": mock(handler("a")), "b": mock(handler("b"))},
        None,
        ["a", "b"],
        "o",
        report,
        pace=lambda: None,
    )
    # every file kind of group a spends its own budget, then stops
    assert downloads.count("a") == sync.FILE_DOWNLOAD_FAILURES * len(sync.FILE_KINDS)
    assert "b" in downloads
    assert items


def test_search_pace_never_waits_past_the_read_deadline():
    now = [0.0]
    pace = sync.SearchPace(
        interval=10.0, clock=lambda: now[0], sleep=lambda s: None, deadline=5.0
    )
    pace()
    with pytest.raises(sync.RunDeadline):
        pace()  # the wait would end at 10 s, past the 5 s read deadline


def test_sources_read_past_the_read_deadline_are_skipped(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"items": []})

    monkeypatch.setattr(sync.time, "monotonic", lambda: 100.0)
    report = sync.Report()
    sync.collect(
        ["github"], mock(handler), None, ["a"], "o", report, read_deadline=50.0
    )
    assert report.counts["errors"] == 1


def test_every_read_request_checks_the_read_deadline_and_caps_its_timeout():
    now = [0.0]
    timeouts = []

    def handler(request: httpx.Request) -> httpx.Response:
        timeouts.append(request.extensions["timeout"]["read"])
        return httpx.Response(200, json={"items": []})

    client = httpx.Client(
        base_url="https://api.test",
        transport=httpx.MockTransport(handler),
        timeout=30,
        event_hooks={"request": [sync.read_deadline_hook(100.0, lambda: now[0])]},
    )
    now[0] = 90.0
    client.get("/search/code")
    assert timeouts == [10.0]  # never past the deadline
    now[0] = 101.0
    with pytest.raises(sync.RunDeadline):
        client.get("/search/code")
    assert len(timeouts) == 1  # the late request was never sent


def test_a_file_download_past_the_read_deadline_stops_the_group(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/search/code":
            hit = {
                "repository": {"full_name": "a/r"},
                "path": "docs/f.md",
                "html_url": "https://github.com/a/r/f",
            }
            return httpx.Response(200, json={"items": [hit]})
        raise sync.RunDeadline("late", request=request)

    report = sync.Report()
    sync.collect(["files"], mock(handler), None, ["a"], "o", report, pace=lambda: None)
    assert report.counts["errors"] == 1  # the group, not one error per file


def test_file_download_5xx_counts_toward_the_group_failure_budget():
    downloads = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/search/code":
            hits = [
                {
                    "repository": {"full_name": "a/r"},
                    "path": f"docs/f{n}.md",
                    "html_url": f"https://github.com/a/r/f{n}",
                }
                for n in range(6)
            ]
            return httpx.Response(200, json={"items": hits})
        downloads.append(request.url.path)
        return httpx.Response(503 if "f0" not in request.url.path else 404)

    report = sync.Report()
    sync.collect(["files"], mock(handler), None, ["a"], "o", report, pace=lambda: None)
    # f0 is a 404 (skipped, not counted); f1-f3 are 503s and exhaust the budget
    assert len(downloads) == (1 + sync.FILE_DOWNLOAD_FAILURES) * len(sync.FILE_KINDS)


def test_groups_skipped_by_the_read_deadline_never_reach_sentry(monkeypatch):
    captured = []
    monkeypatch.setattr(sync, "capture", captured.append)
    monkeypatch.setattr(sync.time, "monotonic", lambda: 100.0)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"items": []})

    report = sync.Report()
    sync.collect(
        ["github", "files"],
        {"a": mock(handler), "b": mock(handler)},
        None,
        ["a", "b"],
        "o",
        report,
        read_deadline=50.0,
    )
    assert report.counts["errors"] == 4  # every group is still reported in the log
    assert captured == []  # nothing was sent, so nothing to report or flush


def test_owner_groups_start_from_a_different_group_every_hour(monkeypatch):
    order = []

    def handler(name: str):
        def handle(request: httpx.Request) -> httpx.Response:
            order.append(name)
            return httpx.Response(200, json={"items": []})

        return handle

    clients = {o: mock(handler(o)) for o in ("a", "b", "c")}
    for hour, first in ((0, "a"), (1, "b"), (5, "c")):
        order.clear()
        monkeypatch.setattr(sync.time, "time", lambda h=hour: h * 3600.0 + 60)
        sync.collect(
            ["github"],
            clients,
            None,
            ["a", "b", "c"],
            "o",
            sync.Report(),
            issue_pace=lambda: None,
        )
        assert order[0] == first


def test_file_download_failures_reach_sentry_once_per_run(monkeypatch):
    captured = []
    monkeypatch.setattr(sync, "capture", captured.append)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/search/code":
            hits = [
                {
                    "repository": {"full_name": "x/r"},
                    "path": f"docs/f{n}.md",
                    "html_url": f"https://github.com/x/r/f{n}",
                }
                for n in range(4)
            ]
            return httpx.Response(200, json={"items": hits})
        raise httpx.ReadError("reset", request=request)

    report = sync.Report()
    sync.collect(
        ["files"],
        {"a": mock(handler), "b": mock(handler)},
        None,
        ["a", "b"],
        "o",
        report,
        pace=lambda: None,
    )
    assert report.counts["errors"] == (
        2 * sync.FILE_DOWNLOAD_FAILURES * len(sync.FILE_KINDS)
    )
    assert len(captured) == 1  # one blocking Sentry flush per run, not per file


def test_rotation_never_flips_which_item_wins_a_shared_key(monkeypatch):
    def handler(owner: str):
        def handle(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/search/code":
                hit = {
                    "repository": {"full_name": f"{owner}/r"},
                    "path": "docs/incident.md",
                    "html_url": f"https://github.com/{owner}/r/incident",
                }
                return httpx.Response(200, json={"items": [hit]})
            return httpx.Response(200, text=INCIDENT)

        return handle

    clients = {"a": mock(handler("a")), "b": mock(handler("b"))}
    winners = set()
    for hour in (0, 1):
        monkeypatch.setattr(sync.time, "time", lambda h=hour: h * 3600.0 + 60)
        items = sync.collect(
            ["files"], clients, None, ["a", "b"], "o", sync.Report(), pace=lambda: None
        )
        first = {}
        for item in items:
            first.setdefault(item.key, json.dumps(item.body, sort_keys=True))
        winners.add(tuple(sorted(first.items())))
    assert len(winners) == 1


def test_a_shared_key_is_won_by_the_same_file_after_its_content_changes():
    a = sync.Item("incident", "INC-1#1", {"external_url": "https://x/a", "title": "z"})
    b = sync.Item(
        "incident", "INC-1#1", {"external_url": "https://x/b", "due_date": "1"}
    )
    assert min([a, b], key=sync.stable_order) is a
    assert min([b, a], key=sync.stable_order) is a


def test_resolving_shared_keys_keeps_the_rotated_read_order():
    b = sync.Item("github", "b/r#1", {"external_url": "https://x/b1"})
    a = sync.Item("github", "a/r#1", {"external_url": "https://x/a1"})
    late = sync.Item("incident", "INC-1#1", {"external_url": "https://x/z"})
    early = sync.Item("incident", "INC-1#1", {"external_url": "https://x/a"})
    # b's group was read first this hour: it stays first; the shared key keeps its
    # first position but is won by the stable file
    assert sync.resolve_shared_keys([b, late, a, early]) == [b, early, a]


def test_an_owner_that_is_not_a_github_login_is_refused_without_echo(capsys):
    with pytest.raises(
        ValueError, match=r"^BACKLOG_SYNC_GITHUB_OWNERS entry 2 is not a GitHub owner$"
    ):
        sync.owner_tokens(["ok-org", "org=sekrit"], default="", mapping="")
    env = {
        "BACKLOG_SYNC_GITHUB_OWNERS": "a,b=sekrit_value",
        "BACKLOG_SYNC_GITHUB_TOKEN": "default-token",
    }
    assert sync.main(["--dry-run", "--sources", "github"], env=env) == 2
    out = json.loads(capsys.readouterr().out)
    assert out["detail"] == "BACKLOG_SYNC_GITHUB_OWNERS entry 2 is not a GitHub owner"
    assert "sekrit" not in json.dumps(out)


def test_broken_outcome_reviews_never_stop_the_incident_search():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/search/code":
            incident = "Incident" in request.url.params["q"]
            names = ("inc",) if incident else ("r1", "r2", "r3", "r4")
            hits = [
                {
                    "repository": {"full_name": "a/r"},
                    "path": f"docs/{n}.md",
                    "html_url": f"https://github.com/a/r/{n}",
                }
                for n in names
            ]
            return httpx.Response(200, json={"items": hits})
        if "/docs/r" in request.url.path:
            return httpx.Response(503)
        return httpx.Response(200, text=INCIDENT)

    report = sync.Report()
    items = sync.collect(
        ["files"], mock(handler), None, ["a"], "o", report, pace=lambda: None
    )
    assert items  # the incident file still syncs: the budget is per file kind
    assert report.counts["errors"] == sync.FILE_DOWNLOAD_FAILURES


# --- GitHub search rate limit ----------------------------------------------------------

SECONDARY = {
    "message": "You have exceeded a secondary rate limit. Please wait a few minutes"
}


def test_a_search_rate_limit_is_waited_out_once_and_retried(monkeypatch):
    slept: list[float] = []
    monkeypatch.setattr(sync.time, "sleep", slept.append)
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.params["q"])
        if len(calls) == 1:
            return httpx.Response(403, json=SECONDARY, headers={"Retry-After": "7"})
        return httpx.Response(200, json={"items": [issue(1)]})

    report = sync.Report()
    items = sync.collect(
        ["github"], mock(handler), None, ["a"], "o", report, [OWNER_REPO]
    )
    assert slept == [7.0]
    assert calls[0] == calls[1]  # the same search, sent again
    assert len(items) == 1
    assert report.counts["errors"] == report.counts["rate_limited"] == 0


@pytest.mark.parametrize(
    ("status", "headers", "body", "wait"),
    [
        (403, {}, SECONDARY, sync.SEARCH_RATE_LIMIT_WAIT_SECONDS),
        (429, {"Retry-After": "30"}, {}, 30.0),
        (403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1045"}, {}, 45.0),
        (403, {}, {"message": "Resource not accessible by integration"}, None),
        (404, {"Retry-After": "5"}, {}, None),
        (502, {}, SECONDARY, None),
    ],
)
def test_only_rate_limit_answers_are_waited_out(status, headers, body, wait):
    response = httpx.Response(status, json=body, headers=headers)
    assert sync.rate_limit_wait(response, now=1000.0) == wait


def test_a_group_throttled_twice_is_skipped_as_rate_limited_not_as_an_error(
    monkeypatch, capsys
):
    monkeypatch.setattr(sync.time, "sleep", lambda _: None)
    captured = []
    monkeypatch.setattr(sync, "capture", captured.append)

    def limited(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json=SECONDARY)

    def fine(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"items": [issue(2)]})

    report = sync.Report()
    items = sync.collect(
        ["github"],
        {"a": mock(fine), "web": mock(limited)},
        None,
        ["a", "web"],
        "o",
        report,
        [OWNER_REPO],
    )
    assert len(items) == 1  # the other owner still syncs
    assert report.counts["errors"] == 0
    assert report.counts["rate_limited"] == 1
    assert captured == []  # a throttle is not a Sentry event
    out = capsys.readouterr().out
    assert '"event": "backlog.rate_limited"' in out
    assert '"owners": "web"' in out


def test_a_wait_longer_than_the_cap_is_not_taken(monkeypatch):
    slept: list[float] = []
    monkeypatch.setattr(sync.time, "sleep", slept.append)
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(403, json=SECONDARY, headers={"Retry-After": "900"})

    report = sync.Report()
    assert sync.collect(["github"], mock(handler), None, ["a"], "o", report) == []
    assert slept == []
    assert len(calls) == 1
    assert report.counts["rate_limited"] == 1


def test_code_search_waits_out_a_rate_limit_too(monkeypatch):
    slept: list[float] = []
    monkeypatch.setattr(sync.time, "sleep", slept.append)
    searches = []

    def handler(request: httpx.Request) -> httpx.Response:
        searches.append(1)
        if len(searches) == 1:
            return httpx.Response(429, headers={"Retry-After": "3"})
        return httpx.Response(200, json={"items": []})

    report = sync.Report()
    sync.collect(["files"], mock(handler), None, ["a"], "o", report, pace=lambda: None)
    assert slept == [3.0]
    assert len(searches) == len(sync.FILE_KINDS) + 1
    assert report.counts["errors"] == report.counts["rate_limited"] == 0


# --- new Sentry issues reach the owner -----------------------------------------------

TODAY = sync.date(2026, 12, 17)


def recent(**extra):
    return sync.sentry_item({**SENTRY, "firstSeen": "2026-12-16T03:00:00Z", **extra})


def test_sentry_alerts_one_per_recent_issue_and_never_the_message():
    old = sync.sentry_item({**SENTRY, "id": "1", "firstSeen": "2026-11-01T00:00:00Z"})
    items = [recent(), recent(), old, sync.github_item(issue(7))]
    bodies = sync.sentry_alerts(items, TODAY)
    assert len(bodies) == 1
    body = bodies[0]
    assert body["dedupe_key"] == "sentry-issue:" + recent().key
    assert body["severity"] == "warning"
    assert SENTRY["permalink"] in body["message"]
    assert "someone@example.com" not in json.dumps(body)
    assert "_capture" not in json.dumps(body)  # no culprit location
    assert body["title"] == "Sentry: devtools-awesome-atlas: ValueError"
    assert (
        sync.sentry_alerts([recent(level="fatal")], TODAY)[0]["severity"] == "critical"
    )


def test_notify_sentry_is_off_without_https_config():
    assert sync.notify_sentry({}, [recent()], TODAY) is None
    env = {"EMPIRE_NOTIFICATIONS_API": "http://x", "BACKLOG_SYNC_TOKEN": "t"}
    assert sync.notify_sentry(env, [recent()], TODAY) is None


def test_notify_sentry_caps_new_alerts_and_stops_on_missing_scope(monkeypatch):
    sent = []
    stored = set()

    def post(url, **kwargs):
        key = kwargs["json"]["dedupe_key"]
        sent.append(key)
        request = httpx.Request("POST", url)
        if "denied" in url:
            raise httpx.HTTPStatusError(
                "403", request=request, response=httpx.Response(403, request=request)
            )
        outcome = "existing" if key in stored else "created"
        stored.add(key)
        return httpx.Response(201, json={"outcome": outcome}, request=request)

    monkeypatch.setattr(sync.httpx, "post", post)
    items = [recent(id=str(n)) for n in range(sync.NOTIFY_LIMIT + 2)]
    env = {
        "EMPIRE_NOTIFICATIONS_API": "https://notify.example/",
        "BACKLOG_SYNC_TOKEN": "t",
    }
    limit = sync.NOTIFY_LIMIT
    counts = sync.notify_sentry(env, items, TODAY)
    assert counts == {
        "queued": limit,
        "existing": 0,
        "failed": 0,
        "refused": 0,
        "deferred": 2,
    }
    # the next run walks past the stored ones and queues the last two
    counts = sync.notify_sentry(env, items, TODAY)
    assert counts == {
        "queued": 2,
        "existing": limit,
        "failed": 0,
        "refused": 0,
        "deferred": 0,
    }
    sent.clear()
    env["EMPIRE_NOTIFICATIONS_API"] = "https://denied.example"
    counts = sync.notify_sentry(env, items, TODAY)
    assert counts == {
        "queued": 0,
        "existing": 0,
        "failed": 1,
        "refused": 1,
        "deferred": 0,
    }
    assert len(sent) == 1


def test_notify_sentry_stops_at_the_first_outage_error(monkeypatch):
    calls = []

    def post(url, **kwargs):
        calls.append(url)
        raise httpx.ReadTimeout("slow", request=httpx.Request("POST", url))

    monkeypatch.setattr(sync.httpx, "post", post)
    items = [recent(id=str(n)) for n in range(5)]
    env = {"EMPIRE_NOTIFICATIONS_API": "https://n.example", "BACKLOG_SYNC_TOKEN": "t"}
    counts = sync.notify_sentry(env, items, TODAY)
    assert counts["failed"] == 1
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("status", "code"),
    [(401, 1), (403, 1), (404, 1), (422, 1), (429, 0), (503, 0), (201, 0)],
)
def test_a_refused_alert_fails_the_run_and_an_outage_does_not(
    monkeypatch, status, code
):
    def post(url, **kwargs):
        request = httpx.Request("POST", url)
        return httpx.Response(status, json={"outcome": "created"}, request=request)

    beats = []
    monkeypatch.setattr(sync.httpx, "post", post)
    monkeypatch.setattr(sync, "collect", lambda *a, **k: [recent()])
    monkeypatch.setattr(sync, "sentry_alerts", lambda *a: [{"dedupe_key": "k"}])
    monkeypatch.setattr(sync, "apply", lambda *a, **k: None)
    monkeypatch.setattr(sync, "heartbeat", lambda _env, ok, detail: beats.append(ok))
    env = {
        "EMPIRE_NOTIFICATIONS_API": "https://n.example",
        "EMPIRE_TASKS_API_URL": "https://t.example",
        "BACKLOG_SYNC_TOKEN": "t",
        "SENTRY_AUTH_TOKEN": "s",
    }
    assert sync.main(["--sources", "sentry"], env=env) == code
    assert beats == [code == 0]


def test_an_alert_stored_earlier_neither_fails_nor_blocks_the_next(monkeypatch):
    """The token may write but not read: the cell answers 404 not_found for a known key."""
    replies = [(404, {"detail": {"error": "not_found"}}), (201, {"outcome": "created"})]

    def post(url, **kwargs):
        status, body = replies.pop(0)
        return httpx.Response(status, json=body, request=httpx.Request("POST", url))

    monkeypatch.setattr(sync.httpx, "post", post)
    monkeypatch.setattr(
        sync, "sentry_alerts", lambda *a: [{"dedupe_key": "a"}, {"dedupe_key": "b"}]
    )
    env = {
        "EMPIRE_NOTIFICATIONS_API": "https://n.example",
        "BACKLOG_SYNC_TOKEN": "t",
    }
    assert sync.notify_sentry(env, []) == {
        "queued": 1,
        "existing": 1,
        "failed": 0,
        "refused": 0,
        "deferred": 0,
    }


def test_a_run_without_alerts_configured_stays_green(monkeypatch):
    monkeypatch.setattr(sync, "collect", lambda *a, **k: [recent()])
    monkeypatch.setattr(sync, "apply", lambda *a, **k: None)
    monkeypatch.setattr(sync, "heartbeat", lambda *a: None)
    env = {
        "EMPIRE_TASKS_API_URL": "https://t.example",
        "BACKLOG_SYNC_TOKEN": "t",
        "SENTRY_AUTH_TOKEN": "s",
    }
    assert sync.main(["--sources", "sentry"], env=env) == 0
