"""Linear shows a copy of tasks; the Tasks API owns every task.

    empire-linear-mirror intake [--apply]
    empire-linear-mirror mirror [--apply] [--overwrite-drift]

Both are dry runs without ``--apply``: they read and print, and write nothing.

``intake`` moves open Linear issues that have no task yet into the Tasks API once, under the
external identity ``linear/<issue id>``. Projects on the deny list (client delivery) are only
counted. ``mirror`` creates or updates one Linear issue for each task tagged ``mirror:linear``.
Nothing read from Linear changes an existing task, and no issue is ever deleted.

A new copy's issue id is derived from the task id (``copy_id``), so a create whose answer was
lost is found by the next run instead of being sent twice. The last line of a copy's
description records what was written, so an edit made in Linear is reported as ``drift``.

Environment (nothing secret is printed):

    LINEAR_API_KEY                             Linear API key
    EMPIRE_TASKS_API_URL, BACKLOG_SYNC_TOKEN   Tasks API (the backlog-sync automation)
    LINEAR_DENY_PROJECTS    intake: required; comma list of project names or ids ("" = none)
    LINEAR_TEAM_KEY         mirror: team for new issues; needed when there is more than one
    LINEAR_ISSUE_CAP        mirror: create nothing that would reach this count (default 240)
    LINEAR_MIRROR_TASK_URL  mirror: link back, with {number}
                            (default: <EMPIRE_TASKS_API_URL>/v1/tasks/number/{number})
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import urllib.parse
import uuid
from collections.abc import Iterator, Mapping
from typing import Any

import httpx

from . import backlog_sync as sync

LINEAR_URL = "https://api.linear.app/graphql"
TAG = "mirror:linear"
DEFAULT_CAP = 240  # the free plan allows 250
# Task status -> the workflow state types that show it; a new state is taken from the first.
STATE_TYPES = {
    "todo": ("unstarted", "backlog", "triage"),
    "in_progress": ("started",),
    "blocked": ("started",),  # only when the team has no state named "Blocked"
    "done": ("completed",),
    "cancelled": ("canceled",),
}
# Intake: state type of an open issue -> task status. Closed types are never read.
INTAKE_STATUS = {
    "triage": "todo",
    "backlog": "todo",
    "unstarted": "todo",
    "started": "in_progress",
}
CLOSED_TYPES = ["completed", "canceled", "duplicate"]
# Linear: 0 none, 1 urgent, 2 high, 3 medium, 4 low. Tasks: 1 (highest) to 5.
TO_LINEAR = {1: 1, 2: 2, 3: 3, 4: 4, 5: 4}
FROM_LINEAR = {0: 3, 1: 1, 2: 2, 3: 3, 4: 4}
# The last line of a copy: what each field was when it was last written.
MARKER = re.compile(
    r"mirror-copy [0-9a-f-]{36}"
    r" title (?P<title>[0-9a-f]{12}) state (?P<state>[0-9a-f]{12})"
    r" priority (?P<priority>[0-4]) status (?P<status>[0-9a-f]{12})"
    r" link (?P<link>[0-9a-f]{12})"
)
# Linear's answer when the id of a new issue is taken (a deleted issue still holds its id).
DUPLICATE_ID = re.compile(r"already exist|duplicate|conflict", re.IGNORECASE)


def _header(number: int) -> re.Pattern[str]:
    """The one line of text we write above the marker; groups: status, link."""
    return re.compile(
        rf"Copy of task #{number} in the Tasks API \(status: ([^)]*)\)\."
        r" Change it there: (\S+)"
    )


ISSUE_FIELDS = (
    "id identifier title description priority url trashed"
    " project { id name } team { id } state { id name type }"
)
PAGE = "pageInfo { hasNextPage endCursor }"


class LinearError(Exception):
    """Carries a status or an error code only: Linear's messages can quote issue text."""


class RateLimited(LinearError):
    pass


class DuplicateId(LinearError):
    pass


class EntityNotFound(LinearError):
    pass


