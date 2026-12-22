"""Feed the single backlog: GitHub issues, Sentry errors, outcome reviews and incidents -> tasks-api.

Owner decision D2 (2026-10-23) makes tasks-api the only backlog. This job turns every
signal that needs work into exactly one task, keyed by its external identity
(architecture-docs ``docs/lifecycle/OUTCOME-REVIEW-TO-BACKLOG.md``):

=================  =====================================  ==========================
Source             Key (``PUT /v1/tasks/external/...``)   What is read
=================  =====================================  ==========================
GitHub issue       ``github/<owner>/<repo>#<n>``          label ``autopilot`` or ``backlog``
Sentry issue       ``sentry/<project>/<issue id>``        unresolved, level error/fatal
Outcome review     ``outcome-review/<OR-id>#<row>``       ``decided`` reviews, action rows
Incident review    ``incident/<INC-id>#<row>``            corrective-action rows
=================  =====================================  ==========================

Field ownership follows TASK-SOURCE-OF-TRUTH: the source owns title, link, labels and
(for GitHub) state; tasks-api owns priority, due date and assignee, so those are sent
only when the task is created. Each item is read first and written only when a
sync-owned field differs, so a re-run writes nothing and emits no outbox events.

    empire-backlog-sync [--dry-run] [--sources github,sentry,files]

``--dry-run`` reads the sources (and tasks-api when a token is set) and prints what it
would create or update; it writes nothing. Without a tasks-api token, dry-run prints
every item as ``would_upsert``. One failing source or item is logged and skipped; the
exit code is 1 when anything failed, 2 when configuration is missing.

Environment (nothing secret is printed):
    BACKLOG_SYNC_GITHUB_TOKEN   read-only issues + contents + code search; the default
                                token for every owner without its own entry below
    BACKLOG_SYNC_GITHUB_TOKENS  comma list of owner=token (a fine-grained PAT covers one
                                owner, so each org gets its own read-only token)
    BACKLOG_SYNC_GITHUB_OWNERS  comma list (default: bookchaowalit)
    GITHUB_APP_ID, GITHUB_APP_PRIVATE_KEY
                                GitHub App (PEM, PKCS#1 or PKCS#8): when both are set they
                                replace both PAT variables; each owner gets an installation
                                token down-scoped to issues, contents and metadata read
    BACKLOG_SYNC_BOT_REPOS      repos whose github-actions[bot] issues count (autopilot repos)
    SENTRY_AUTH_TOKEN, SENTRY_ORG (default personal-yu0)
    EMPIRE_TASKS_API_URL, BACKLOG_SYNC_TOKEN   (writes; optional in --dry-run)
    MONITOR_URL, HEARTBEAT_TOKEN               optional heartbeat ``backlog-sync``
    EMPIRE_NOTIFICATIONS_API                   optional: Sentry issues first seen in the last
                                               3 days are queued for the owner in the
                                               notifications cell (Telegram), one per issue,
                                               idempotent, sent with BACKLOG_SYNC_TOKEN
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.parse
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import date
from typing import Any

import httpx

from ._sentry import capture
from .github_app import HEADERS as GITHUB_APP_HEADERS
from .github_app import GitHubApp, GitHubAppError, InstallationAuth, app_from_env

GITHUB_API = "https://api.github.com"
# What a GitHub App installation token is down-scoped to: issue search, code search and file
# downloads, nothing else (the App itself may hold more for other consumers).
GITHUB_APP_PERMISSIONS = {"issues": "read", "contents": "read", "metadata": "read"}
SENTRY_API = "https://us.sentry.io/api/0"  # the org's region; the global host proxies and timed out
SOURCES = ("github", "sentry", "files")
# Labels P0..P3 (runbook) -> tasks-api priority 1..4 (1 is the highest; 3 is the default).
PRIORITY = {"p0": 1, "p1": 2, "p2": 3, "p3": 4}
# Outcome-review action types (template "Decisions and actions") -> runbook type label.
REVIEW_TYPES = {
    "backlog item": "feature",
    "experiment": "experiment",
    "discovery question": "research",
    "kpi definition change": "chore",
    "retire feature": "chore",
    "change request": "chore",
    "roadmap change": "chore",
}
# Only people with write access can label, but anyone can open an issue and edit its
# title or close it. Issues by other authors are left out (owner moves them by hand).
TRUSTED_AUTHORS = {"OWNER", "MEMBER", "COLLABORATOR"}
# Autopilot proposals are opened by the repository's own workflow as this bot. Any workflow
# with issues:write can post as it, so it is trusted only in the repositories that run the
# autopilot (BACKLOG_SYNC_BOT_REPOS).
WORKFLOW_BOT = "github-actions[bot]"
AUTOPILOT_REPOS = "bookchaowalit-website/productivity-tracking-web"
SAFE_LOCATION = re.compile(r"[^\w.:/<>\- ]")
SYNC_FIELDS = ("title", "status", "external_url", "tags", "project", "description")
CREATE_ONLY = ("priority", "due_date")
MAX_TITLE = 500


@dataclass(frozen=True)
class Item:
    """One task the backlog should hold."""

    source: str
    external_id: str
    body: dict[str, Any]
    archive_reason: str | None = None  # archive the task after the upsert (not planned)
    first_seen: str | None = (
        None  # Sentry issues: first-seen date (YYYY-MM-DD), for alerts
    )
    described: bool = True  # False: only for a new task; one that has places keeps them

    @property
    def key(self) -> str:
        return f"{self.source}/{self.external_id}"


@dataclass
class Report:
    counts: dict[str, int] = field(
        default_factory=lambda: {
            "created": 0,
            "updated": 0,
            "unchanged": 0,
            "archived": 0,
            "would_create": 0,
            "would_update": 0,
            "would_upsert": 0,
            "errors": 0,
            "rate_limited": 0,
        }
    )

    def log(self, event: str, **fields: Any) -> None:
        counter = "errors" if event == "error" else event
        if counter in self.counts:
            self.counts[counter] += 1
        print(json.dumps({"event": f"backlog.{event}", **fields}, ensure_ascii=False))


def _title(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= MAX_TITLE else text[: MAX_TITLE - 1] + "…"


def _tags(*groups: Iterable[str]) -> list[str]:
    return sorted({t.strip().lower() for g in groups for t in g if t and t.strip()})


def _priority(labels: Iterable[str]) -> int | None:
    found = [PRIORITY[x.lower()] for x in labels if x.lower() in PRIORITY]
    return min(found) if found else None


# --- GitHub issues ---------------------------------------------------------------


def github_item(issue: Mapping[str, Any]) -> Item:
    repo = issue["repository_url"].split("/repos/", 1)[1]
    labels = [label["name"] for label in issue.get("labels", [])]
    lowered = {x.lower() for x in labels}
    archive = None
    if issue["state"] == "closed":
        not_planned = issue.get("state_reason") == "not_planned"
        status = "cancelled" if not_planned else "done"
        archive = "GitHub issue closed as not planned" if not_planned else None
    elif "autopilot:doing" in lowered:
        status = "in_progress"
    elif "autopilot:blocked" in lowered:
        status = "blocked"
    else:
        status = "todo"
    body: dict[str, Any] = {
        "title": _title(f"{repo.split('/')[1]}#{issue['number']}: {issue['title']}"),
        "status": status,
        "external_url": issue["html_url"],
        "project": repo.split("/")[1],
        "tags": _tags(["source:github"], labels),
    }
    if (priority := _priority(labels)) is not None:
        body["priority"] = priority
    return Item("github", f"{repo}#{issue['number']}", body, archive)


def trusted(issue: Mapping[str, Any], bot_repos: Iterable[str]) -> bool:
    if issue.get("author_association") in TRUSTED_AUTHORS:
        return True
    repo = issue["repository_url"].split("/repos/", 1)[1]
    return (issue.get("user") or {}).get("login") == WORKFLOW_BOT and repo in set(
        bot_repos
    )


def github_issues(
    gh: httpx.Client,
    owners: Iterable[str],
    bot_repos: Iterable[str] = (),
    pace: Callable[[], None] = lambda: None,
    sleep: Callable[[float], None] | None = None,
) -> Iterator[Mapping[str, Any]]:
    """Open issues, and issues closed in the last 30 days, labelled autopilot or backlog."""
    users = " ".join(f"user:{o}" for o in owners)
    since = date.fromordinal(date.today().toordinal() - 30).isoformat()
    for state in (
        "is:open",
        f"is:closed closed:>={since}",
    ):
        query = f"is:issue {state} label:autopilot,backlog {users}"
        for page in range(1, 11):  # the search API returns at most 1,000 results
            pace()
            response = search(
                gh,
                "/search/issues",
                {"q": query, "per_page": 100, "page": page},
                sleep,
            )
            items = response.json()["items"]
            yield from (
                i for i in items if "pull_request" not in i and trusted(i, bot_repos)
            )
            if len(items) < 100:
                break


# --- Sentry -------------------------------------------------------------------------


# A code place is copied whole or not at all: cleaning a name could leave part of an address in it.
# Paths inside the project or its container only: a URL (its host is a folder with a dot in its
# name; a route folder such as [...slug] is not one) or a home folder can name a person.
PLACE_FILE = re.compile(
    r"(?:/app/)?(?!/)(?!.*//)(?!.*\.\./)(?!(?:.*/)?(?!\[{1,2}\.\.\.)[^/]*\.[^/]*/)"
    r"(?!(?:.*/)?(?i:localhost|home|users?|u|profiles?)/)["
    r"\w./()\[\]-]{1,200}\.(?:py|[cm]?[jt]sx?|vue|svelte|go|rs|rb|php|java|kt|dart|cs)"
)
PLACE_FUNCTION = re.compile(r"[A-Za-z_$<][\w$<>]{0,99}")  # no dots: a host has them
# What a full path may start with: a bundler's own scheme without a host, or a drive letter.
PATH_START = re.compile(
    r"\A(?:app:///|webpack[\w-]*://(?:_N_E)?/|[a-z]:(?=[/\\]))", re.IGNORECASE
)
# A home folder, or a folder named like a host (cdn.example.com, 127.0.0.1; not python3.12, .venv).
PRIVATE_FOLDER = re.compile(
    r"localhost|home|users?|u|profiles?|[\w-][\w.-]*\.[a-z][a-z-]+|\d+(?:\.\d+){3}",
    re.IGNORECASE,
)
PLACE_FRAMES = 6
PLACES_HEAD = "Place in the code at the first event"
EVENT_FAILURES = 3  # after this many in a row no more events are read in this run
EVENT_SECONDS = (
    180  # nor after this long: the other sources read within the same deadline
)


def sentry_items(sentry: httpx.Client, org: str) -> Iterator[Item]:
    """One item per issue. Every issue is read before the first event, and events that fail or
    take long are given up for this run: the issues matter more than their places."""
    issues, failed = list(sentry_issues(sentry, org)), 0
    until = time.monotonic() + EVENT_SECONDS
    for issue in issues:
        event = None
        if failed < EVENT_FAILURES and time.monotonic() < until:
            event = sentry_event(sentry, org, issue)
            failed = failed + 1 if event is None else 0
        yield sentry_item(issue, event)


def page_address(url: str) -> str:
    """An address to compare: decoded, in lower case, without its query (never parsed: any text
    can stand here)."""
    return urllib.parse.unquote(re.split(r"[?#]", url)[0]).lower()


def names_someone(full: str) -> bool:
    """A frame's full path is an address or lies in a home folder: then its shorter file name can
    still hold a person's name. A colon or @ in a folder is a scheme, port, IPv6 host or login."""
    path = PATH_START.sub("", urllib.parse.unquote(full))
    if path.startswith(("//", "\\\\")) or "%" in path:  # (still encoded: encoded twice)
        return True
    return any(
        ":" in folder or "@" in folder or PRIVATE_FOLDER.fullmatch(folder.strip("[]"))
        for folder in re.split(r"[/\\]", path)[:-1]
    )


