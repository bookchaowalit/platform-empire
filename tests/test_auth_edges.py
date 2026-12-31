"""The token checks of the Tasks API that mutation testing showed unchecked."""

from __future__ import annotations

import time
import uuid

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from tasks_api.auth import AUDIENCE, TokenVerifier, Unauthenticated

MAIN, MCP, IDENTITY = "https://main.test", "https://mcp.test", "https://identity.test"
DAY = 86400


def _pair() -> tuple[str, str]:
    made = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    signing = made.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    checking = made.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return signing.decode(), checking.decode()


@pytest.fixture(scope="module")
def keys() -> dict[str, tuple[str, str]]:
    return {name: _pair() for name in ("main", "old", "older", "mcp", "identity")}


def token(signing: str, issuer: str, life: int = 60, **claims) -> str:
    now = int(time.time())
    body = {
        "iss": issuer,
        "aud": AUDIENCE,
        "iat": now,
        "exp": now + life,
        "sub": str(uuid.uuid4()),
        "ws": str(uuid.uuid4()),
        "jti": str(uuid.uuid4()),
        **claims,
    }
    return "Bearer " + jwt.encode(body, signing, algorithm="RS256")


def verifier(keys, **settings) -> TokenVerifier:
    return TokenVerifier(
        keys["main"][1],
        MAIN,
        mcp_issuer=MCP,
        mcp_public_key_pem=keys["mcp"][1],
        identity_issuer=IDENTITY,
        identity_public_key_pem=keys["identity"][1],
        **settings,
    )


@pytest.mark.parametrize(
    "settings",
    [
        {"max_lifetime": 0},
        {"max_lifetime": 30 * DAY + 1},
        {"mcp_issuer": MCP},
        {"mcp_public_key_pem": "k"},
        {"mcp_issuer": MAIN, "mcp_public_key_pem": "k"},
        {"identity_issuer": IDENTITY},
        {"identity_public_key_pem": "k"},
        {"identity_issuer": MAIN, "identity_public_key_pem": "k"},
        {
            "mcp_issuer": MCP,
            "mcp_public_key_pem": "k",
            "identity_issuer": MCP,
            "identity_public_key_pem": "k",
        },
    ],
)
def test_unsafe_settings_do_not_start(settings):
    with pytest.raises(ValueError, match="must"):
        TokenVerifier("k", MAIN, **settings)


def test_the_widest_and_narrowest_lifetimes_start():
    assert TokenVerifier("k", MAIN, max_lifetime=1).max_lifetime == 1
    assert TokenVerifier("k", MAIN, max_lifetime=30 * DAY).max_lifetime == 30 * DAY


def test_every_rollover_key_verifies_and_no_other(keys):
    check = verifier(keys, extra_public_key_pems=(keys["old"][1], keys["older"][1]))
    for name in ("main", "old", "older"):
        assert check.verify(token(keys[name][0], MAIN), None).channel == "api"
    with pytest.raises(Unauthenticated, match="invalid token"):
        check.verify(token(keys["mcp"][0], MAIN), None)


def test_only_a_delegated_token_may_live_longer_than_an_hour(keys):
    check = verifier(keys, max_lifetime=30 * DAY)
    delegated = {"del": str(uuid.uuid4()), "obo": str(uuid.uuid4())}
    signing = keys["main"][0]
    assert check.verify(token(signing, MAIN, 3600), None)
    assert check.verify(token(signing, MAIN, 30 * DAY, **delegated), None).delegation
    for life, claims in ((3601, {}), (30 * DAY + 1, delegated)):
        with pytest.raises(Unauthenticated, match="lifetime"):
            check.verify(token(signing, MAIN, life, **claims), None)
    for half in ({"del": str(uuid.uuid4())}, {"obo": str(uuid.uuid4())}):
        with pytest.raises(Unauthenticated, match="together"):
            check.verify(token(signing, MAIN, **half), None)


def test_the_other_issuers_have_their_own_lifetime_limits(keys):
    check = verifier(keys)
    person = keys["identity"][0]
    assert check.verify(token(person, IDENTITY, 3600), "api").delegation is None
    with pytest.raises(Unauthenticated, match="lifetime"):
        check.verify(token(person, IDENTITY, 3601), "api")
    agent = {"scope": "tasks.task:read", "act": {"sub": "clerk:made-up"}}
    call = keys["mcp"][0]
    assert check.verify(token(call, MCP, 300, **agent), None).channel == "mcp"
    with pytest.raises(Unauthenticated, match="lifetime"):
        check.verify(token(call, MCP, 301, **agent), None)
    for channel in ("api", "cli", "zzz"):
        with pytest.raises(Unauthenticated, match="mcp channel only"):
            check.verify(token(call, MCP, 60, **agent), channel)
    for who in ("", 7):
        bad = token(call, MCP, 60, scope="tasks.task:read", act={"sub": who})
        with pytest.raises(Unauthenticated, match="external actor"):
            check.verify(bad, None)


def test_a_key_signs_only_for_its_own_issuer(keys):
    check = verifier(keys)
    for signing, claimed in (
        (keys["mcp"][0], MAIN),
        (keys["identity"][0], MAIN),
        (keys["main"][0], IDENTITY),
        (keys["main"][0], "https://else.test"),
    ):
        with pytest.raises(Unauthenticated):
            check.verify(token(signing, claimed), None)
    for header in ("Bearer not-a-token", "Basic x", "", None):
        with pytest.raises(Unauthenticated):
            check.verify(header, None)
