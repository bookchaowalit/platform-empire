"""FL-003: ``empire-dev-token`` mints a development token on a local machine.

All identities here are random UUIDs made for the test; the key pair lives in a temporary folder.
"""

from __future__ import annotations

import os
import stat
import uuid

import jwt
import pytest
from tasks_api.app import DEV_ISSUER, server_config
from tasks_api.auth import TokenVerifier, Unauthenticated

from empire_platform import devtoken

SUB, WS = uuid.uuid4(), uuid.uuid4()


@pytest.fixture
def keydir(tmp_path, monkeypatch):
    """The folder the command keeps its keys in, moved out of the repository."""
    folder = tmp_path / "dev-keys"
    real = devtoken.key_pair
    monkeypatch.setattr(devtoken, "key_pair", lambda: real(folder))
    return folder


def run(capsys, *args: str) -> str:
    assert devtoken.main([*args]) == 0
    out = capsys.readouterr().out
    assert out.count("\n") == 1  # one line: the token, nothing else
    return out.strip()


def verify(keydir, token: str, **kwargs):
    public = (keydir / "public.pem").read_text(encoding="utf-8")
    return TokenVerifier(public, devtoken.ISSUER, **kwargs).verify(
        f"Bearer {token}", "cli"
    )


def claims(keydir, token: str, audience: str = "tasks-api") -> dict:
    public = (keydir / "public.pem").read_text(encoding="utf-8")
    return jwt.decode(
        token, public, algorithms=["RS256"], audience=audience, issuer=devtoken.ISSUER
    )


def test_prints_one_token_for_the_given_identity_and_workspace(capsys, keydir):
    token = run(capsys, "--sub", str(SUB), "--ws", str(WS))
    body = claims(keydir, token)
    assert (body["sub"], body["ws"], body["iss"]) == (
        str(SUB),
        str(WS),
        "empire-platform-dev",
    )
    assert not {"del", "obo", "act"} & set(body)
    principal = verify(keydir, token)
    assert (principal.actor, principal.workspace, principal.delegation) == (
        SUB,
        WS,
        None,
    )
    assert principal.initiated_by == SUB


def test_lives_ten_minutes_unless_told_otherwise(capsys, keydir):
    body = claims(keydir, run(capsys, "--sub", str(SUB), "--ws", str(WS)))
    assert body["exp"] - body["iat"] == 600
    body = claims(
        keydir, run(capsys, "--sub", str(SUB), "--ws", str(WS), "--ttl", "90")
    )
    assert body["exp"] - body["iat"] == 90


def test_every_token_has_its_own_id(capsys, keydir):
    ids = {
        claims(keydir, run(capsys, "--sub", str(SUB), "--ws", str(WS)))["jti"]
        for _ in range(3)
    }
    assert len(ids) == 3


def test_carries_delegation_on_behalf_of_and_the_initiator(capsys, keydir):
    delegation, obo, act = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    token = run(
        capsys,
        "--sub",
        str(SUB),
        "--ws",
        str(WS),
        "--del",
        str(delegation),
        "--obo",
        str(obo),
        "--act",
        str(act),
    )
    body = claims(keydir, token)
    assert (body["del"], body["obo"], body["act"]) == (
        str(delegation),
        str(obo),
        {"sub": str(act)},
    )
    principal = verify(keydir, token)
    assert (principal.delegation, principal.on_behalf_of, principal.initiated_by) == (
        delegation,
        obo,
        act,
    )


def test_the_api_refuses_a_delegation_without_obo_and_the_other_way_round(
    capsys, keydir
):
    only_del = run(
        capsys, "--sub", str(SUB), "--ws", str(WS), "--del", str(uuid.uuid4())
    )
    only_obo = run(
        capsys, "--sub", str(SUB), "--ws", str(WS), "--obo", str(uuid.uuid4())
    )
    for token in (only_del, only_obo):
        with pytest.raises(
            Unauthenticated, match="delegation and obo must be given together"
        ):
            verify(keydir, token)


def test_the_command_has_no_ceiling_but_the_api_refuses_a_long_token_without_delegation(
    capsys, keydir
):
    long_token = run(capsys, "--sub", str(SUB), "--ws", str(WS), "--ttl", "7200")
    assert claims(keydir, long_token)["exp"] - claims(keydir, long_token)["iat"] == 7200
    with pytest.raises(Unauthenticated, match="token lifetime too long"):
        verify(keydir, long_token, max_lifetime=86400)
    # An hour is the most a token without delegation may live; one second more is refused.
    assert (
        verify(
            keydir, run(capsys, "--sub", str(SUB), "--ws", str(WS), "--ttl", "3600")
        ).actor
        == SUB
    )
    with pytest.raises(Unauthenticated, match="token lifetime too long"):
        verify(keydir, run(capsys, "--sub", str(SUB), "--ws", str(WS), "--ttl", "3601"))