def sentry_places(event: Mapping[str, Any]) -> list[str]:
    """Where the code failed, as ``file:line in function``, nearest to the failure last. Calls
    that are left out can lie between or after them, also a whole exception raised from these.

    Only the project's own frames when Sentry marks some, else the last ones. Never the
    exception message, a local variable, a source line or a URL (runbook rule 5). An event of
    another shape has none: it must not stop the sync of the other issues."""
    try:
        return _places(event)
    except (AttributeError, TypeError, KeyError):
        return []


def _places(event: Mapping[str, Any]) -> list[str]:
    values = next(
        (
            (entry.get("data") or {}).get("values") or []
            for entry in event.get("entries") or []
            if entry.get("type") == "exception"
        ),
        [],
    )
    pages = {
        page_address(str((entry.get("data") or {}).get("url") or ""))
        for entry in event.get("entries") or []
        if entry.get("type") == "request"
    }
    for value in reversed(values):  # the exception that was raised last comes last
        frames = ((value or {}).get("stacktrace") or {}).get("frames") or []
        own = [f for f in frames if f.get("inApp")] or frames
        out = []
        for frame in own:
            file, line = str(frame.get("filename") or ""), frame.get("lineNo")
            if not PLACE_FILE.fullmatch(file) or type(line) is not int:
                continue
            if any(
                page.endswith(page_address("/" + file.lstrip("/"))) for page in pages
            ):
                continue  # the address of the page itself, also without a full path
            if names_someone(str(frame.get("absPath") or "").strip()):
                continue
            function = str(frame.get("function") or "")
            where = f" in {function}" if PLACE_FUNCTION.fullmatch(function) else ""
            out.append(f"{file}:{line}{where}")
        if out:
            return out[-PLACE_FRAMES:]
    return []


