# empire-platform

Identity, workspace, authorization, workflow, and graph foundation for the
Solo Empire domain cells. Architecture and decisions live in the sibling
`architecture-docs` checkout (or `SOLO_ARCHITECTURE_ROOT`):

- ADR: `docs/superpowers/specs/2026-10-09-platform-foundation-identity-workflow-design.md`
- Domain Cells + Empire Graph: `docs/superpowers/specs/2026-10-09-domain-cells-empire-graph-design.md`
- Phase 1 plan: `docs/superpowers/plans/2026-10-09-platform-foundation-phase-1.md`

Status: production cutover to Neon/Railway and retirement of the SQLite task
backend were recorded on 2026-10-09. The platform includes shared authorization,
the Tasks API, transactional outbox/publisher, Empire Graph and MCP adapter.
Development and tests use disposable local PostgreSQL with synthetic data.
See [recovery](docs/runbooks/recovery.md) for the executable local restore drill
and the separate hosted recovery procedure; hosted restore readiness still
requires its own evidence.

## Local development

PostgreSQL comes from the `pgserver` wheel (16.x) unless `EMPIRE_PG_BIN` points
at other binaries. The cluster lives in `.runtime/pgdata` and listens only on a
Unix socket.

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -e ".[dev]"
.venv/bin/empire-db start      # init, start, bootstrap roles, apply migrations
.venv/bin/empire-db psql       # connect as platform_api
.venv/bin/empire-db stop
.venv/bin/python -m pytest     # each run uses its own throwaway cluster
.venv/bin/empire-contracts --check
.venv/bin/tasks-api            # http://127.0.0.1:3601, tokens from empire-dev-token
```

Run the optional TaskStore HTTP contract tests with a local `platform-ops-cli` checkout.

```bash
SOLO_OPS_ROOT=/path/to/platform-ops-cli .venv/bin/python -m pytest -q tests/test_task_store_contract.py
```

### Deeper tests

Property (Hypothesis, derandomized), fault and upgrade tests run with the other tests
(`tests/test_properties.py`, `test_faults.py`, `test_upgrade.py`). Two more are run by hand:

```bash
.venv/bin/python scripts/load_tasks_api.py   # 2 minutes of load on a throwaway database; fails past its limits
python3 scripts/mutation.py                  # mutation testing of the money and token code
```

### When the Tasks API answers 503

`{"detail": {"error": "unavailable"}}` means the database could not be reached or refused. On a
write the change **may or may not have been saved**, because a connection can be lost after the
commit; the answer says so. Send a create again with the same `Idempotency-Key`: it returns the
task that was saved (200) or makes it once (201). Without a key, read before sending again.

### Tasks API probes

`GET /health` reports process liveness. `GET /readyz` reports whether the Tasks
database accepts a connection as `tasks_api` and can prepare the task read
projection with that role's grants. The probe validates the projection with
`LIMIT 0` in a read-only transaction outside workspace context. The
server uses a five-second connection timeout per host, a one-second statement
timeout, and a seven-second response deadline. Concurrent callers share one
database probe per process, with results reused for one second. An exclusive
schema lock that exceeds the statement timeout makes readiness fail until the
lock clears. A ready response is HTTP 200 with
`{"status":"ready"}`. An unavailable database, role, or schema produces HTTP
503 with `{"status":"unavailable"}`. Both readiness responses use `no-store`.

Use a staging database with the deployment's runtime role to verify the
probe during cold start and schema changes before switching the Railway
deployment check to `/readyz`. Use a separate authenticated smoke to verify
authorization and a separate heartbeat to monitor the publisher.

### Decision queue

`GET /v1/decision-queue` (permission `tasks.task:read`) lists in one place what waits for a
person, read from the existing rows: role suggestions to review (`role-review`) and tasks with
status `blocked` (`blocked-task`). Each item has a stable `id` (`<kind>:<row id>`), the linked
task, `requested_action`, `status` (`pending` or `decided`), `reason` and `evidence_ref`.
Filters: `status` (`pending` by default; `decided` or `all` for the history of role reviews),
`kind`, `task` (number), `include_archived`, `offset`, `limit`. It is read only: it grants
nothing and performs none of the requested actions. Every role review decision stays in the
history as its own item (`role-review:<suggestion id>@<event id>`), also after the suggestion is
reopened or withdrawn, and after its task is deleted. An item shows its task as it is now, or as
it last was when the task is deleted. A review decided before these events were written is
`role-review:<suggestion id>@0`; it gets its event when its suggestion next changes or goes and
keeps that identifier. A blocked task keeps no history here; it leaves the queue when its status
changes.

### Reading tasks by number

All three need only `tasks.task:read` and stay inside the token's workspace.

- `GET /v1/tasks/number/{number}`: one task by its number (`/v1/tasks/{uuid}` is unchanged).
- `GET /v1/tasks/lookup?numbers=721&numbers=722`: up to 100 numbers. Each one is `found` or
  `not_found` (a number of another workspace is `not_found` too), with the task, what it waits for
  (`dependencies`, `blocked_by`), `blocked_reasons` and its links. A dependency of any type blocks
  until it is done or cancelled, as in the agent queue. At most 50 dependencies (unfinished first)
  and 50 links a task; `dependencies_truncated` and `links_truncated` say when there are more. It
  says nothing about a running agent or host, because that is not stored here.
- `GET /v1/tasks`: `limit` is at most 200. While `next_cursor` is not null, send it as `after`, or
  as `before` with `order=-number` (newest first).

There is no migration: to roll back, revert the commit or redeploy the version before.

## Recurring tasks

`empire-recurring [--dry-run] [--until YYYY-MM-DD]` (`src/empire_platform/recurring.py`)
generates the due instances of recurring tasks. It runs as the `recurring-gen`
Railway cron service (`15 17 * * *` UTC, i.e. 00:15 Asia/Bangkok, the schedule of
the retired local "Generate Recurring" job) and calls the Tasks API over HTTPS
with the `recurring-gen` automation token: it lists tasks, then
`POST /v1/tasks/{id}/occurrences/generate` per recurring parent, which is
idempotent (unique parent and occurrence), so re-runs create nothing twice.
Zero recurring tasks is a successful no-op; one failing parent is logged and
skipped (exit 1 at the end). Variables (Railway only): `EMPIRE_SERVICE=recurring`,
`EMPIRE_TASKS_API_URL`, `RECURRING_GEN_TOKEN`. Deploy: a merge to `main` (CD, see
[Token rotation](#token-rotation)); check:
`railway run --service recurring-gen -- empire-recurring --dry-run`.

Railway variables for `tasks-api`, `tasks-publisher` and `recurring-gen` also include
`SENTRY_DSN` (error reporting; unset = off, see `src/empire_platform/_sentry.py`) and
`SENTRY_ENVIRONMENT`.

## Backlog sync

`empire-backlog-sync [--dry-run] [--sources github,sentry,files]`
(`src/empire_platform/backlog_sync.py`) feeds the single backlog (owner decision D2,
2026-10-23): GitHub issues labelled `autopilot` or `backlog`, unresolved error/fatal
Sentry issues in `personal-yu0`, and the action rows of decided outcome reviews and of
incident reviews become one task each through
`PUT /v1/tasks/external/<source>/<key>` (keys and labels from architecture-docs
`docs/lifecycle/OUTCOME-REVIEW-TO-BACKLOG.md`). It reads each task first and writes
only sync-owned fields that differ (title, link, labels, project, GitHub state), so a
re-run writes nothing; priority and due date are set only on create. It runs as the
`backlog-sync` automation (`tasks.task:read`, `tasks.task:write`,
`tasks.archive:write`, `notifications.notification:write`). When `EMPIRE_NOTIFICATIONS_API` is set,
each Sentry issue first seen in the last 3 days is queued once as an owner notification (Telegram;
permanent dedupe key, so a failed run retries and overlapping runs never repeat it; at most 10 per run):
title and link only, never the exception message. GitHub reads use a read-only PAT (`BACKLOG_SYNC_GITHUB_TOKEN(S)`) or,
when `GITHUB_APP_ID` and `GITHUB_APP_PRIVATE_KEY` are set, a GitHub App installation token per
owner down-scoped to `issues`, `contents` and `metadata` read (`src/empire_platform/github_app.py`).
Host, schedule and setup: [runbook](docs/runbooks/backlog-sync.md)
and architecture-docs ADR-0006.

## Linear mirror

`empire-linear-mirror intake|mirror [--apply]` (`src/empire_platform/linear_mirror.py`): the Tasks
API owns every task and Linear only shows a copy. Run by hand, a dry run without `--apply`.
Setup, drift and undo: [runbook](docs/runbooks/linear-mirror.md).

## Stripe reconcile

`empire-stripe-reconcile [--dry-run]` (`src/empire_platform/stripe_reconcile.py`) finishes the
Order-to-Cash trail after the crm-api Stripe webhook (EOS gap G2): it writes the Stripe fee and
net onto each webhook revenue row in the crm-income ledger, and turns each paid Stripe payout into
a transfer and a fee transaction plus one reconciliation (`source_ref` = payout id), marking the
ledger rows `cash_reconciled`. It runs daily as the `stripe-reconciler` automation
(`finance-accounts`, `transactions`, `reconciliations` read/write). Host, variables and setup:
[runbook](docs/runbooks/stripe-reconcile.md).

## Layout

| Path | Contents |
|---|---|
| `db/bootstrap/roles.sql` | cluster roles: `empire_migrator` (owns schemas, runs migrations) and `platform_api` (runtime, no BYPASSRLS, owns nothing) |
| `services/platform/migrations/` | `platform` schema: identities, workspaces, memberships, roles, policies, delegations, approvals, executions, audit events, RLS, and grants |
| `src/empire_platform/devdb.py` | local cluster control and the checksum-verified migration runner |
| `services/platform/migrations/0003_*` | `platform.authorize` policy decision point, decision log, and SECURITY DEFINER entry points for domain services |
| `contracts/authz/v1/` | language-neutral authorization request/decision schemas and conformance cases |
| `packages/authz/` | Python client (`authorize`, `enforce`) for the decision point |
| `services/tasks/migrations/` | `tasks` schema with forced RLS, URN links, and the transactional outbox |
| `services/tasks/tasks_api/` | Tasks API (`tasks.v1`); contract in `contracts/tasks/v1/` |
| `services/tasks/tasks_api/catalog.py`, `services/graph/migrations/2006_catalog.sql` | SPEC-002 catalog: `/v1/catalog/*` routes for shared life domains, values and metric definitions, served by `graph.catalog_*` SECURITY DEFINER functions; part of the `tasks.v1` contract |
| `services/tasks/tasks_api/publisher.py` | outbox publisher (`tasks_publisher` role): oldest first, retry with backoff, at least once |
| `services/graph/` | graph schema (nodes, aliases, edges, relation types, consents, inbox), event consumer, and the read API |
| `services/mcp/empire_mcp/` | MCP tools `tasks.*`, `catalog.*` (read only) and `graph.*` that call the APIs with the caller's token and reject unknown arguments; `hosted.py` serves them over Streamable HTTP behind Clerk OAuth with a subject allowlist (`docs/runbooks/remote-mcp.md`) |
| `docs/runbooks/recovery.md`, `tests/test_recovery_rehearsal.py` | isolated PostgreSQL recovery, synthetic dump/restore acceptance and hosted recovery gates |
| `docs/runbooks/mcp-tool-refresh.md` | a chat client still shows old `empire-mcp` tools: find the stale step, refresh it, check it, roll back |
| `docs/runbooks/database-hours.md` | the free database is running out of compute hours: find what keeps it awake, bring the use down, what to do when it has stopped |
| `docs/runbooks/database-standby.md` | a second database: keep a checked copy, switch to it and back |
| `docs/runbooks/tasks-cutover-and-rollback.md` | historical SQLite cutover/retirement and runtime configuration guidance |
| `tests/` | isolation, RLS bypass, delegation, authorization conformance and TOCTOU, API, contract, writer parity, graph, MCP and recovery tests |

## Security model

- Every `platform` table has RLS enabled and forced. Rows are visible only when
  `app.workspace_id` (set with `SET LOCAL` from a verified token) matches.
  Without it, nothing is visible.
- `platform_api` cannot disable or alter RLS, assume the owner role, create
  objects, or change `audit_events`, which is also append-only for its owner.
- Agents hold no direct permissions. They act through a delegation whose scopes
  must be a subset of the grantor's permissions when created and are checked
  against the grantor's live permissions on every use.
- Acting on behalf of another identity requires a live delegation from that
  identity.
- Application code still authorizes every request; RLS is the second line of
  defence.

## Authorization

`platform.authorize(actor, workspace, action, resource, delegation, on_behalf_of,
approval, channel, lock)` is the only place that decides. It denies by default,
answers `resource_not_found` for other workspaces, follows delegation
revocation and the grantor's live permissions, applies approval policies, and
records every decision. An approval (`platform.approvals`) counts only for the identity
that requested it, its action and its exact resource, before `expires_at`, and once: the
transaction that performs the action spends it (`consumed_at`, migration 0012). Other
languages call the same function; the contract
and its conformance cases live in `contracts/authz/v1/`.

Writes check twice: an unlocked, recorded precheck, then `enforce` (with row
locks) inside the transaction that changes data, so a revocation between the
two is caught.

## Token rotation

Automation tokens live 30 days. `empire-token-rotate` re-provisions the automations
whose token (local or deployed) expires within `rotate_within_days`, then pushes the
new tokens to every target in `contracts/automations/v1/deployments.json` (Railway
service variables, Vercel production env + one production deploy). Values move on
stdin only; output is JSON lines without secrets. The weekly run is hosted (the
`token-rotate` cron below); this CLI is the manual fallback from a workstation:

```bash
EMPIRE_DB_MODE=hosted .venv/bin/empire-token-rotate --workspace owner \
  --tokens ~/.config/empire-platform/tokens --key-dir ~/.config/empire-platform/signing \
  --issuer empire-platform [--dry-run] [--force] [--only AUTOMATION]
```

Add a target to `deployments.json` whenever an automation token is deployed somewhere new.

Hosted run: the `token-rotate` Railway cron service (`empire-token-rotate-hosted`,
`src/empire_platform/hosted_rotate.py`, schedule in `.railway/railway.ts`). Deploys (CD, since
2026-10-18): `token-rotate` is connected to this repository's `main` with Railway's Wait for CI
(`checkSuites`). A merge to `main` deploys only after the CI and security checks pass; a
failing check leaves production on the previous deployment. Roll back by redeploying an earlier
deployment in Railway. Do not `railway up` it from a working tree; `railway config apply` is
for service settings only. `tasks-api`, `tasks-publisher` and `recurring-gen` deploy the same way
(connected 2026-10-18). The hosted `empire-mcp` Railway service was retired on 2026-10-18 (never
deployed; the Cloudflare Worker tool hub covers it, see `docs/runbooks/remote-mcp.md`).