def test_a_delegated_token_may_outlive_an_hour_only_where_the_api_allows_it(
    capsys, keydir
):
    token = run(
        capsys,
        "--sub",
        str(SUB),
        "--ws",
        str(WS),
        "--ttl",
        "7200",
        "--del",
        str(uuid.uuid4()),
        "--obo",
        str(uuid.uuid4()),
    )
    with pytest.raises(Unauthenticated, match="token lifetime too long"):
        verify(keydir, token)  # the default limit is an hour
    assert verify(keydir, token, max_lifetime=86400).actor == SUB


def test_an_expired_ttl_is_refused_by_the_api(capsys, keydir):
    token = run(capsys, "--sub", str(SUB), "--ws", str(WS), "--ttl", "-5")
    with pytest.raises(Unauthenticated):
        verify(keydir, token)


@pytest.mark.parametrize(
    "args",
    [
        ["--ws", str(WS)],
        ["--sub", str(SUB)],
        [],
        ["--sub", "not-a-uuid", "--ws", str(WS)],
        ["--sub", str(SUB), "--ws", str(WS), "--ttl", "ten"],
        ["--sub", str(SUB), "--ws", str(WS), "--del", "x"],
    ],
)
def test_stops_without_a_sub_or_ws_or_with_a_value_it_cannot_read(args, capsys, keydir):
    with pytest.raises(SystemExit) as stopped:
        devtoken.main(args)
    assert stopped.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""  # no token on screen
    assert not keydir.exists()  # and no key made for a command that did nothing


def test_the_first_run_makes_a_key_pair_only_the_owner_can_read_and_later_runs_reuse_it(
    capsys, keydir
):
    run(capsys, "--sub", str(SUB), "--ws", str(WS))
    assert stat.S_IMODE(keydir.stat().st_mode) == 0o700
    assert stat.S_IMODE((keydir / "private.pem").stat().st_mode) == 0o600
    first = (keydir / "private.pem").read_bytes()
    token_one = run(capsys, "--sub", str(SUB), "--ws", str(WS))
    token_two = run(capsys, "--sub", str(SUB), "--ws", str(WS))
    assert (keydir / "private.pem").read_bytes() == first
    claims(keydir, token_one)
    claims(keydir, token_two)


def test_the_private_key_is_never_readable_by_others_not_even_while_it_is_being_made(
    tmp_path, monkeypatch
):
    """A key written with the default mode and fixed afterwards is open for a moment (or for good if
    the fix never runs). Hardening afterwards is removed here, so only the way it is created counts."""
    monkeypatch.setattr("pathlib.Path.chmod", lambda self, mode, **kw: None)
    old = os.umask(0o022)
    try:
        devtoken.key_pair(tmp_path / "keys")
    finally:
        os.umask(old)
    assert stat.S_IMODE((tmp_path / "keys" / "private.pem").stat().st_mode) == 0o600


def test_no_key_is_printed_or_put_in_the_token(capsys, keydir):
    token = run(capsys, "--sub", str(SUB), "--ws", str(WS))
    private = (keydir / "private.pem").read_text(encoding="utf-8")
    assert "PRIVATE" not in token
    assert private.splitlines()[1] not in token
    assert capsys.readouterr().err == ""


def test_every_cell_api_is_an_audience_but_not_the_crm_instances(capsys, keydir):
    body = claims(keydir, run(capsys, "--sub", str(SUB), "--ws", str(WS)))
    audiences = body["aud"]
    assert len(audiences) == len(set(audiences))
    assert {"tasks-api", "graph-api", "platform-api", "decisions-api"} <= set(audiences)
    assert not set(devtoken.OPT_IN_AUDIENCES) & set(audiences)
    # The audience check still holds for a service that is not named.
    with pytest.raises(jwt.InvalidAudienceError):
        claims(
            keydir, run(capsys, "--sub", str(SUB), "--ws", str(WS)), audience="crm-api"
        )


def test_a_hosted_service_does_not_accept_this_issuer_or_this_key(
    capsys, keydir, tmp_path
):
    run(capsys, "--sub", str(SUB), "--ws", str(WS))
    public = (keydir / "public.pem").read_text(encoding="utf-8")
    hosted = {"EMPIRE_DB_MODE": "hosted"}
    with pytest.raises(SystemExit, match="non-dev"):
        server_config({**hosted, "TASKS_API_JWT_PUBLIC_KEY_PEM": public})
    with pytest.raises(SystemExit, match="non-dev"):
        server_config(
            {
                **hosted,
                "TASKS_API_JWT_ISSUER": DEV_ISSUER,
                "TASKS_API_JWT_PUBLIC_KEY_PEM": public,
            }
        )
    assert devtoken.ISSUER == DEV_ISSUER


def test_mint_can_name_one_audience(keydir):
    private, _ = (
        devtoken.key_pair()
    )  # the fixture keeps the keys in the temporary folder
    token = devtoken.mint(private, sub=SUB, ws=WS, audience="graph-api")
    assert claims(keydir, token, audience="graph-api")["aud"] == "graph-api"