def sentry_event(
    sentry: httpx.Client, org: str, issue: Mapping[str, Any]
) -> Mapping[str, Any] | None:
    """The issue's first event ({} when Sentry holds none any more); None when it could not be read.

    The first one seldom changes from run to run (Sentry drops old events one by one)."""
    try:
        response = sentry.get(
            f"/organizations/{org}/issues/{issue['id']}/events/oldest/"
        )
        if response.status_code == 404:
            return {}
        response.raise_for_status()
        event = response.json()
    except (httpx.HTTPError, ValueError):
        return None
    if not isinstance(event, dict) or not isinstance(event.get("entries"), list):
        return None
    return event


def sentry_item(
    issue: Mapping[str, Any], event: Mapping[str, Any] | None = None
) -> Item:
    project = issue["project"]["slug"]
    kind = SAFE_LOCATION.sub("", (issue.get("metadata") or {}).get("type") or "")[:80]
    kind = kind or "error"  # never the title: it holds the message
    where = SAFE_LOCATION.sub("", (issue.get("culprit") or "").split("?")[0])[:120]
    # Type and location only: an exception message can carry personal data (runbook rule 5).
    body: dict[str, Any] = {
        "title": _title(
            f"[sentry] {project}: {kind}" + (f" at {where}" if where else "")
        ),
        "external_url": issue["permalink"],
        "project": project,
        "tags": _tags(["source:sentry", "type:fix", f"level:{issue['level']}"]),
        "description": (
            f"Sentry {issue['shortId']}, first seen {str(issue['firstSeen'])[:10]}."
            " Fix with a failing test first (ADR-0004), then resolve it in the release."
        ),
        "priority": 2 if issue["level"] == "fatal" else 3,
    }
    places = sentry_places(event or {})
    if places:  # PLACES_HEAD marks a task that has them: it keeps the first ones
        body["description"] += (
            f"\n{PLACES_HEAD}, nearest to the failure last (calls outside plain"
            " project code and the message are left out: they can hold personal data):\n"
        ) + "\n".join(f"- {p}" for p in places)
    if issue.get("substatus") == "regressed":
        body["status"] = "todo"  # a regression reopens a done task (runbook rule 2)
    return Item(
        "sentry",
        f"{project}/{issue['id']}",
        body,
        first_seen=str(issue["firstSeen"])[:10],
        described=bool(places),
    )


def sentry_issues(sentry: httpx.Client, org: str) -> Iterator[Mapping[str, Any]]:
    url: str | None = f"/organizations/{org}/issues/"
    params: dict[str, Any] | None = {
        "query": "is:unresolved level:[error,fatal]",
        "statsPeriod": "14d",
        "limit": 100,
    }
    for _ in range(20):
        if url is None:
            return
        try:
            response = sentry.get(url, params=params)
        except httpx.TimeoutException:  # one retry; a second timeout skips the source
            response = sentry.get(url, params=params)
        response.raise_for_status()
        yield from response.json()
        nxt = response.links.get("next", {})
        url = nxt.get("url") if nxt.get("results") == "true" else None
        params = None


# --- Outcome reviews and incident reviews (Markdown files in repos) ---------------


def _cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def tables(markdown: str) -> Iterator[tuple[str, list[str], list[list[str]]]]:
    """(nearest heading, header cells, data rows) for every pipe table."""
    heading, lines = "", markdown.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("#"):
            heading = line.lstrip("#").strip()
        if (
            line.lstrip().startswith("|")
            and i + 1 < len(lines)
            and re.match(r"^\s*\|[\s:|-]+\|\s*$", lines[i + 1])
        ):
            header, rows, i = _cells(line), [], i + 2
            while i < len(lines) and lines[i].lstrip().startswith("|"):
                rows.append(_cells(lines[i]))
                i += 1
            yield heading, header, rows
            continue
        i += 1


def _field(markdown: str, name: str) -> str:
    for _, header, rows in tables(markdown):
        for row in [header, *rows]:
            if len(row) >= 2 and row[0].lower() == name.lower():
                return row[1]
    return ""


def _placeholder(text: str) -> bool:
    return not text or text.startswith("[") or set(text) <= {"-", " "}


def _due(text: str) -> str | None:
    match = re.search(r"\d{4}-\d{2}-\d{2}", text)
    return match.group(0) if match else None


def outcome_review_items(markdown: str, url: str, repo: str) -> list[Item]:
    review = re.search(r"\bOR-\d+\b", _field(markdown, "Review ID"))
    status = _field(markdown, "Status").lower()
    if not review or not status.startswith("decided"):
        return []
    product = _field(markdown, "Project / product ID")
    items = []
    for heading, header, rows in tables(markdown):
        if heading.lower() != "decisions and actions" or header[:1] != ["#"]:
            continue
        for row in rows:
            row += [""] * (6 - len(row))
            number, decision, kind, _owner, due, _tracked = row[:6]
            kind_label = REVIEW_TYPES.get(kind.lower())
            if _placeholder(decision) or not kind_label or not number.isdigit():
                continue
            body: dict[str, Any] = {
                "title": _title(f"{review.group(0)}: {decision}"),
                "external_url": url,
                "project": repo.split("/")[1],
                "tags": _tags(["source:outcome-review", f"type:{kind_label}"]),
                "description": f"Outcome review {review.group(0)}"
                + (f" ({product})" if not _placeholder(product) else "")
                + f", decision {number}: {kind}.",
            }
            if (day := _due(due)) is not None:
                body["due_date"] = day
            items.append(Item("outcome-review", f"{review.group(0)}#{number}", body))
    return items


