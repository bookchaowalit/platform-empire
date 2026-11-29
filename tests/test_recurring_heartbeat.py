"""The cron reports heartbeat recurring-gen to the uptime Worker (monitoring audit 2026-11-29)."""

from __future__ import annotations

import http.client
import io
import json
import urllib.request
from typing import Any, cast

import pytest

import empire_platform.recurring as job

MONITOR = {"MONITOR_URL": "https://monitor.test/", "HEARTBEAT_TOKEN": "hb"}


class Opener:
    def __init__(self, calls: list[Any], fail: Exception | None = None) -> None:
        self.calls, self.fail = calls, fail

    def open(self, request: urllib.request.Request, timeout: float) -> Any:
        if self.fail:
            raise self.fail
        self.calls.append(
            (
                request.full_url,
                request.get_header("Authorization"),
                request.get_header("User-agent"),
                json.loads(cast(bytes, request.data)),
                timeout,
            )
        )
        return io.BytesIO()


def test_heartbeat_posts_job_body_token_and_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Any] = []
    monkeypatch.setattr(urllib.request, "build_opener", lambda *h: Opener(calls))
    job.heartbeat(False, ["run"], MONITOR)
    assert calls == [
        (
            "https://monitor.test/heartbeat/recurring-gen",
            "Bearer hb",
            "empire-recurring-gen",
            {"ok": False, "failed": ["run"]},
            15,
        )
    ]


def test_heartbeat_skips_without_config_or_https_and_never_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Any] = []
    monkeypatch.setattr(
        urllib.request, "build_opener", lambda *h: Opener(calls, OSError("down"))
    )
    job.heartbeat(True, [], {})
    job.heartbeat(True, [], {"MONITOR_URL": "http://m.test", "HEARTBEAT_TOKEN": "hb"})
    job.heartbeat(True, [], MONITOR)  # network error: logged, not raised
    assert calls == []


def test_no_redirects() -> None:
    req = urllib.request.Request("https://monitor.test/heartbeat/x")
    assert (
        job._NoRedirect().redirect_request(
            req,
            io.BytesIO(),
            302,
            "Found",
            http.client.HTTPMessage(),
            "https://evil.test/",
        )
        is None
    )


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    calls: list[Any] = []
    monkeypatch.setattr(
        job, "heartbeat", lambda ok, failed, env=None: calls.append((ok, failed))
    )
    return calls


@pytest.mark.parametrize(
    ("code", "beat"), [(0, (True, [])), (1, (False, ["run"])), (2, (False, ["config"]))]
)
def test_main_reports_outcome(
    monkeypatch: pytest.MonkeyPatch, sent: list[Any], code: int, beat: Any
) -> None:
    monkeypatch.setattr(job, "_main", lambda argv: code)
    assert job.main([]) == code
    assert sent == [beat]


def test_dry_run_sends_nothing(
    monkeypatch: pytest.MonkeyPatch, sent: list[Any]
) -> None:
    monkeypatch.setattr(job, "_main", lambda argv: 0)
    assert job.main(["--dry-run"]) == 0
    assert sent == []


def test_main_crash_and_exit_report(
    monkeypatch: pytest.MonkeyPatch, sent: list[Any]
) -> None:
    def boom(argv: Any) -> Any:
        raise ValueError("not json")

    monkeypatch.setattr(job, "_main", boom)
    with pytest.raises(ValueError, match="not json"):
        job.main([])

    def bad_arg(argv: Any) -> Any:
        raise SystemExit(2)

    monkeypatch.setattr(job, "_main", bad_arg)
    with pytest.raises(SystemExit):
        job.main([])
    assert sent == [(False, ["crash"]), (False, ["config"])]


def test_a_failing_log_never_changes_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken_print(*a: Any, **kw: Any) -> None:
        raise OSError("stdout closed")

    monkeypatch.setattr("builtins.print", broken_print)
    monkeypatch.setattr(
        urllib.request, "build_opener", lambda *h: Opener([], OSError("down"))
    )
    job.heartbeat(True, [], MONITOR)
    job.heartbeat(True, [], {"MONITOR_URL": "http://m.test", "HEARTBEAT_TOKEN": "hb"})
