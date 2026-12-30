"""What the two token issuers put in a token: lifetime, who it speaks for, and nothing extra."""

from __future__ import annotations

import dataclasses
import uuid

import jwt
import pytest
from graph_world import ISSUER, gkeys  # noqa: F401  (fixture)

from empire_platform.devtoken import mint
from empire_platform.token_exchange import (
    MCP_SCOPES,
    ExchangeRefused,
    McpTokenMinter,
    TokenExchanger,
)


def claims_of(token: str) -> dict:
    return jwt.decode(token, options={"verify_signature": False})


@pytest.fixture
def exchanger(gkeys):
    signer, verifier = gkeys
    return TokenExchanger(signer, verifier, ISSUER)


def subject(signer: str, ttl: int = 3600, **extra) -> str:
    made = mint(
        signer,
        sub=uuid.uuid4(),
        ws=uuid.uuid4(),
        issuer=ISSUER,
        audience="empire-mcp",
        ttl=ttl,
    )
    if not extra:
        return made
    return jwt.encode({**claims_of(made), **extra}, signer, algorithm="RS256")


def test_an_exchanged_token_lives_five_minutes_and_never_outlives_its_subject(
    gkeys,
    exchanger,
):
    long = claims_of(exchanger.exchange(subject(gkeys[0]), "tasks-api"))
    assert long["exp"] - long["iat"] == 300
    short = subject(gkeys[0], ttl=60)
    assert (
        claims_of(exchanger.exchange(short, "tasks-api"))["exp"]
        == claims_of(short)["exp"]
    )


def test_an_exchanged_token_speaks_for_the_same_caller_and_adds_nothing(
    gkeys,
    exchanger,
):
    held = subject(gkeys[0])
    first = claims_of(exchanger.exchange(held, "graph-api"))
    second = claims_of(exchanger.exchange(held, "graph-api"))
    original = claims_of(held)
    assert (first["iss"], first["sub"], first["ws"]) == (
        ISSUER,
        original["sub"],
        original["ws"],
    )
    assert first["scope"] == "graph.query:read"
    assert first["jti"] != second["jti"]
    assert first["act"] == {"sub": original["sub"]}
    assert not {"del", "obo"} & set(first)


def test_a_scope_claim_on_the_subject_token_cannot_be_widened(
    gkeys,
    exchanger,
):
    narrow = subject(gkeys[0], scope="tasks.task:read")
    assert (
        claims_of(exchanger.exchange(narrow, "tasks-api"))["scope"] == "tasks.task:read"
    )
    with pytest.raises(ExchangeRefused):
        exchanger.exchange(narrow, "tasks-api", ("tasks.task:write",))


@pytest.mark.parametrize("ttl", [1, 120, 300])
def test_an_mcp_token_lives_exactly_as_long_as_asked(gkeys, ttl):
    signer, verifier = gkeys
    identity, workspace = uuid.uuid4(), uuid.uuid4()
    made = McpTokenMinter(signer, ttl=ttl).mint(
        "tasks-api", identity, workspace, "person@example.test"
    )
    claims = jwt.decode(
        made,
        verifier,
        algorithms=["RS256"],
        audience="tasks-api",
        issuer="empire-mcp",
        options={"verify_exp": False},
    )
    assert claims["exp"] - claims["iat"] == ttl
    assert (claims["sub"], claims["ws"]) == (str(identity), str(workspace))
    assert claims["act"] == {"sub": "person@example.test"}
    assert claims["scope"].split() == list(MCP_SCOPES)


@pytest.mark.parametrize("ttl", [-1, 0, 301, 3600])
def test_an_mcp_token_cannot_be_given_a_longer_life(gkeys, ttl):
    with pytest.raises(ValueError, match="ttl"):
        McpTokenMinter(gkeys[0], ttl=ttl)


def test_mcp_reaches_only_its_own_targets(gkeys):
    with pytest.raises(ExchangeRefused):
        McpTokenMinter(gkeys[0]).mint("finance-api", uuid.uuid4(), uuid.uuid4(), "x")


def test_the_issuers_do_not_print_their_key_and_cannot_be_changed(
    gkeys,
    exchanger,
):
    for issuer in (exchanger, McpTokenMinter(gkeys[0])):
        assert "BEGIN" not in repr(issuer)
        with pytest.raises(dataclasses.FrozenInstanceError):
            issuer.issuer = "elsewhere"  # type: ignore[misc]