class Linear:
    """The few GraphQL calls used here. No call deletes or archives anything."""

    def __init__(self, client: httpx.Client) -> None:
        self.client = client

    def call(self, query: str, **variables: Any) -> dict[str, Any]:
        response = self.client.post(
            LINEAR_URL, json={"query": query, "variables": variables}
        )
        try:
            answer = response.json()
        except ValueError:
            answer = {}
        errors = answer.get("errors") or []
        codes = [str((e.get("extensions") or {}).get("code")) for e in errors]
        if response.status_code == 429 or "RATELIMITED" in codes:
            raise RateLimited("RATELIMITED")
        if errors or response.status_code != 200 or "data" not in answer:
            code = codes[0] if codes else ""
            safe = code if re.fullmatch(r"[A-Z_]{1,40}", code) else "unknown"
            # the message is only matched, never kept or printed
            said = " ".join(
                f"{e.get('message')}"
                f" {(e.get('extensions') or {}).get('userPresentableMessage')}"
                for e in errors
            )
            kind = DuplicateId if DUPLICATE_ID.search(said) else LinearError
            # the schema names no code for "no such record": only the message says it
            if errors and all(
                str(e.get("message")).startswith("Entity not found") for e in errors
            ):
                kind = EntityNotFound
            raise kind(f"{response.status_code} {safe}")
        return answer["data"]

    def pages(
        self, name: str, query: str, **variables: Any
    ) -> Iterator[dict[str, Any]]:
        after = None
        while True:
            page = self.call(query, after=after, **variables)[name]
            yield from page["nodes"]
            if not page["pageInfo"]["hasNextPage"]:
                return
            after = page["pageInfo"]["endCursor"]

    def open_issues(self) -> Iterator[dict[str, Any]]:
        return self.pages(
            "issues",
            "query OpenIssues($after: String, $filter: IssueFilter) {"
            " issues(first: 50, after: $after, filter: $filter)"
            f" {{ nodes {{ {ISSUE_FIELDS} }} {PAGE} }} }}",
            filter={"state": {"type": {"nin": CLOSED_TYPES}}},
        )

    def issues_by_id(self, ids: list[str]) -> dict[str, dict[str, Any]]:
        found: dict[str, dict[str, Any]] = {}
        for start in range(0, len(ids), 50):
            for issue in self.pages(
                "issues",
                "query IssuesById($after: String, $filter: IssueFilter) {"
                " issues(first: 50, after: $after, filter: $filter, includeArchived: true)"
                f" {{ nodes {{ {ISSUE_FIELDS} }} {PAGE} }} }}",
                filter={"id": {"in": ids[start : start + 50]}},
            ):
                found[issue["id"]] = issue
        return found

    def issue(self, issue_id: str) -> dict[str, Any] | None:
        """One issue by id, for those the lists leave out (deleted ones). None only when
        Linear says there is no such issue; any other failure is raised."""
        try:
            return self.call(
                "query IssueById($id: String!) {"
                f" issue(id: $id) {{ {ISSUE_FIELDS} }} }}",
                id=issue_id,
            )["issue"]
        except EntityNotFound:
            return None

    def issue_count(self) -> int:
        """Issues that count against the plan: archived ones are not listed."""
        query = (
            "query IssueCount($after: String) {"
            f" issues(first: 250, after: $after) {{ nodes {{ id }} {PAGE} }} }}"
        )
        return sum(1 for _ in self.pages("issues", query))

    def projects(self) -> Iterator[dict[str, Any]]:
        return self.pages(
            "projects",
            "query Projects($after: String) {"
            " projects(first: 100, after: $after, includeArchived: true)"
            f" {{ nodes {{ id name }} {PAGE} }} }}",
        )

    def teams(self) -> list[dict[str, Any]]:
        query = (
            "query Teams($after: String) { teams(first: 50, after: $after) {"
            " nodes { id key states(first: 100) { nodes { id name type position } } }"
            f" {PAGE} }} }}"
        )
        return list(self.pages("teams", query))

    def create(self, fields: Mapping[str, Any]) -> None:
        data = self.call(
            "mutation Create($input: IssueCreateInput!) {"
            " issueCreate(input: $input) { success } }",
            input=dict(fields),
        )
        if not data["issueCreate"]["success"]:
            raise LinearError("create refused")

    def update(self, issue_id: str, fields: Mapping[str, Any]) -> None:
        data = self.call(
            "mutation Update($id: String!, $input: IssueUpdateInput!) {"
            " issueUpdate(id: $id, input: $input) { success } }",
            id=issue_id,
            input=dict(fields),
        )
        if not data["issueUpdate"]["success"]:
            raise LinearError("update refused")