def incident_items(markdown: str, url: str, repo: str) -> list[Item]:
    incident = re.search(r"\bINC-\d+\b", _field(markdown, "Incident ID/severity"))
    if not incident:
        return []
    items = []
    for _, header, rows in tables(markdown):
        if header[:1] != ["Action"]:
            continue
        for number, row in enumerate(rows, start=1):
            row += [""] * (5 - len(row))
            action, kind, _owner, due, state = row[:5]
            if _placeholder(action):
                continue
            body: dict[str, Any] = {
                "title": _title(f"{incident.group(0)}: {action}"),
                "status": "done" if state.lower().startswith("done") else "todo",
                "external_url": url,
                "project": repo.split("/")[1],
                "tags": _tags(
                    [
                        "source:incident",
                        "type:chore"
                        if "prevent" in kind.lower() or "detect" in kind.lower()
                        else "type:fix",
                    ]
                ),
            }
            if (day := _due(due)) is not None:
                body["due_date"] = day
            items.append(Item("incident", f"{incident.group(0)}#{number}", body))
    return items


FILE_KINDS: dict[str, tuple[str, Callable[[str, str, str], list[Item]]]] = {
    "outcome-review": ('"Review ID" "Decisions and actions"', outcome_review_items),
    "incident": ('"Incident ID/severity"', incident_items),
}


def _is_template(path: str, markdown: str) -> bool:
    head = markdown[:600]
    return "templates/" in path or bool(
        re.search(r"^status:\s*template\s*$", head, re.MULTILINE)
    )


# GitHub code search allows 10 requests a minute per account, shared by every PAT of that
# account (with the GitHub App the quota is per installation; the shared pace is kept, so it
# stays within either). With one token per org the files source makes 2 searches per owner group (26 for
# 13 owners), so searches are spaced across all clients; 13 owners add about 3 minutes.
CODE_SEARCH_INTERVAL_SECONDS = 60 / 9
# Issue search allows 30 a minute per account: 2+ searches per owner group (26+ for 13).
ISSUE_SEARCH_INTERVAL_SECONDS = 60 / 28


class SearchPace:
    """Waits so consecutive searches start at least ``interval`` seconds apart."""

    def __init__(
        self,
        interval: float = CODE_SEARCH_INTERVAL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        deadline: float | None = None,
    ) -> None:
        self.interval, self.clock, self.sleep = interval, clock, sleep
        self.deadline = deadline  # on ``clock``; never wait past it
        self.last: float | None = None

    def __call__(self) -> None:
        if self.last is not None:
            wait = self.last + self.interval - self.clock()
            if wait > 0:
                if self.deadline is not None and self.clock() + wait > self.deadline:
                    raise RunDeadline("read deadline: the search was not started")
                self.sleep(wait)
        self.last = self.clock()


# GitHub's search answers 403 or 429 when its primary or secondary rate limit is hit
# (backlog-sync 2026-12-07 14:05Z and 15:05Z: "You have exceeded a secondary rate limit").
# The search waits as GitHub asks (Retry-After, else the primary reset, else one minute)
# and tries once more; a wait longer than the cap is not taken. A second refusal skips that
# owner group as ``rate_limited``: it is not an error, because the next hourly run reads it.
SEARCH_RATE_LIMIT_STATUS = frozenset({403, 429})
SEARCH_RATE_LIMIT_WAIT_SECONDS = 60.0
SEARCH_RATE_LIMIT_MAX_WAIT_SECONDS = 120.0


class SearchRateLimited(httpx.HTTPStatusError):
    """GitHub search refused the request for its rate limit, also after one wait."""


def rate_limit_wait(response: httpx.Response, now: float) -> float | None:
    """Seconds GitHub asks to wait, or None when the response is not a rate limit."""
    if response.status_code not in SEARCH_RATE_LIMIT_STATUS:
        return None
    headers = response.headers
    retry_after = headers.get("retry-after", "")
    if retry_after.isdigit():
        return float(retry_after)
    if headers.get("x-ratelimit-remaining") == "0":
        reset = headers.get("x-ratelimit-reset", "")
        return (
            max(float(reset) - now, 1.0)
            if reset.isdigit()
            else SEARCH_RATE_LIMIT_WAIT_SECONDS
        )
    try:
        message = str(response.json().get("message", ""))
    except ValueError:
        return None
    return SEARCH_RATE_LIMIT_WAIT_SECONDS if "rate limit" in message.lower() else None


def search(
    gh: httpx.Client,
    path: str,
    params: Mapping[str, Any],
    sleep: Callable[[float], None] | None = None,
    now: Callable[[], float] = time.time,
) -> httpx.Response:
    """One GitHub search; a rate limit is waited out once (raises SearchRateLimited)."""
    response = gh.get(path, params=dict(params))
    wait = rate_limit_wait(response, now())
    if wait is not None and wait <= SEARCH_RATE_LIMIT_MAX_WAIT_SECONDS:
        (sleep or time.sleep)(wait)
        response = gh.get(path, params=dict(params))
        wait = rate_limit_wait(response, now())
    if wait is not None:
        raise SearchRateLimited(
            f"GitHub search rate limit ({response.status_code})",
            request=response.request,
            response=response,
        )
    response.raise_for_status()
    return response


# A file download that fails (timeout, reset, corrupt body) skips that file. After this many
# for one file kind in one owner group, that kind stops downloading, so 30 s timeouts cannot
# pile up (the read deadline bounds the rest); other kinds and groups keep their own budget.
FILE_DOWNLOAD_FAILURES = 3


@dataclass
class FileFailures:
    """File download failures so far in one owner group."""

    limit: int = FILE_DOWNLOAD_FAILURES
    count: int = 0
    # shared by every group of the run: only the first failure goes to Sentry, because
    # each capture() blocks on a flush
    reported: list[bool] = field(default_factory=lambda: [False])

    @property
    def exhausted(self) -> bool:
        return self.count >= self.limit


