"""Hosted token rotation: provider pushes over HTTP, due detection, no secret in output."""

from __future__ import annotations

import base64
import json
import time
import uuid

import httpx
import pytest

from empire_platform import hosted_rotate as hr
from empire_platform import rotate


def _jwt(exp: float, delegation: str | None = None) -> str:
    claims: dict = {"exp": int(exp)}
    if delegation:
        claims["del"] = delegation
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=")
    return f"e30.{body.decode()}.sig"


PROJECTS = {
    "data": {
        "projects": {
            "edges": [
                {
                    "node": {
                        "id": "p1",
                        "name": "life-goals-api",
                        "environments": {
                            "edges": [{"node": {"id": "e1", "name": "production"}}]
                        },
                        "services": {
                            "edges": [{"node": {"id": "s1", "name": "goals-api"}}]
                        },
                    }
                }
            ]
        }
    }
}


class Recorder:
    def __init__(self, deployed: str | None) -> None:
        self.deployed = deployed
        self.vercel_state = "READY"
        self.vercel_auth = True
        self.cloudflare_user_token = False
        self.infisical_auth = True
        self.vercel_failed: list = []
        self.vercel_value: str | None = deployed
        self.vercel_sensitive = False
        self.infisical_value: str | None = deployed
        self.calls: list[tuple[str, str, dict]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        self.calls.append((request.method, str(request.url), body))
        url = str(request.url)
        if "railway" in url:
            query = body["query"]
            if "projects" in query:
                return httpx.Response(200, json=PROJECTS)
            if "variables(" in query:
                return httpx.Response(
                    200,
                    json={
                        "data": {"variables": {"GOALS_PUBLISHER_TOKEN": self.deployed}}
                    },
                )
            if "variableUpsert" in query:
                return httpx.Response(200, json={"data": {"variableUpsert": True}})
        if "vercel" in url and "/v6/deployments" in url:
            return httpx.Response(
                200, json={"deployments": [{"uid": "d1", "name": "owner-web"}]}
            )
        if "vercel" in url and request.method == "GET" and "/v10/projects/" in url:
            envs = [
                {"id": "env2", "key": "EMPIRE_CELL_TOKEN", "target": ["preview"]},
            ]
            if self.vercel_value is not None:
                envs.append(
                    {"id": "env1", "key": "EMPIRE_CELL_TOKEN", "target": ["production"]}
                )
            return httpx.Response(200, json={"envs": envs})
        if "vercel" in url and "/v1/projects/" in url and "/env/env1" in url:
            value = "" if self.vercel_sensitive else self.vercel_value
            return httpx.Response(200, json={"value": value})
        if "vercel" in url and "/v9/projects/" in url:
            return httpx.Response(200 if self.vercel_auth else 403, json={})
        if "cloudflare" in url and "/tokens/verify" in url:
            ok = ("/user/" in url) == self.cloudflare_user_token
            return httpx.Response(
                200 if ok else 401,
                json={"result": {"status": "active"} if ok else None},
            )
        if "infisical" in url and request.method == "GET":
            if self.infisical_value is None:
                return httpx.Response(404, json={})
            return httpx.Response(
                200, json={"secret": {"secretValue": self.infisical_value}}
            )
        if "infisical" in url and "ROTATE_PREFLIGHT_AT" in url:
            return httpx.Response(200 if self.infisical_auth else 403, json={})
        if "vercel" in url and request.method == "POST" and "/v13/deployments" in url:
            return httpx.Response(200, json={"id": "dpl1"})
        if "vercel" in url and "/v13/deployments/dpl1" in url:
            return httpx.Response(200, json={"readyState": self.vercel_state})
        if "vercel" in url:
            return httpx.Response(200, json={"failed": self.vercel_failed})
        if "cloudflare" in url:
            return httpx.Response(200, json={"success": True})
        if "universal-auth/login" in url:
            return httpx.Response(200, json={"accessToken": "inf"})
        if "infisical" in url:
            return httpx.Response(200, json={})
        return httpx.Response(404)


TARGETS = [
    hr.HostedTarget(
        "goals-publisher",
        "railway",
        "GOALS_PUBLISHER_TOKEN",
        "life-goals-api",
        "goals-api",
    ),
    hr.HostedTarget("solo-web", "vercel", "EMPIRE_CELL_TOKEN", "owner-web"),
    hr.HostedTarget(
        "owner-mcp",
        "cloudflare",
        "EMPIRE_OWNER_MCP_TOKEN",
        worker="solo-empire-mcp-remote",
    ),
    hr.HostedTarget(
        "owner-mcp",
        "infisical",
        "EMPIRE_AUTOMATION_TOKEN_OWNER_MCP",
        path="/empire-platform",
    ),
]


def _apis(recorder: Recorder) -> tuple[hr.Apis, httpx.Client]:
    client = httpx.Client(transport=httpx.MockTransport(recorder))
    env = {
        "RAILWAY_API_TOKEN": "r",
        "VERCEL_TOKEN": "v",
        "CLOUDFLARE_API_TOKEN": "c",
        "CLOUDFLARE_ACCOUNT_ID": "acct",
        "INFISICAL_CLIENT_ID": "id",
        "INFISICAL_CLIENT_SECRET": "secret",
        "INFISICAL_PROJECT_ID": "proj",
    }
    return hr.build_apis(env, client), client


def test_contract_loads_for_both_rotations():
    hosted, within = hr.load_hosted_targets()
    assert within == 10
    providers = {t.provider for t in hosted}
    assert providers == {"railway", "vercel", "cloudflare", "infisical"}
    vercel = {t.automation: t.project for t in hosted if t.provider == "vercel"}
    assert vercel == {
        "solo-web": "owner-web",
        "accounts-web": "accounts-web",
        "content-web": "solo-empire-content-frontend",
    }
    legacy, _ = rotate.load_targets()
    assert {t.provider for t in legacy} == {"railway", "vercel"}


def test_fresh_copies_are_not_due_but_a_worker_secret_always_is():
    recorder = Recorder(_jwt(time.time() + 25 * 86400))
    apis, _ = _apis(recorder)
    due = hr.due_hosted(TARGETS, apis, 10, time.time(), force=False)
    # A Cloudflare Worker secret cannot be read back, so owner-mcp rotates every run.
    assert due == {"owner-mcp": "expiry not readable; rotate every run"}


def test_a_fresh_vercel_token_is_not_due_and_its_project_is_not_redeployed(capsys):
    recorder = Recorder(_jwt(time.time() + 25 * 86400))
    apis, _ = _apis(recorder)
    due = hr.due_hosted(TARGETS[1:2], apis, 10, time.time(), force=False)
    assert due == {}
    assert hr.run(TARGETS[1:2], due, lambda n: {}, apis, False) == 0
    assert not any("/v13/deployments" in u for _, u, _ in recorder.calls)
    assert '"action": "none"' in capsys.readouterr().out


def test_an_expiring_or_missing_vercel_or_infisical_copy_is_due():
    for value in (_jwt(time.time() + 3 * 86400), None):
        recorder = Recorder(value)
        apis, _ = _apis(recorder)
        due = hr.due_hosted(
            [TARGETS[1], TARGETS[3]], apis, 10, time.time(), force=False
        )
        assert due == {
            "solo-web": "deployed token missing or expiring",
            "owner-mcp": "deployed token missing or expiring",
        }


def test_a_vercel_value_that_cannot_be_read_back_is_due():
    recorder = Recorder(_jwt(time.time() + 25 * 86400))
    recorder.vercel_sensitive = True  # Vercel returns no value for a sensitive variable
    apis, _ = _apis(recorder)
    due = hr.due_hosted(TARGETS[1:2], apis, 10, time.time(), force=False)
    assert due == {"solo-web": "deployed token unreadable (RuntimeError)"}


def _state(delegation: str | None, kept: bool = True):
    from empire_platform.automations import DelegationState

    return DelegationState(uuid.UUID(delegation) if delegation else None, kept)


def test_delegations_decide_before_the_copies():
    active = str(uuid.uuid4())
    recorder = Recorder(_jwt(time.time() + 25 * 86400, active))
    apis, _ = _apis(recorder)
    targets = TARGETS[:2]
    now = time.time()

    def due(states):
        return hr.due_hosted(targets, apis, 10, now, False, states)

    current = {"goals-publisher": _state(active), "solo-web": _state(active)}
    assert due(current) == {}
    # The registry scopes changed (or the delegation is closing): provisioning renews it.
    assert due({**current, "solo-web": _state(active, kept=False)}) == {
        "solo-web": "delegation changes (scopes or expiry)"
    }
    # The deployed copy was minted from a delegation that is no longer the active one.
    other = str(uuid.uuid4())
    assert due({**current, "solo-web": _state(other)}) == {
        "solo-web": "deployed token is from another delegation"
    }
    assert due({"goals-publisher": _state(active)}) == {
        "solo-web": "not provisioned yet"
    }
    assert due({**current, "solo-web": _state(None)}) == {
        "solo-web": "not provisioned yet"
    }


def test_force_needs_no_delegations():
    recorder = Recorder(_jwt(time.time() + 25 * 86400))
    apis, _ = _apis(recorder)
    due = hr.due_hosted(TARGETS, apis, 10, time.time(), True, {})
    assert set(due.values()) == {"forced"}
    assert set(due) == {"goals-publisher", "solo-web", "owner-mcp"}


def test_expiring_railway_token_is_due():
    recorder = Recorder(_jwt(time.time() + 3 * 86400))
    apis, _ = _apis(recorder)
    due = hr.due_hosted(TARGETS[:1], apis, 10, time.time(), force=False)
    assert due == {"goals-publisher": "deployed token missing or expiring"}


def test_run_pushes_every_provider_and_never_prints_a_token(capsys):
    recorder = Recorder(None)
    apis, _ = _apis(recorder)
    token = _jwt(time.time() + 30 * 86400) + "SECRETPART"
    due = {"goals-publisher": "forced", "solo-web": "forced", "owner-mcp": "forced"}
    failures = hr.run(
        TARGETS, due, lambda names: dict.fromkeys(names, token), apis, False
    )
    assert failures == 0
    out = capsys.readouterr().out
    assert "SECRETPART" not in out
    sent = [(m, u) for m, u, _ in recorder.calls]
    assert any("variableUpsert" in b.get("query", "") for _, _, b in recorder.calls)
    assert any("/v10/projects/owner-web/env" in u for _, u in sent)
    assert any("/v13/deployments" in u for _, u in sent)
    assert any("/workers/scripts/solo-empire-mcp-remote/secrets" in u for _, u in sent)
    assert any(
        "/api/v3/secrets/raw/EMPIRE_AUTOMATION_TOKEN_OWNER_MCP" in u for _, u in sent
    )
    pushes = [json.loads(line) for line in out.splitlines() if '"push"' in line]
    assert len(pushes) == 4
    assert all(p["ok"] for p in pushes)


def test_dry_run_mints_nothing():
    recorder = Recorder(None)
    apis, _ = _apis(recorder)

    def mint(names):
        raise AssertionError("dry run must not mint")

    assert hr.run(TARGETS, {"solo-web": "forced"}, mint, apis, True) == 0


def test_missing_provider_credentials_count_as_failures(capsys):
    failures = hr.run(
        TARGETS[:1],
        {"goals-publisher": "forced"},
        lambda n: dict.fromkeys(n, "t.t.t"),
        hr.Apis(),
        False,
    )
    assert failures == 1
    assert '"ok": false' in capsys.readouterr().out


def test_main_requires_the_signing_key():
    with pytest.raises(SystemExit, match="EMPIRE_SIGNING_PRIVATE_KEY_PEM"):
        hr.main({})


def test_vercel_partial_failure_and_failed_build_are_failures(capsys):
    for field, value in (
        ("vercel_failed", [{"error": {"code": "x"}}]),
        ("vercel_state", "ERROR"),
    ):
        recorder = Recorder(None)
        setattr(recorder, field, value)
        apis, _ = _apis(recorder)
        failures = hr.run(
            TARGETS[1:2],
            {"solo-web": "forced"},
            lambda n: dict.fromkeys(n, "a.b.c"),
            apis,
            False,
        )
        assert failures == 1, field
    capsys.readouterr()


def test_provider_messages_never_reach_the_log(capsys):
    def leaky(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if "projects" in body["query"]:
            return httpx.Response(200, json=PROJECTS)
        echoed = body["variables"]["input"]["value"]
        return httpx.Response(
            200,
            json={
                "errors": [
                    {"message": f"bad value {echoed}", "extensions": {"code": "BAD"}}
                ]
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(leaky))
    apis = hr.Apis(railway=hr.RailwayApi(client, "r"))
    failures = hr.run(
        TARGETS[:1],
        {"goals-publisher": "forced"},
        lambda n: dict.fromkeys(n, "SECRET.JWT.VALUE"),
        apis,
        False,
    )
    out = capsys.readouterr().out
    assert failures == 1
    assert "SECRET" not in out
    assert "BAD" in out


def test_tokens_never_outlive_their_delegation():
    from datetime import UTC, datetime, timedelta

    from empire_platform.automations import token_ttl

    month = 30 * 86400
    assert token_ttl(month, None) == month
    soon = datetime.now(UTC) + timedelta(days=9)
    assert 8 * 86400 < token_ttl(month, soon) <= 9 * 86400
    assert token_ttl(month, datetime.now(UTC) + timedelta(days=90)) == month
    assert token_ttl(month, datetime.now(UTC) - timedelta(days=1)) == 60


def test_a_failed_infisical_login_fails_only_the_infisical_copies(capsys):
    def handler(request: httpx.Request) -> httpx.Response:
        if "universal-auth/login" in str(request.url):
            return httpx.Response(401, json={"message": "bad"})
        return Recorder(None)(request)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    apis = hr.build_apis(
        {
            "CLOUDFLARE_API_TOKEN": "c",
            "CLOUDFLARE_ACCOUNT_ID": "acct",
            "INFISICAL_CLIENT_ID": "id",
            "INFISICAL_CLIENT_SECRET": "secret",
            "INFISICAL_PROJECT_ID": "proj",
        },
        client,
    )
    assert apis.infisical is None
    assert apis.cloudflare is not None
    minted: list[list[str]] = []

    def mint(names):
        minted.append(names)
        return dict.fromkeys(names, "a.b.c")

    failures = hr.run(TARGETS[2:], {"owner-mcp": "forced"}, mint, apis, False)
    # owner-mcp has an Infisical copy: it is not re-minted (that would revoke the live token).
    assert minted == []
    assert failures == 2
    out = capsys.readouterr().out
    assert '"provider": "infisical"' in out
    assert "HTTP 401" in out


def test_an_access_token_skips_the_login():
    recorder = Recorder(None)
    client = httpx.Client(transport=httpx.MockTransport(recorder))
    apis = hr.build_apis({"INFISICAL_TOKEN": "t", "INFISICAL_PROJECT_ID": "p"}, client)
    assert apis.infisical is not None
    assert not any("universal-auth" in u for _, u, _ in recorder.calls)


def test_only_fully_deliverable_automations_are_minted():
    recorder = Recorder(_jwt(time.time()))
    client = httpx.Client(transport=httpx.MockTransport(recorder))
    apis = hr.build_apis({"RAILWAY_API_TOKEN": "r"}, client)
    minted: list[list[str]] = []

    def mint(names):
        minted.append(names)
        return dict.fromkeys(names, "a.b.c")

    due = {"goals-publisher": "forced", "solo-web": "forced"}
    failures = hr.run(TARGETS[:2], due, mint, apis, False)
    assert minted == [["goals-publisher"]]
    assert failures == 1


def test_preflight_drops_providers_whose_credentials_fail(capsys):
    recorder = Recorder(None)
    recorder.vercel_auth = False
    recorder.infisical_auth = False
    apis, _ = _apis(recorder)
    apis.infisical = hr.InfisicalApi(apis.railway.client, "expired", "proj", "dev")
    hr.preflight(apis, TARGETS)
    assert apis.vercel is None
    assert apis.infisical is None
    assert apis.railway is not None
    assert apis.cloudflare is not None
    minted: list[list[str]] = []

    def mint(names):
        minted.append(names)
        return dict.fromkeys(names, "a.b.c")

    due = {"goals-publisher": "forced", "solo-web": "forced", "owner-mcp": "forced"}
    failures = hr.run(TARGETS, due, mint, apis, False)
    assert minted == [["goals-publisher"]]
    assert failures == 3
    out = capsys.readouterr().out
    assert '"action": "preflight"' in out


def test_preflight_accepts_a_user_owned_cloudflare_token():
    recorder = Recorder(None)
    recorder.cloudflare_user_token = True
    apis, _ = _apis(recorder)
    hr.preflight(apis)
    assert apis.cloudflare is not None


def test_a_read_only_infisical_token_fails_preflight():
    recorder = Recorder(None)
    recorder.infisical_auth = False  # the canary write is refused, as for a Viewer
    apis, _ = _apis(recorder)
    hr.preflight(apis)
    assert apis.infisical is None


def test_a_dry_run_writes_nothing(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(hr, "preflight", lambda *a: calls.append("preflight"))
    monkeypatch.setattr(hr, "heartbeat", lambda *a: calls.append("heartbeat"))
    monkeypatch.setattr(hr, "load_hosted_targets", lambda: ([], 10))
    monkeypatch.setattr(hr, "load_delegations", lambda workspace: {})
    env = {
        "EMPIRE_SIGNING_PRIVATE_KEY_PEM": "k",
        "EMPIRE_ROTATE_DRY_RUN": "1",
        "MONITOR_URL": "https://monitor.example",
        "HEARTBEAT_TOKEN": "h",
    }
    assert hr.main(env) == 0
    assert calls == []


def test_vercel_preflight_reads_the_configured_projects():
    recorder = Recorder(None)
    apis, _ = _apis(recorder)
    hr.preflight(apis, TARGETS)
    assert apis.vercel is not None
    assert any("/v9/projects/owner-web" in u for _, u, _ in recorder.calls)
    assert not any(u.endswith("/v2/user") for _, u, _ in recorder.calls)


def test_contracts_are_found_where_the_image_puts_them(tmp_path, monkeypatch):
    import shutil
    from pathlib import Path

    from empire_platform import devdb

    image = tmp_path / "app"
    shutil.copytree(devdb.REPO_ROOT / "contracts", image / "contracts")
    monkeypatch.setattr(
        devdb, "REPO_ROOT", tmp_path / "site-packages"
    )  # as after pip install .
    monkeypatch.delenv("EMPIRE_CONTRACTS_DIR", raising=False)
    monkeypatch.chdir(image)
    assert devdb.contracts_dir().resolve() == (image / "contracts").resolve()
    monkeypatch.setenv("EMPIRE_CONTRACTS_DIR", str(image / "contracts"))
    assert devdb.contracts_dir() == image / "contracts"
    monkeypatch.delenv("EMPIRE_CONTRACTS_DIR")
    monkeypatch.chdir(tmp_path)
    if not Path("/app/contracts").is_dir():
        with pytest.raises(FileNotFoundError, match="EMPIRE_CONTRACTS_DIR"):
            devdb.contracts_dir()


def test_railway_projects_query_names_the_workspace():
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json=PROJECTS)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    hr.RailwayApi(client, "r").verify()
    hr.build_apis(
        {"RAILWAY_API_TOKEN": "r", "RAILWAY_WORKSPACE_ID": "ws-2"}, client
    ).railway.verify()
    assert "projects(workspaceId: $w)" in seen[0]["query"]
    assert seen[0]["variables"] == {"w": hr.RAILWAY_WORKSPACE_ID}
    assert seen[1]["variables"] == {"w": "ws-2"}


def test_one_refused_mint_does_not_stop_the_others(capsys):
    """SPEC-002: time-publisher can be due before `empire-cells grant --cell time`; the rest still rotate."""
    recorder = Recorder(_jwt(time.time()))
    client = httpx.Client(transport=httpx.MockTransport(recorder))
    apis = hr.build_apis({"RAILWAY_API_TOKEN": "r"}, client)
    targets = [
        TARGETS[0],
        hr.HostedTarget(
            "time-publisher",
            "railway",
            "TIME_PUBLISHER_TOKEN",
            "life-time-api",
            "time-api",
        ),
    ]

    def mint(names):
        if names == ["time-publisher"]:
            raise RuntimeError(
                "delegation scope graph.time:write exceeds the grantor's permissions"
            )
        return dict.fromkeys(names, "a.b.c")

    failures = hr.run(
        targets,
        {"goals-publisher": "forced", "time-publisher": "forced"},
        mint,
        apis,
        False,
    )
    assert failures == 1
    out = capsys.readouterr().out
    events = [json.loads(line) for line in out.splitlines()]
    pushes = {e["automation"]: e["ok"] for e in events if e["action"] == "push"}
    assert pushes == {"goals-publisher": True, "time-publisher": False}
    refused = [e for e in events if e["action"] == "mint" and e.get("ok") is False]
    assert [e["automation"] for e in refused] == ["time-publisher"]