class Tasks(sync.TasksApi):
    def every_task(self) -> list[dict[str, Any]]:
        """Archived ones too: they still count as having a task."""
        out: list[dict[str, Any]] = []
        after: int | None = 0
        while after is not None:
            response = self._send(
                "GET",
                "/v1/tasks",
                params={"include_archived": "true", "limit": 200, "after": after},
            )
            response.raise_for_status()
            page = response.json()
            out += page["items"]
            after = page["next_cursor"]
        return out


class Report:
    def __init__(self, command: str) -> None:
        self.command = command
        self.counts: dict[str, int] = {}

    def add(self, event: str, **fields: Any) -> None:
        """Count and print one item. Without fields it is counted only (no text)."""
        self.counts[event] = self.counts.get(event, 0) + 1
        if fields:
            line = {"event": f"linear.{event}", **fields}
            print(json.dumps(line, ensure_ascii=False))

    def finish(self, *, apply: bool) -> int:
        failed = ("error", "rate_limited", "unknown_status", "capped")
        ok = not any(self.counts.get(name) for name in failed)
        line = {"event": "linear.run", "command": self.command, "apply": apply}
        print(json.dumps({**line, "ok": ok, **self.counts}))
        return 0 if ok else 1


def copy_id(task_id: str) -> str:
    """The issue id of a task's copy: always the same, shaped as the UUID v4 Linear wants."""
    digest = hashlib.sha256(f"empire:linear-mirror:{task_id}".encode()).digest()
    return str(uuid.UUID(bytes=digest[:16], version=4))


def _hash(*values: Any) -> str:
    return hashlib.sha256(json.dumps(values).encode()).hexdigest()[:12]


def _failed(report: Report, key: str, exc: Exception) -> None:
    """Type, status and Linear's code only: never a message or a header."""
    status = (
        exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
    )
    detail = str(exc) if isinstance(exc, LinearError) else None
    report.add("error", key=key, kind=type(exc).__name__, status=status, detail=detail)


# --- intake ----------------------------------------------------------------------------


def intake(
    linear: Linear, tasks: Tasks, report: Report, deny: list[str], *, apply: bool
) -> None:
    denied = {name.casefold() for name in deny}
    if denied:
        known = {p[k].casefold() for p in linear.projects() for k in ("id", "name")}
        # A mistyped entry would let that client's issues through. Numbers, never names.
        if bad := [str(n) for n, d in enumerate(deny, 1) if d.casefold() not in known]:
            raise ValueError(
                f"LINEAR_DENY_PROJECTS entry {', '.join(bad)} matches no project"
            )
    have: set[str] = set()
    for task in tasks.every_task():
        have |= {copy_id(task["id"]), task.get("external_url") or ""}
        if task.get("external_source") == "linear":
            have.add(task["external_id"])
    for issue in linear.open_issues():
        project = issue.get("project") or {}
        names = {str(project.get(k, "")).casefold() for k in ("id", "name")}
        key = f"linear/{issue['id']}"
        if issue["id"] in have or issue["url"] in have:
            report.add("has_task")
        elif names & denied:
            report.add("denied")
        elif MARKER.search(issue.get("description") or ""):
            # our marker on an issue no task points to, e.g. Linear's "make a copy"
            report.add("copied_mirror", key=key)
        elif (status := INTAKE_STATUS.get(issue["state"]["type"])) is None:
            report.add("unknown_status", key=key)
        elif not apply:
            report.add("would_create", key=key, title=issue["title"])
        else:
            if issue["state"]["name"].casefold() == "blocked":  # as state_for reads it
                status = "blocked"
            body = {
                "title": sync._title(issue["title"]),
                "description": issue.get("description"),
                "status": status,
                "priority": FROM_LINEAR.get(issue.get("priority") or 0, 3),
                "project": project.get("name"),
                "external_url": issue["url"],
                "tags": ["source:linear"],
            }
            item = sync.Item("linear", issue["id"], body)
            try:
                # the API has no create-only write: look again, another run may be quicker
                if tasks.get(item) is not None:
                    report.add("has_task")
                    continue
                result = tasks.put(item, body)
            except httpx.HTTPError as exc:
                _failed(report, key, exc)
            else:
                # not "created": the other run got in between the look and the write
                event = "created" if result["outcome"] == "created" else "raced"
                report.add(event, key=key, task=result["task"].get("number"))


