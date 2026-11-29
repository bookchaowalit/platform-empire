"""A single tasks-publisher run reports heartbeat tasks-publisher to the uptime Worker."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from tasks_api import publisher

MONITOR = {"MONITOR_URL": "https://monitor.test/", "HEARTBEAT_TOKEN": "hb"}


def test_heartbeat_posts_job_body_token_and_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Any] = []

    def fake_post(url: str, **kw: Any) -> httpx.Response:
        calls.append((url, kw))
        return httpx.Response(204)

    monkeypatch.setattr(httpx, "post", fake_post)
    publisher.heartbeat(False, ["publish"], MONITOR)
    url, kw = calls[0]
    assert url == "https://monitor.test/heartbeat/tasks-publisher"
    assert kw["json"] == {"ok": False, "failed": ["publish"]}
    assert kw["headers"] == {
        "Authorization": "Bearer hb",
        "User-Agent": "empire-tasks-publisher",
    }
    assert kw["timeout"] == 15


def test_heartbeat_skips_without_config_or_https_and_never_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Any] = []
    monkeypatch.setattr(httpx, "post", lambda url, **kw: calls.append(url))
    publisher.heartbeat(True, [], {})
    publisher.heartbeat(
        True, [], {"MONITOR_URL": "http://m.test", "HEARTBEAT_TOKEN": "hb"}
    )
    assert calls == []

    def boom(url: str, **kw: Any) -> Any:
        raise httpx.ConnectError("down")

    monkeypatch.setattr(httpx, "post", boom)
    publisher.heartbeat(True, [], MONITOR)  # logged, not raised


class FakeCluster:
    def connect(self, role: str) -> Any:
        raise AssertionError("not used")


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    calls: list[Any] = []
    monkeypatch.setattr(
        publisher, "heartbeat", lambda ok, failed, env=None: calls.append((ok, failed))
    )
    import graph_service.consumer as consumer

    import empire_platform.devdb as devdb

    monkeypatch.setattr(devdb, "default_cluster", lambda: FakeCluster())
    monkeypatch.setattr(consumer, "GraphConsumer", lambda connect: object())
    return calls


@pytest.mark.parametrize(
    ("failed", "code", "beat"), [(0, 0, (True, [])), (2, 1, (False, ["publish"]))]
)
def test_single_run_reports_outcome(
    monkeypatch: pytest.MonkeyPatch, sent: list[Any], failed: int, code: int, beat: Any
) -> None:
    monkeypatch.setattr(
        publisher,
        "publish",
        lambda connect, deliver, batch: publisher.PublishReport(
            delivered=1, failed=failed
        ),
    )
    assert publisher.main([]) == code
    assert sent == [beat]


def test_single_run_crash_reports_and_reraises(
    monkeypatch: pytest.MonkeyPatch, sent: list[Any]
) -> None:
    def boom(connect: Any, deliver: Any, batch: int) -> Any:
        raise RuntimeError("db down")

    monkeypatch.setattr(publisher, "publish", boom)
    with pytest.raises(RuntimeError, match="db down"):
        publisher.main([])
    assert sent == [(False, ["crash"])]


def test_heartbeat_logs_a_refused_post(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(httpx, "post", lambda url, **kw: httpx.Response(403))
    publisher.heartbeat(True, [], MONITOR)
    assert '"status": 403' in capsys.readouterr().out


def test_db_config_exit_reports_config(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []
    monkeypatch.setattr(
        publisher, "heartbeat", lambda ok, failed, env=None: calls.append((ok, failed))
    )
    import empire_platform.devdb as devdb

    def no_db() -> Any:
        raise SystemExit("set EMPIRE_DATABASE_URL")

    monkeypatch.setattr(devdb, "default_cluster", no_db)
    with pytest.raises(SystemExit):
        publisher.main([])
    with pytest.raises(SystemExit):
        publisher.main(
            ["--loop", "5"]
        )  # the loop service is not the cron: no heartbeat
    assert calls == [(False, ["config"])]