def file_items(
    gh: httpx.Client,
    owners: Iterable[str],
    report: Report,
    pace: Callable[[], None] = lambda: None,
    failures: FileFailures | None = None,
    sleep: Callable[[float], None] | None = None,
) -> Iterator[Item]:
    users = " ".join(f"user:{o}" for o in owners)
    failures = failures if failures is not None else FileFailures()
    for kind, (terms, parse) in FILE_KINDS.items():
        failures.count = (
            0  # a budget per file kind: broken reviews never block incidents
        )
        pace()
        response = search(
            gh,
            "/search/code",
            {"q": f"{terms} extension:md {users}", "per_page": 100},
            sleep,
        )
        for hit in response.json()["items"]:
            if failures.exhausted:
                report.log(
                    "files_stopped", owners=",".join(owners), failures=failures.count
                )
                break  # next file kind
            repo, path = hit["repository"]["full_name"], hit["path"]
            try:  # a download that fails skips that file, like an HTTP error status
                raw = gh.get(
                    f"/repos/{repo}/contents/{urllib.parse.quote(path)}",
                    headers={"Accept": "application/vnd.github.raw+json"},
                )
            except RunDeadline:
                # out of read time: the whole group stops and adds nothing. A partial read is
                # never kept: with a key shared by two files it could repoint a task.
                raise
            except (httpx.TransportError, httpx.DecodingError) as exc:
                if not failures.reported[0]:
                    failures.reported[0] = True
                    capture(exc)
                failures.count += 1
                report.log(
                    "error",
                    source=kind,
                    where=f"{repo}/{path}",
                    kind=type(exc).__name__,
                )
                continue
            if raw.status_code != 200:
                if (
                    raw.status_code >= 500
                ):  # transient: spends the budget like a timeout
                    failures.count += 1
                report.log(
                    "error", source=kind, where=f"{repo}/{path}", status=raw.status_code
                )
                continue
            if _is_template(path, raw.text):
                continue
            yield from parse(raw.text, hit["html_url"], repo)


# --- tasks-api ------------------------------------------------------------------------


# tasks-api sits on a scale-to-zero Neon compute: a cold wake or a recycled keep-alive
# connection shows up as RemoteProtocolError / ReadTimeout (runs 2026-11-16 17:05,
# 2026-11-18 01:05 and 14:05). Reads are retried on any transport error and on 502/503/504.
# Writes are never retried: a repeated PUT is decided on a stale read (it can overwrite
# create-only fields the owner set meanwhile, or 412 against its own committed write) and a
# repeated archive adds a second event. A failed write fails that item for this run only; the
# next hourly run reconciles it from a fresh read.
TASKS_API_ATTEMPTS = 3
TASKS_API_BACKOFF = (2.0, 5.0)  # seconds before attempt 2 and 3
# Retries per run, so an API that is down cannot stretch a run past the hourly cron
# (worst case adds 8 x (30 s timeout + backoff) to the run).
TASKS_API_RETRY_BUDGET = 8
RETRY_STATUS = frozenset({502, 503, 504})
# Wall-clock budget for one run, counted from the start of main() (monotonic), so source
# collection counts too. The cron is hourly: past the deadline no new request starts, every
# remaining item fails fast and the heartbeat still goes out with 15 min to spare. A request's
# timeout never reaches past the deadline, and a retry starts only if a full timeout still fits.
RUN_DEADLINE_SECONDS = 45 * 60
# Reading the sources stops here, so the tasks-api phase keeps 15 minutes of the run budget:
# no paced search waits past it and no source or owner group starts after it.
READ_DEADLINE_SECONDS = 30 * 60
REQUEST_TIMEOUT_SECONDS = 30


class RunDeadline(httpx.TransportError):
    """The run's time budget is spent: the request was never sent."""


