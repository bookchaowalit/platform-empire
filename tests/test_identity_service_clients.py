"""Migration 0014: platform.identity_service_clients, read by identity_api (enabled rows only)."""

from __future__ import annotations

import json

import psycopg
import pytest
from psycopg.types.json import Jsonb


@pytest.fixture
def rows(cluster):
    with cluster.connect("empire_migrator") as conn:
        conn.execute("DELETE FROM platform.identity_service_clients")
        conn.execute(
            "INSERT INTO platform.identity_service_clients (client_id, entry, enabled) VALUES"
            " ('owner-mcp', %s, true), ('old-client', %s, false)",
            (Jsonb({"scopes": ["a.b:read"]}), Jsonb({"scopes": []})),
        )
        conn.commit()
    yield
    with cluster.connect("empire_migrator") as conn:
        conn.execute("DELETE FROM platform.identity_service_clients")
        conn.commit()


def test_identity_api_reads_only_enabled_rows(cluster, rows):
    with cluster.connect("identity_api") as conn:
        found = conn.execute(
            "SELECT client_id, entry FROM platform.identity_service_clients WHERE enabled"
            " ORDER BY client_id"
        ).fetchall()
        # The query identity runs, and without the filter: RLS still hides the disabled row.
        everything = conn.execute(
            "SELECT client_id FROM platform.identity_service_clients"
        ).fetchall()
        conn.rollback()
    assert found == [("owner-mcp", {"scopes": ["a.b:read"]})]
    assert everything == [("owner-mcp",)]


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO platform.identity_service_clients (client_id, entry) VALUES ('x-client', '{}')",
        "UPDATE platform.identity_service_clients SET enabled = true",
        "DELETE FROM platform.identity_service_clients",
        "SELECT created_at FROM platform.identity_service_clients",
    ],
)
def test_identity_api_cannot_write_or_read_other_columns(cluster, rows, statement):
    with (
        cluster.connect("identity_api") as conn,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        conn.execute(statement)


@pytest.mark.parametrize("role", ["tasks_api", "platform_api"])
def test_other_service_roles_cannot_read_the_registry(cluster, rows, role):
    with (
        cluster.connect(role) as conn,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        conn.execute("SELECT client_id FROM platform.identity_service_clients")


@pytest.mark.parametrize(
    ("client_id", "entry"),
    [
        ("Bad_Id", {}),
        ("ok-client", []),
        ("ok-client", {"pad": "x" * 70000}),
    ],
)
def test_bad_rows_are_refused(cluster, rows, client_id, entry):
    with (
        cluster.connect("empire_migrator") as conn,
        pytest.raises(psycopg.errors.CheckViolation),
    ):
        conn.execute(
            "INSERT INTO platform.identity_service_clients (client_id, entry) VALUES (%s, %s::jsonb)",
            (client_id, json.dumps(entry)),
        )


def test_identity_reads_a_wide_client_from_the_table(cluster, rows):
    """End to end with platform-identity installed: a 180-scope client the environment could not hold."""
    registry_module = pytest.importorskip("platform_identity.client_registry")
    import uuid
    from contextlib import contextmanager

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    public = (
        rsa.generate_private_key(public_exponent=65537, key_size=2048)
        .public_key()
        .public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
        .decode()
    )
    entry = {
        "subject": str(uuid.uuid4()),
        "workspace": str(uuid.uuid4()),
        "audiences": ["tasks-api"],
        "scopes": [f"tasks.item{i}:read" for i in range(180)],
        "public_key_pem": public,
    }
    with cluster.connect("empire_migrator") as conn:
        conn.execute("DELETE FROM platform.identity_service_clients")
        conn.execute(
            "INSERT INTO platform.identity_service_clients (client_id, entry) VALUES ('owner-mcp', %s)",
            (Jsonb(entry),),
        )
        conn.commit()

    class Pool:
        @contextmanager
        def connection(self):
            with cluster.connect("identity_api") as conn:
                yield conn

    registry = registry_module.ClientRegistry(
        {}, registry_module.pool_loader(Pool()), lambda client: None
    )
    assert registry.refresh()
    assert len(registry["owner-mcp"].scopes) == 180
