"""Provision automation identities and their delegations from the registry.

Each automation in contracts/automations/v1/automations.json becomes an
``automation`` identity in the workspace with a delegation from the
workspace owner carrying only the registry scopes. Provisioning is
idempotent: an unchanged, unexpired delegation is kept; a changed or
expiring one is replaced and the old one revoked.

    empire-automations keys --dir DIR
    empire-automations provision --workspace SLUG [--tokens DIR] [--key-dir DIR] [--issuer ISS] [--ttl-days N]
    empire-automations owner-token --workspace SLUG --name NAME --tokens DIR [--key-dir DIR] [--issuer ISS]
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

import psycopg
from psycopg.rows import DictRow, dict_row

from empire_platform.devdb import (
    AnyCluster,
    contracts_dir,
    default_cluster,
    write_private_file,
)

REGISTRY = contracts_dir() / "automations" / "v1" / "automations.json"
RENEW_BEFORE = timedelta(
    days=10
)  # = rotate_within_days: a due token always renews a closing delegation
OWNER_TOKEN_MAX_TTL = 3600  # an owner token has no delegation, so nothing can revoke it


@dataclass(frozen=True)
class Provisioned:
    automation: str
    identity: uuid.UUID
    delegation: uuid.UUID
    owner: uuid.UUID
    scopes: tuple[str, ...]
    renewed: bool
    expires_at: datetime | None = (
        None  # the delegation's expiry; a token must not outlive it
    )


def load_registry(path: Path = REGISTRY) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def extra_audiences(registry: dict | None = None) -> dict[str, tuple[str, ...]]:
    """automation -> its opt-in audiences (``extra_audiences``); only OPT_IN_AUDIENCES are allowed."""
    from empire_platform.devtoken import OPT_IN_AUDIENCES

    registry = registry or load_registry()
    extras: dict[str, tuple[str, ...]] = {}
    for automation in registry["automations"]:
        names = automation.get("extra_audiences", [])
        if (
            not isinstance(names, list)
            or any(n not in OPT_IN_AUDIENCES for n in names)
            or len(set(names)) != len(names)
        ):
            raise ValueError(f"invalid extra_audiences for {automation['id']}")
        if names:
            extras[automation["id"]] = tuple(names)
    return extras


def _grantor_refused(exc: psycopg.Error) -> bool:
    """The delegation trigger's refusal (0002): a scope the grantor does not hold."""
    message = exc.diag.message_primary or ""
    return message.startswith("delegation scope ") and message.endswith(
        "exceeds the grantor's permissions"
    )


def _active_delegation(
    conn: psycopg.Connection[DictRow], identity: uuid.UUID, owner: uuid.UUID
) -> DictRow | None:
    return conn.execute(
        "SELECT id, scopes::text[] AS scopes, expires_at FROM platform.delegations"
        " WHERE grantee_identity_id = %s AND grantor_identity_id = %s AND revoked_at IS NULL"
        " ORDER BY created_at DESC LIMIT 1",
        (identity, owner),
    ).fetchone()


def _kept(current: DictRow, scopes: tuple[str, ...], now: datetime) -> bool:
    """Provisioning keeps a delegation that has the registry scopes and is not about to expire."""
    return (
        tuple(sorted(current["scopes"])) == scopes
        and current["expires_at"] - now > RENEW_BEFORE
    )


@dataclass(frozen=True)
class DelegationState:
    """What provisioning would do with an automation's delegation, read without changing it."""

    delegation: uuid.UUID | None  # the active delegation, if any
    kept: bool  # provisioning keeps it, so a token minted from it stays valid


def delegation_states(
    cluster: AnyCluster, workspace_id: uuid.UUID, registry: dict | None = None
) -> dict[str, DelegationState]:
    """automation -> its delegation state (read-only). A deployed token whose ``del`` claim is
    not the active delegation, or whose delegation provisioning would renew, must be replaced."""
    registry = registry or load_registry()
    states: dict[str, DelegationState] = {}
    now = datetime.now(UTC)
    with cluster.connect("platform_api") as conn:
        conn.row_factory = dict_row
        conn.execute(
            "SELECT set_config('app.workspace_id', %s, true)", (str(workspace_id),)
        )
        row = conn.execute(
            "SELECT owner_identity_id FROM platform.workspaces WHERE id = %s",
            (workspace_id,),
        ).fetchone()
        if row is None:
            raise LookupError(f"unknown workspace {workspace_id}")
        owner = row["owner_identity_id"]
        for automation in registry["automations"]:
            subject = f"automation:{workspace_id}:{automation['id']}"
            identity = conn.execute(
                "SELECT id FROM platform.identities WHERE external_subject = %s",
                (subject,),
            ).fetchone()
            current = (
                _active_delegation(conn, identity["id"], owner) if identity else None
            )
            states[automation["id"]] = DelegationState(
                current["id"] if current else None,
                current is not None
                and _kept(current, tuple(sorted(automation["scopes"])), now),
            )
        conn.rollback()
    return states