class TasksApi:
    """The two calls the sync needs; ``client`` carries the base URL and bearer token."""

    def __init__(
        self,
        client: httpx.Client,
        sleep: Callable[[float], Any] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        budget: float = RUN_DEADLINE_SECONDS,
    ) -> None:
        self.client = client
        self.sleep = sleep
        self.clock = clock
        self.deadline = clock() + budget
        self.retries_left = TASKS_API_RETRY_BUDGET

    @staticmethod
    def path(item: Item) -> str:
        return f"/v1/tasks/external/{item.source}/{urllib.parse.quote(item.external_id, safe='/')}"

    def _send(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        read = method == "GET"
        for attempt in range(TASKS_API_ATTEMPTS):
            if self.clock() >= self.deadline:
                raise RunDeadline("run deadline reached")
            backoff = TASKS_API_BACKOFF[min(attempt, len(TASKS_API_BACKOFF) - 1)]
            remaining = self.deadline - self.clock()
            timeout = min(REQUEST_TIMEOUT_SECONDS, max(remaining, 1.0))
            try:
                response = self.client.request(method, url, timeout=timeout, **kwargs)
            except httpx.TransportError:
                if not (read and self._may_retry(attempt, backoff)):
                    raise
            else:
                if not (
                    read
                    and response.status_code in RETRY_STATUS
                    and self._may_retry(attempt, backoff)
                ):
                    return response
            self.retries_left -= 1
            self.sleep(backoff)
        raise AssertionError("unreachable")  # pragma: no cover

    def _may_retry(self, attempt: int, backoff: float) -> bool:
        """Another attempt is left, the run budget has retries, and a full timeout still fits."""
        return (
            attempt < TASKS_API_ATTEMPTS - 1
            and self.retries_left > 0
            and self.clock() + backoff + REQUEST_TIMEOUT_SECONDS <= self.deadline
        )

    def get(self, item: Item) -> dict[str, Any] | None:
        response = self._send("GET", self.path(item))
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()

    def put(
        self, item: Item, body: Mapping[str, Any], version: Any = None
    ) -> dict[str, Any]:
        """With ``version`` (from the read), a task edited since is not overwritten (412)."""
        headers = {"If-Match": f'"{version}"'} if version is not None else None
        response = self._send("PUT", self.path(item), json=dict(body), headers=headers)
        response.raise_for_status()
        return response.json()

    def archive(self, task_id: str, reason: str) -> None:
        self._send(
            "POST", f"/v1/tasks/{task_id}/archive", json={"reason": reason}
        ).raise_for_status()


def changes(item: Item, task: Mapping[str, Any]) -> dict[str, Any]:
    """The sync-owned fields that differ from the stored task."""
    out = {}
    for name in SYNC_FIELDS:
        if name not in item.body or (name == "description" and not item.described):
            continue
        if (
            name == "description"
            and item.source == "sentry"
            and PLACES_HEAD in str(task.get(name) or "")
        ):
            continue  # its places are of an earlier event than any Sentry still holds
        want, have = item.body[name], task.get(name)
        if name == "tags":
            want, have = sorted(want), sorted(have or [])
        if (
            name == "status"
            and item.source == "sentry"
            and have not in ("done", "cancelled")
        ):
            continue  # only a regression of a closed task reopens it
        if want != have:
            out[name] = item.body[name]
    return out


def apply(
    items: Iterable[Item], api: TasksApi | None, report: Report, *, dry_run: bool
) -> None:
    seen: set[str] = set()
    for item in items:
        if item.key in seen:
            continue
        seen.add(item.key)
        summary = {"key": item.key, "title": item.body["title"]}
        if api is None:
            report.log("would_upsert", **summary, status=item.body.get("status"))
            continue
        try:
            task = api.get(item)
            if task is None:
                if dry_run:
                    report.log("would_create", **summary)
                    continue
                result = api.put(item, item.body)
                task = result["task"]
                report.log("created", **summary, task=task["number"])
            else:
                diff = changes(item, task)
                if not diff:
                    report.log("unchanged", key=item.key, task=task["number"])
                elif dry_run:
                    report.log("would_update", **summary, fields=sorted(diff))
                else:
                    # TaskCreate needs a title; an unchanged title is not rewritten.
                    body = {"title": item.body["title"], **diff}
                    task = api.put(item, body, task.get("version"))["task"]
                    report.log(
                        "updated",
                        key=item.key,
                        task=task["number"],
                        fields=sorted(diff),
                    )
            if item.archive_reason and task.get("archived_at") is None and not dry_run:
                api.archive(task["id"], item.archive_reason)
                report.log("archived", key=item.key, task=task["number"])
        except httpx.HTTPError as exc:  # one bad item never blocks the rest
            if not report.counts["errors"]:
                capture(exc)
            status = (
                exc.response.status_code
                if isinstance(exc, httpx.HTTPStatusError)
                else None
            )
            report.log("error", key=item.key, kind=type(exc).__name__, status=status)


# Only issues first seen this recently are announced (no flood of old ones).
ALERT_DAYS = 3
# New notifications stored per run; the rest follow on the next run.
NOTIFY_LIMIT = 10


def sentry_alerts(
    items: Iterable[Item], today: date | None = None
) -> list[dict[str, Any]]:
    """One notification body per recent Sentry issue, oldest key first.

    Each body has the permanent dedupe key ``sentry-issue:<key>``, so the notifications cell
    stores it once: a run that fails to queue it simply tries again on the next run, and
    overlapping runs never send it twice. Only the project, the exception type and the
    Sentry link are sent: never the exception message (runbook rule 5), and not the culprit
    location either, since a URL path in it can hold an identifier."""
    since = date.fromordinal(
        (today or date.today()).toordinal() - ALERT_DAYS
    ).isoformat()
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in sorted(items, key=lambda i: i.key):
        if (
            item.source != "sentry"
            or item.key in seen
            or (item.first_seen or "") < since
        ):
            continue
        seen.add(item.key)
        fatal = "level:fatal" in item.body.get("tags", [])
        what = item.body["title"].split(" at ", 1)[0].removeprefix("[sentry] ")
        out.append(
            {
                "title": f"Sentry: {what}"[:200],
                "message": f"{what}\n{item.body.get('external_url', '')}",
                "notification_type": "sentry_issue",
                "severity": "critical" if fatal else "warning",
                "dedupe_key": f"sentry-issue:{item.key}"[:200],
            }
        )
    return out


def notify_sentry(
    env: Mapping[str, str], items: Iterable[Item], today: date | None = None
) -> dict[str, int] | None:
    """Queues the recent Sentry issues in the notifications cell; never fails the run.
    Returns counts, or None when alerts are not configured."""
    api = env.get("EMPIRE_NOTIFICATIONS_API", "").strip()
    token = env.get("BACKLOG_SYNC_TOKEN", "").strip()
    if not api or not token or urllib.parse.urlsplit(api).scheme != "https":
        return None
    counts = {"queued": 0, "existing": 0, "failed": 0, "deferred": 0}
    bodies = sentry_alerts(items, today)
    for n, body in enumerate(bodies):
        if counts["queued"] >= NOTIFY_LIMIT:
            counts["deferred"] = len(bodies) - n
            break
        try:
            response = httpx.post(
                f"{api.rstrip('/')}/v1/notifications",
                json=body,
                headers={
                    "Authorization": f"Bearer {token}",
                    "X-Empire-Channel": "workflow",
                },
                timeout=15,
                follow_redirects=False,  # never forward a token
            )
            response.raise_for_status()
            # A repeat returns the stored row (outcome existing): it never uses the limit.
            stored = response.json().get("outcome") if response.content else None
            counts["existing" if stored == "existing" else "queued"] += 1
        except (httpx.HTTPError, ValueError) as exc:
            counts["failed"] += 1
            status = (
                exc.response.status_code
                if isinstance(exc, httpx.HTTPStatusError)
                else None
            )
            print(
                json.dumps(
                    {
                        "event": "backlog.notify",
                        "ok": False,
                        "kind": type(exc).__name__,
                        "status": status,
                    }
                )
            )
            if status is None or status in (401, 403) or status >= 500:
                # Unreachable, slow or failing, or the token lacks the scope (before the
                # rotation): stop here so an outage never eats the run's time budget.
                # The dedupe key makes the next run try again.
                break
    return counts


# --- run -------------------------------------------------------------------------------


GitHub = httpx.Client | Mapping[str, httpx.Client]
# A GitHub user or organisation login: letters, digits and single inner hyphens, 1-39 chars.
GITHUB_OWNER = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}")


def check_owners(owners: list[str]) -> None:
    """Raises ValueError unless every owner is a GitHub login; the message carries entry
    numbers only, never a value (a mistyped owner may be a pasted token)."""
    if not owners:
        raise ValueError("no GitHub owners configured")
    for number, owner in enumerate(owners, start=1):
        if not GITHUB_OWNER.fullmatch(owner):
            raise ValueError(
                f"BACKLOG_SYNC_GITHUB_OWNERS entry {number} is not a GitHub owner"
            )


def owner_tokens(owners: Iterable[str], default: str, mapping: str) -> dict[str, str]:
    """The GitHub token for each owner: its own ``owner=token`` entry, else the default.

    Raises ValueError for a malformed entry or an owner left without a token; the message
    never carries a token value.
    """
    specific: dict[str, str] = {}
    first: dict[str, int] = {}
    entries = [e for e in mapping.split(",") if e.strip()]
    for number, entry in enumerate(entries, start=1):
        owner, sep, token = entry.partition("=")
        if not sep or not owner.strip() or not token.strip():
            raise ValueError(
                f"BACKLOG_SYNC_GITHUB_TOKENS entry {number} is not owner=token"
            )
        key, token = owner.strip().lower(), token.strip()  # GitHub owners ignore case
        if specific.get(key, token) != token:  # entry numbers only: never a value
            raise ValueError(
                f"BACKLOG_SYNC_GITHUB_TOKENS entries {first[key]} and {number}"
                " name one owner twice"
            )
        first.setdefault(key, number)
        specific[key] = token
    owners = list(owners)
    check_owners(owners)
    tokens = {o: specific.get(o.lower(), default.strip()) for o in owners}
    if missing := [o for o, t in tokens.items() if not t]:
        raise ValueError(f"no GitHub token for owner(s): {', '.join(missing)}")
    return tokens