# --- mirror ----------------------------------------------------------------------------


def state_for(
    team: Mapping[str, Any], status: str
) -> tuple[dict[str, Any], set[str]] | None:
    """The state to set for a task status, and every state id that already shows it.
    None for a status this command does not know or the team cannot show."""
    states = sorted(team["states"]["nodes"], key=lambda s: s["position"])
    blocked = [s for s in states if s["name"].casefold() == "blocked"]
    if status == "blocked" and blocked:
        fits = blocked
    else:
        types = STATE_TYPES.get(status, ())
        fits = [s for t in types for s in states if s["type"] == t and s not in blocked]
    return (fits[0], {s["id"] for s in fits}) if fits else None


def _description(old: str, task: Mapping[str, Any], link: str, marker: str) -> str:
    """Text people added in Linear stays; only our two lines are replaced."""
    header = _header(task["number"])
    lines = [
        line
        for line in old.splitlines()
        if not (header.fullmatch(line.strip()) or MARKER.fullmatch(line.strip()))
    ]
    while lines and not lines[0].strip():  # blank lines only: indentation is theirs
        del lines[0]
    while lines and not lines[-1].strip():
        del lines[-1]
    kept = "\n".join(lines)
    ours = (
        f"Copy of task #{task['number']} in the Tasks API (status: {task['status']})."
        f" Change it there: {link}\n\n{marker}"
    )
    return f"{kept}\n\n{ours}" if kept else ours


def _our_lines(description: str, number: int) -> list[re.Match[str]]:
    header = _header(number)
    lines = (header.fullmatch(line.strip()) for line in description.splitlines())
    return [found for found in lines if found]


def _same_link(shown: str, written: str) -> bool:
    """``written`` is the hash of the link we sent. Linear may show it as <url> or
    [url](url): the whole text is compared first, so no character of the URL is special."""
    if _hash(shown) == written:
        return True
    if wrapped := re.fullmatch(r"<(.+)>", shown):
        return _hash(wrapped[1]) == written
    pair = re.fullmatch(r"\[<?(.+?)>?\]\(<?(.+?)>?\)", shown)
    return pair is not None and {_hash(pair[1]), _hash(pair[2])} == {written}


def _our_marker(description: str) -> re.Match[str] | None:
    """Our marker on a line of its own; a line with anything added to it is not ours."""
    lines = (MARKER.fullmatch(line.strip()) for line in description.splitlines())
    return next((found for found in lines if found), None)


def _team(teams: list[dict[str, Any]], key: str) -> dict[str, Any]:
    found = (
        [t for t in teams if t["key"].casefold() == key.casefold()] if key else teams
    )
    if len(found) != 1:
        raise ValueError("set LINEAR_TEAM_KEY to the key of one Linear team")
    return found[0]


def _copy_title(text: str) -> str:
    """A title as a copy shows it: normalised as intake does, and cut to Linear's length."""
    title = sync._title(text)
    return title if len(title) <= 255 else title[:254] + "\u2026"