def _provision_one(
    conn: psycopg.Connection[DictRow],
    workspace_id: uuid.UUID,
    owner: uuid.UUID,
    automation: dict,
    days: int,
) -> Provisioned:
    subject = f"automation:{workspace_id}:{automation['id']}"
    scopes = tuple(sorted(automation["scopes"]))
    row = conn.execute(
        "SELECT id FROM platform.identities WHERE external_subject = %s",
        (subject,),
    ).fetchone()
    if row is None:
        # A SELECT without FROM always yields one row.
        identity = cast(
            DictRow, conn.execute("SELECT platform.uuid_v7() AS id").fetchone()
        )["id"]
        conn.execute(
            "INSERT INTO platform.identities (id, kind, display_name, external_subject)"
            " VALUES (%s, 'automation', %s, %s)",
            (identity, automation["id"], subject),
        )
        conn.execute(
            "INSERT INTO platform.memberships (workspace_id, identity_id) VALUES (%s, %s)",
            (workspace_id, identity),
        )
    else:
        identity = row["id"]
    current = _active_delegation(conn, identity, owner)
    if current and _kept(current, scopes, datetime.now(UTC)):
        return Provisioned(
            automation["id"],
            identity,
            current["id"],
            owner,
            scopes,
            False,
            current["expires_at"],
        )
    conn.execute(
        "UPDATE platform.delegations SET revoked_at = now() WHERE grantee_identity_id = %s"
        " AND revoked_at IS NULL",
        (identity,),
    )
    # A SELECT without FROM always yields one row; so does INSERT ... RETURNING.
    delegation = cast(
        DictRow, conn.execute("SELECT platform.uuid_v7() AS id").fetchone()
    )["id"]
    expires_at = cast(
        DictRow,
        conn.execute(
            "INSERT INTO platform.delegations (id, workspace_id, grantor_identity_id, grantee_identity_id, scopes,"
            " expires_at) VALUES (%s, %s, %s, %s, %s::platform.permission[], now() + make_interval(days => %s))"
            " RETURNING expires_at",
            (delegation, workspace_id, owner, identity, list(scopes), days),
        ).fetchone(),
    )["expires_at"]
    return Provisioned(
        automation["id"],
        identity,
        delegation,
        owner,
        scopes,
        True,
        expires_at,
    )


def provision(
    cluster: AnyCluster,
    workspace_id: uuid.UUID,
    registry: dict | None = None,
    only: set[str] | None = None,
) -> list[Provisioned]:
    """Provision every registry automation, or just the ids in ``only``."""
    registry = registry or load_registry()
    days = int(registry["delegation_days"])
    if only is not None:
        unknown = only - {a["id"] for a in registry["automations"]}
        if unknown:
            raise KeyError(f"unknown automation(s): {', '.join(sorted(unknown))}")
    results: list[Provisioned] = []
    with cluster.connect("platform_api") as conn:
        conn.row_factory = dict_row
        conn.execute(
            "SELECT set_config('app.workspace_id', %s, true)", (str(workspace_id),)
        )
        # Precondition, not a SQL guarantee: callers pass a workspace they looked up.
        # An unknown id still fails here as before (TypeError on None).
        owner = cast(
            DictRow,
            conn.execute(
                "SELECT owner_identity_id FROM platform.workspaces WHERE id = %s",
                (workspace_id,),
            ).fetchone(),
        )["owner_identity_id"]
        for automation in registry["automations"]:
            if only is not None and automation["id"] not in only:
                continue
            try:
                with (
                    conn.transaction()
                ):  # a savepoint: a refused delegation undoes only this automation
                    result = _provision_one(conn, workspace_id, owner, automation, days)
            except psycopg.errors.InsufficientPrivilege as exc:
                # SPEC-002: a publisher the owner cannot grant yet (time-publisher before
                # `empire-cells grant --cell time`) is skipped in a full run; --only still fails,
                # and so does every other privilege error (a broken database grant is not skipped).
                if only is not None or not _grantor_refused(exc):
                    raise
                print(
                    f"{automation['id']:20} skipped  {exc.diag.message_primary}",
                    file=sys.stderr,
                )
                continue
            results.append(result)
        conn.commit()
    return results