def stable_order(item: Item) -> tuple[str, str]:
    """Sort key for one source's items: whatever group was read first, the same file wins
    a key shared by two files every run (apply() keeps the first item of a key). The
    source link is stable; the content is not."""
    return item.key, str(item.body.get("external_url", ""))


def resolve_shared_keys(items: list[Item]) -> list[Item]:
    """One item per key, in read order (the hourly group rotation decides who is synced
    first); a key two files share is won by ``stable_order``, at its first position."""
    best: dict[str, Item] = {}
    for item in items:
        if item.key not in best or stable_order(item) < stable_order(best[item.key]):
            best[item.key] = item
    seen: set[str] = set()
    out: list[Item] = []
    for item in items:
        if item.key not in seen:
            seen.add(item.key)
            out.append(best[item.key])
    return out


def owner_groups(
    gh: GitHub | None, owners: Iterable[str]
) -> list[tuple[list[str], httpx.Client]]:
    """Owners grouped by the client (token) that reads them, in owner order."""
    if gh is None:
        return []
    if isinstance(gh, httpx.Client):
        return [(list(owners), gh)]
    groups: dict[int, tuple[list[str], httpx.Client]] = {}
    for owner in owners:
        client = gh[owner]
        groups.setdefault(id(client), ([], client))[0].append(owner)
    return list(groups.values())