def mirror(
    linear: Linear,
    tasks: Tasks,
    report: Report,
    *,
    apply: bool,
    team_key: str,
    cap: int,
    link_template: str,
    overwrite_drift: bool = False,
) -> None:
    targets: list[tuple[str, dict[str, Any]]] = []
    for task in tasks.every_task():
        if TAG not in task["tags"]:
            continue
        if task.get("external_source") != "linear":
            targets.append((copy_id(task["id"]), task))
            continue
        try:  # the task came from an issue: that issue is its copy
            targets.append((str(uuid.UUID(task["external_id"])), task))
        except ValueError:
            report.add("error", task=task["number"], kind="bad_linear_id")
    if not targets:
        return
    found = linear.issues_by_id([issue_id for issue_id, _ in targets])
    unread: set[str] = set()
    for issue_id, task in targets:  # lists leave deleted issues out
        if issue_id in found:
            continue
        try:
            if unlisted := linear.issue(issue_id):
                found[issue_id] = unlisted
        except RateLimited:
            raise
        except (httpx.HTTPError, LinearError) as exc:  # unknown: neither gone nor new
            _failed(report, f"task/{task['number']}", exc)
            unread.add(issue_id)
    targets = [(issue_id, task) for issue_id, task in targets if issue_id not in unread]
    teams = linear.teams()
    by_id = {t["id"]: t for t in teams}
    count: int | None = None  # read only when something is to be created
    for issue_id, task in targets:
        number = task["number"]
        issue = found.get(issue_id)
        if issue is None and task.get("external_source") == "linear":
            report.add("drift", task=number, what="issue_missing")
            continue
        if issue is None and task.get("archived_at"):
            report.add("skipped_archived")
            continue
        if issue is not None and issue.get("trashed"):
            report.add("drift", task=number, what="issue_deleted")
            continue
        team = (
            _team(teams, team_key)
            if issue is None
            else by_id.get(issue["team"]["id"], {"states": {"nodes": []}})
        )
        shown = state_for(team, task["status"])
        if shown is None:
            report.add("unknown_status", task=number, status=task["status"])
            continue
        state, fits = shown
        title = _copy_title(task["title"])
        priority = TO_LINEAR.get(task["priority"], 0)
        link = link_template.replace("{number}", str(number))
        old = (issue or {}).get("description") or ""
        write: dict[str, Any] = {"title": title, "priority": priority}
        if issue is None:
            count = linear.issue_count() if count is None else count
            if count + 1 >= cap:
                report.add("capped", task=number)
                continue
            count += 1  # also when the answer is lost: the issue may exist
            write["stateId"] = state["id"]
        else:
            marker = _our_marker(old)
            fitting = issue["state"]["id"] in fits
            shown_title = _copy_title(issue["title"])
            agrees = (
                issue["priority"] == priority
                or FROM_LINEAR.get(issue["priority"]) == task["priority"]
            )
            changed = False  # the task or the link differs from what was written
            if marker is None:
                # an issue that came in through intake and still matches: only mark it
                adopt = (
                    task.get("external_source") == "linear"
                    and not MARKER.search(old)  # an edited marker line is an edit
                    and shown_title == title
                    and fitting
                    and agrees
                )
                unsettled = set() if adopt else {"marker"}
                if adopt:
                    write = {"title": issue["title"], "priority": issue["priority"]}
            else:
                ours = _our_lines(old, number)
                said = ours[0][1] if ours else None  # the status our line says
                current = {
                    "title": _hash(shown_title),
                    "state": _hash(issue["state"]["id"]),
                    "priority": str(issue["priority"]),
                    "status": _hash(said),
                }
                edited = {name for name, now in current.items() if now != marker[name]}
                if not (ours and _same_link(ours[0][2], marker["link"])):
                    edited.add("link")
                new_title = _hash(title) != marker["title"]
                new_priority = (
                    priority != TO_LINEAR[FROM_LINEAR[int(marker["priority"])]]
                )
                new_status = _hash(task["status"]) != marker["status"]
                changed = new_title or new_priority or new_status
                changed = changed or _hash(link) != marker["link"]
                # an edit is settled once the same thing was changed on the task too
                settled = {
                    "title": new_title and shown_title == title,
                    "priority": new_priority and agrees,
                    "state": new_status and fitting,
                    "status": new_status and said == task["status"],
                }
                unsettled = {name for name in edited if not settled.get(name)}
            if unsettled and not overwrite_drift:
                report.add("drift", task=number, issue=issue["identifier"])
                continue
            if marker and fitting and not (edited or changed):
                report.add("unchanged")
                continue
            keep = fitting and "state" not in unsettled
            write["stateId"] = issue["state"]["id"] if keep else state["id"]
        line = (
            f"mirror-copy {task['id']} title {_hash(_copy_title(write['title']))}"
            f" state {_hash(write['stateId'])} priority {write['priority']}"
            f" status {_hash(task['status'])} link {_hash(link)}"
        )
        write["description"] = _description(old, task, link, line)
        event = "create" if issue is None else "update"
        if not apply:
            report.add(f"would_{event}", task=number)
            continue
        try:
            if issue is None:
                linear.create({"id": issue_id, "teamId": team["id"], **write})
            else:
                linear.update(issue_id, write)
        except RateLimited:
            raise
        except DuplicateId:  # the copy was deleted and no query shows it
            report.add("drift", task=number, what="issue_deleted")
        except (httpx.HTTPError, LinearError) as exc:  # the next run looks first
            _failed(report, f"task/{number}", exc)
        else:
            report.add(f"{event}d", task=number)