def token_ttl(ttl: int, delegation_expires: datetime | None) -> int:
    """Never let a token outlive its delegation: a shorter token is rotated (and the
    delegation renewed) by the next run instead of failing once the delegation lapses."""
    if delegation_expires is None:
        return ttl
    remaining = round((delegation_expires - datetime.now(UTC)).total_seconds())
    return max(60, min(ttl, remaining))


def write_token(directory: Path, name: str, token: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = directory / f"{name}.jwt"
    write_private_file(path, token)
    return path


def _signing_key(key_dir: Path | None) -> str:
    from empire_platform.devtoken import key_pair

    if key_dir is None:
        return key_pair()[0]
    private = key_dir / "private.pem"
    if not private.is_file():
        raise SystemExit(
            f"no private key in {key_dir}; run: empire-automations keys --dir {key_dir}"
        )
    return private.read_text(encoding="utf-8")


def _add_key_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--key-dir",
        type=Path,
        help="directory with private.pem (default: the dev keys)",
    )
    parser.add_argument("--issuer", help="token issuer (default: the dev issuer)")


def main(argv: list[str] | None = None) -> int:
    from empire_platform.devtoken import (
        DEFAULT_AUDIENCES,
        ISSUER,
        generate_keys,
        mint,
    )

    parser = argparse.ArgumentParser(
        prog="empire-automations", description=__doc__.splitlines()[0]
    )
    sub = parser.add_subparsers(dest="command", required=True)
    keys = sub.add_parser("keys", help="generate a production RS256 key pair")
    keys.add_argument("--dir", type=Path, required=True)
    run = sub.add_parser("provision")
    run.add_argument("--workspace", required=True, help="workspace slug")
    run.add_argument(
        "--tokens", type=Path, help="write a token per automation into this directory"
    )
    run.add_argument(
        "--ttl-days", type=float, help="token lifetime in days (default: 1 hour)"
    )
    run.add_argument(
        "--only",
        action="append",
        metavar="AUTOMATION",
        help="provision and mint only this automation (repeatable); others are left untouched",
    )
    _add_key_options(run)
    owner = sub.add_parser(
        "owner-token",
        help="token for the workspace owner (no delegation), for the CLIs",
    )
    owner.add_argument("--workspace", required=True)
    owner.add_argument("--name", required=True)
    owner.add_argument("--tokens", type=Path, required=True)
    owner.add_argument(
        "--ttl-days",
        type=float,
        help="token lifetime in days (at most 1 hour = 0.0416)",
    )
    _add_key_options(owner)
    args = parser.parse_args(argv)

    if args.command == "keys":
        try:
            public = generate_keys(args.dir)
        except FileExistsError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        print(public)
        return 0

    ttl = int(args.ttl_days * 86400) if args.ttl_days else 3600
    if args.command == "owner-token" and ttl > OWNER_TOKEN_MAX_TTL:
        print(
            "owner-token is limited to 1 hour; the CLIs use the delegated owner-cli token from provision",
            file=sys.stderr,
        )
        return 2
    issuer = args.issuer or ISSUER
    cluster = default_cluster()
    with cluster.connect("postgres") as conn:
        found = conn.execute(
            "SELECT id, owner_identity_id FROM platform.workspaces WHERE slug = %s",
            (args.workspace,),
        ).fetchone()
    if not found:
        print(f"unknown workspace {args.workspace}", file=sys.stderr)
        return 2
    private_pem = _signing_key(args.key_dir)
    if args.command == "owner-token":
        write_token(
            args.tokens,
            args.name,
            mint(private_pem, sub=found[1], ws=found[0], ttl=ttl, issuer=issuer),
        )
        print(f"{args.name:20} owner token written")
        return 0
    try:
        results = provision(
            cluster, found[0], only=set(args.only) if args.only else None
        )
    except KeyError as exc:
        print(exc.args[0], file=sys.stderr)
        return 2
    if args.tokens:
        extras = extra_audiences()
        for item in results:
            write_token(
                args.tokens,
                item.automation,
                mint(
                    private_pem,
                    sub=item.identity,
                    ws=found[0],
                    delegation=item.delegation,
                    obo=item.owner,
                    ttl=token_ttl(ttl, item.expires_at),
                    issuer=issuer,
                    audience=(*DEFAULT_AUDIENCES, *extras.get(item.automation, ())),
                ),
            )
    for item in results:
        print(
            f"{item.automation:20} {'renewed' if item.renewed else 'kept':8} {', '.join(item.scopes)}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