def collect(
    sources: Iterable[str],
    gh: GitHub | None,
    sentry: httpx.Client | None,
    owners: list[str],
    org: str,
    report: Report,
    bot_repos: Iterable[str] = (),
    pace: Callable[[], None] | None = None,
    issue_pace: Callable[[], None] | None = None,
    read_deadline: float | None = None,
) -> list[Item]:
    """Read every source. A source (or one owner group of a GitHub source) that fails is
    logged and skipped; the rest still sync."""

    def need(client: httpx.Client | None) -> httpx.Client:
        assert client is not None  # main() refuses to start without the token
        return client

    groups = owner_groups(gh, owners)
    if groups:  # start from another group every hour, so no group is always last
        turn = int(time.time() // 3600) % len(groups)
        groups = groups[turn:] + groups[:turn]
    # one pace per search API for every owner group: the quotas are per GitHub account
    search_pace = pace or SearchPace(deadline=read_deadline)
    issues_pace = issue_pace or SearchPace(
        ISSUE_SEARCH_INTERVAL_SECONDS, deadline=read_deadline
    )
    assert groups or not ({"github", "files"} & set(sources))
    Part = tuple[str | None, Callable[[], Iterable[Item]]]

    def github_part(group: list[str], client: httpx.Client) -> Part:
        return (
            ",".join(group),
            lambda: (
                github_item(i)
                for i in github_issues(client, group, bot_repos, issues_pace)
            ),
        )

    reported = [False]

    def files_part(group: list[str], client: httpx.Client) -> Part:
        return ",".join(group), lambda: file_items(
            client,
            group,
            report,
            search_pace,
            FileFailures(
                reported=reported
            ),  # budget per group, one Sentry event per run
        )

    readers: dict[str, Callable[[], list[Part]]] = {
        "github": lambda: [github_part(g, c) for g, c in groups],
        "sentry": lambda: [
            (
                None,
                lambda: sentry_items(need(sentry), org),
            )
        ],
        "files": lambda: [files_part(g, c) for g, c in groups],
    }
    items: list[Item] = []
    for source in sources:
        found: list[Item] = []
        for scope, read in readers[source]():
            try:
                if read_deadline is not None and time.monotonic() > read_deadline:
                    raise RunDeadline("read deadline: the source was not read")
                part = list(read())  # a group that fails midway adds nothing
            except SearchRateLimited as exc:  # throttled twice: the next run reads it
                where = {} if scope is None else {"owners": scope}
                report.log(
                    "rate_limited",
                    source=source,
                    **where,
                    status=exc.response.status_code,
                )
                continue
            except (
                httpx.HTTPError
            ) as exc:  # a source that is down is skipped, not fatal
                if not isinstance(exc, RunDeadline):  # nothing was sent: no event
                    capture(exc)
                status = (
                    exc.response.status_code
                    if isinstance(exc, httpx.HTTPStatusError)
                    else exc.status  # minting the App token for this group failed
                    if isinstance(exc, GitHubAppError)
                    else None
                )
                where = {} if scope is None else {"owners": scope}
                report.log(
                    "error",
                    source=source,
                    **where,
                    kind=type(exc).__name__,
                    status=status,
                )
                continue
            found.extend(part)
        report.log("source", source=source, items=len(found))
        found = resolve_shared_keys(found)
        items.extend(found)
    return items


def heartbeat(env: Mapping[str, str], ok: bool, detail: str) -> None:
    url, token = env.get("MONITOR_URL"), env.get("HEARTBEAT_TOKEN")
    if not url or not token:
        return
    try:
        httpx.post(
            f"{url.rstrip('/')}/heartbeat/backlog-sync",
            json={"ok": ok, "detail": detail},
            headers={"Authorization": f"Bearer {token}"},
            timeout=15,
        )
    except httpx.HTTPError:
        print(json.dumps({"event": "backlog.heartbeat", "ok": False}))


def read_deadline_hook(
    deadline: float, clock: Callable[[], float] = time.monotonic
) -> Callable[[httpx.Request], None]:
    """A request hook for the source clients: no read request starts after ``deadline``
    and none may wait past it (its timeouts are capped to the time left)."""

    def check(request: httpx.Request) -> None:
        left = deadline - clock()
        if left <= 0:
            raise RunDeadline(
                "read deadline: the request was not sent", request=request
            )
        timeout = dict(request.extensions.get("timeout") or {})
        request.extensions["timeout"] = {
            k: left if v is None else min(v, left) for k, v in timeout.items()
        }

    return check


def _client(
    base: str,
    token: str,
    headers: Mapping[str, str] | None = None,
    read_deadline: float | None = None,
) -> httpx.Client:
    hooks = [] if read_deadline is None else [read_deadline_hook(read_deadline)]
    return httpx.Client(
        base_url=base,
        headers={"Authorization": f"Bearer {token}", **(headers or {})},
        timeout=REQUEST_TIMEOUT_SECONDS,
        follow_redirects=False,  # never forward a token
        event_hooks={"request": hooks},
    )


def app_clients(
    app: GitHubApp, owners: Iterable[str], read_deadline: float | None = None
) -> dict[str, httpx.Client]:
    """One GitHub client per owner, each sending that owner's installation token (minted on
    the first request, re-minted when it is due). Every owner is its own group: an
    installation token reads one account only."""
    hooks = [] if read_deadline is None else [read_deadline_hook(read_deadline)]
    return {
        owner: httpx.Client(
            base_url=GITHUB_API,
            headers=GITHUB_APP_HEADERS,
            auth=InstallationAuth(app, owner),
            timeout=REQUEST_TIMEOUT_SECONDS,
            follow_redirects=False,  # never forward a token
            event_hooks={"request": hooks},
        )
        for owner in owners
    }


def main(argv: list[str] | None = None, env: Mapping[str, str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="empire-backlog-sync", description=__doc__.splitlines()[0]
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="read only; print what would change"
    )
    parser.add_argument(
        "--sources", default=",".join(SOURCES), help="comma list of github,sentry,files"
    )
    args = parser.parse_args(argv)
    started = time.monotonic()
    read_deadline = started + READ_DEADLINE_SECONDS
    env = os.environ if env is None else env
    sources = [s for s in args.sources.split(",") if s]
    if not set(sources) <= set(SOURCES):
        parser.error(f"unknown source in {args.sources!r}")
    gh_token = env.get("BACKLOG_SYNC_GITHUB_TOKEN", "").strip()
    gh_tokens = env.get("BACKLOG_SYNC_GITHUB_TOKENS", "").strip()
    # the GitHub App wins over the PATs when both of its variables are set
    use_app = bool(
        env.get("GITHUB_APP_ID", "").strip()
        or env.get("GITHUB_APP_PRIVATE_KEY", "").strip()
    )
    sentry_token = env.get("SENTRY_AUTH_TOKEN", "").strip()
    url, token = (
        env.get("EMPIRE_TASKS_API_URL", "").strip(),
        env.get("BACKLOG_SYNC_TOKEN", "").strip(),
    )
    need = {
        "BACKLOG_SYNC_GITHUB_TOKEN": (gh_token or gh_tokens or use_app)
        if {"github", "files"} & set(sources)
        else "-",
        "SENTRY_AUTH_TOKEN": sentry_token if "sentry" in sources else "-",
        "EMPIRE_TASKS_API_URL": url if not args.dry_run else "-",
        "BACKLOG_SYNC_TOKEN": token if not args.dry_run else "-",
    }
    if missing := [k for k, v in need.items() if not v]:
        print(
            json.dumps(
                {"event": "backlog.run", "error": "missing_config", "missing": missing}
            )
        )
        return 2
    if (
        url
        and urllib.parse.urlsplit(url).scheme != "https"
        and urllib.parse.urlsplit(url).hostname not in ("127.0.0.1", "localhost")
    ):
        print(
            json.dumps(
                {"event": "backlog.run", "error": "EMPIRE_TASKS_API_URL must be https"}
            )
        )
        return 2
    owners = [
        o.strip()
        for o in env.get("BACKLOG_SYNC_GITHUB_OWNERS", "bookchaowalit").split(",")
        if o.strip()
    ]
    bot_repos = [
        r.strip()
        for r in env.get("BACKLOG_SYNC_BOT_REPOS", AUTOPILOT_REPOS).split(",")
        if r.strip()
    ]
    gh: dict[str, httpx.Client] | None = None
    app_client: httpx.Client | None = None
    if {"github", "files"} & set(sources) and use_app:
        app_client = httpx.Client(
            base_url=GITHUB_API,
            timeout=REQUEST_TIMEOUT_SECONDS,
            follow_redirects=False,  # never forward the App JWT
            event_hooks={"request": [read_deadline_hook(read_deadline)]},
        )
        try:
            check_owners(owners)
            app = app_from_env(env, GITHUB_APP_PERMISSIONS, app_client)
        except ValueError as exc:  # names a variable or an entry number, never a value
            app_client.close()
            print(
                json.dumps(
                    {
                        "event": "backlog.run",
                        "error": "missing_config",
                        "detail": str(exc),
                    }
                )
            )
            return 2
        assert app is not None  # use_app: at least one App variable is set
        gh = app_clients(app, owners, read_deadline)
    elif {"github", "files"} & set(sources):
        try:
            tokens = owner_tokens(owners, gh_token, gh_tokens)
        except ValueError as exc:  # the message names owners, never a token
            print(
                json.dumps(
                    {
                        "event": "backlog.run",
                        "error": "missing_config",
                        "detail": str(exc),
                    }
                )
            )
            return 2
        clients = {
            t: _client(
                GITHUB_API,
                t,
                {"Accept": "application/vnd.github+json"},
                read_deadline=read_deadline,
            )
            for t in dict.fromkeys(tokens.values())
        }
        gh = {owner: clients[t] for owner, t in tokens.items()}
    report = Report()
    sentry = (
        _client(SENTRY_API, sentry_token, read_deadline=read_deadline)
        if sentry_token
        else None
    )
    tasks = (
        _client(url, token, {"X-Empire-Channel": "workflow"}) if url and token else None
    )
    try:
        items = collect(
            sources,
            gh,
            sentry,
            owners,
            env.get("SENTRY_ORG", "personal-yu0"),
            report,
            bot_repos,
            read_deadline=read_deadline,
        )
        api = None
        if tasks:
            api = TasksApi(
                tasks, budget=RUN_DEADLINE_SECONDS - (time.monotonic() - started)
            )
        apply(items, api, report, dry_run=args.dry_run)
        if not args.dry_run and (counts := notify_sentry(env, items)):
            print(json.dumps({"event": "backlog.notify", **counts}))
            report.counts["notify_failed"] = counts["failed"]
    finally:
        github_clients = list({id(c): c for c in (gh or {}).values()}.values())
        for client in (*github_clients, app_client, sentry, tasks):
            if client is not None:
                client.close()
    ok = report.counts["errors"] == 0
    print(
        json.dumps(
            {"event": "backlog.run", "dry_run": args.dry_run, "ok": ok, **report.counts}
        )
    )
    if not args.dry_run:
        detail = f"errors={report.counts['errors']}"
        if report.counts["rate_limited"]:
            detail += f" rate_limited={report.counts['rate_limited']}"
        if report.counts.get("notify_failed"):
            detail += f" notify_failed={report.counts['notify_failed']}"
        heartbeat(env, ok, detail)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