# --- run -------------------------------------------------------------------------------


def main(
    argv: list[str] | None = None,
    env: Mapping[str, str] | None = None,
    linear_transport: httpx.BaseTransport | None = None,
    tasks_transport: httpx.BaseTransport | None = None,
) -> int:
    parser = argparse.ArgumentParser(
        prog="empire-linear-mirror", description=(__doc__ or "").splitlines()[0]
    )
    parser.add_argument("command", choices=("intake", "mirror"))
    parser.add_argument("--apply", action="store_true", help="write (default: dry run)")
    parser.add_argument(
        "--overwrite-drift",
        action="store_true",
        help="mirror: put the task's values back over edits made in Linear",
    )
    args = parser.parse_args(argv)
    env = os.environ if env is None else env

    def stop(**fields: Any) -> int:
        print(json.dumps({"event": "linear.run", **fields}))
        return 2

    key = env.get("LINEAR_API_KEY", "").strip()
    url = env.get("EMPIRE_TASKS_API_URL", "").strip().rstrip("/")
    token = env.get("BACKLOG_SYNC_TOKEN", "").strip()
    need = {
        "LINEAR_API_KEY": key,
        "EMPIRE_TASKS_API_URL": url,
        "BACKLOG_SYNC_TOKEN": token,
    }
    missing = [name for name, value in need.items() if not value]
    if args.command == "intake" and "LINEAR_DENY_PROJECTS" not in env:
        missing.append("LINEAR_DENY_PROJECTS")
    if missing:
        return stop(error="missing_config", missing=missing)
    # a header error would quote the value, so refuse such a key without showing it
    if not (key.isascii() and key.isprintable()):
        return stop(error="LINEAR_API_KEY has characters a header cannot hold")
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" and parts.hostname not in ("127.0.0.1", "localhost"):
        return stop(error="EMPIRE_TASKS_API_URL must be https")
    if len(env.get("LINEAR_MIRROR_TASK_URL", "").split()) > 1:
        return stop(error="LINEAR_MIRROR_TASK_URL must not hold spaces")
    cap = env.get("LINEAR_ISSUE_CAP", "").strip() or str(DEFAULT_CAP)
    if not cap.isdecimal():
        return stop(error="LINEAR_ISSUE_CAP must be a number")

    report = Report(args.command)
    linear_client = httpx.Client(
        headers={"Authorization": key},  # a personal API key takes no "Bearer"
        timeout=sync.REQUEST_TIMEOUT_SECONDS,
        follow_redirects=False,  # never forward the key
        transport=linear_transport,
    )
    tasks_client = httpx.Client(
        base_url=url,
        headers={"Authorization": f"Bearer {token}", "X-Empire-Channel": "workflow"},
        timeout=sync.REQUEST_TIMEOUT_SECONDS,
        follow_redirects=False,
        transport=tasks_transport,
    )
    with linear_client, tasks_client:
        linear, tasks = Linear(linear_client), Tasks(tasks_client)
        try:
            if args.command == "intake":
                deny = env["LINEAR_DENY_PROJECTS"].split(",")
                deny = [d.strip() for d in deny if d.strip()]
                intake(linear, tasks, report, deny, apply=args.apply)
            else:
                mirror(
                    linear,
                    tasks,
                    report,
                    apply=args.apply,
                    team_key=env.get("LINEAR_TEAM_KEY", "").strip(),
                    cap=int(cap),
                    link_template=env.get("LINEAR_MIRROR_TASK_URL", "").strip()
                    or f"{url}/v1/tasks/number/{{number}}",
                    overwrite_drift=args.overwrite_drift,
                )
        except ValueError as exc:  # our own messages: names of variables, entry numbers
            if type(exc) is not ValueError:  # a decode error can quote the answer
                _failed(report, "run", exc)
            else:
                return stop(error=str(exc))
        except RateLimited:  # everything done so far stays; the next run continues
            report.add("rate_limited")
        except (httpx.HTTPError, LinearError, KeyError, TypeError) as exc:
            _failed(report, "run", exc)
    return report.finish(apply=args.apply)


if __name__ == "__main__":
    sys.exit(main())
