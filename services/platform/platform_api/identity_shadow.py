"""Mirror answered decisions to platform-identity and log whether it agrees.

Migration step 3 (platform-identity design §7): the identity service runs the
same decision point in shadow mode. After this process has answered a
``POST /v1/authz/decide``, the same request (body, bearer token, channel) is
queued for one background worker that sends it to the identity service and
compares the two answers. The caller never waits for it and never sees its
answer; when the queue is full the comparison is dropped (and counted), so a
slow identity service can never take request threads away from this process.

When ``IDENTITY_SHADOW_MIRROR_KEY`` is set, each mirrored request carries it in
``x-identity-shadow-key``, so identity in ``record`` mode answers it without
recording it a second time (CANARY-AND-ROLLBACK P2 in platform-identity).

The log line carries the action, both decisions and reasons only: no token,
resource id, actor, or workspace. Turn the mirror off by unsetting
``IDENTITY_SHADOW_URL`` (rollback for this step).

Each outcome is also counted per UTC day in ``platform.identity_shadow_daily``,
which the daily check (``empire-monitor``) reads to judge the cutover gate: 14
consecutive days without a mismatch or identity error. Counts are kept in memory
and written only by the background worker (``record_outcome`` builds the writer),
never on a request thread. A failed write keeps its counts for the next try and
adds ``write_failed`` for that day, so the gate never counts a day with lost
counts as clean. The worker retries every ``FLUSH_SECONDS`` even when idle and
flushes once more at a clean exit. The worker adds ``started`` when it starts and
``stopped`` only when its final flush succeeds; a crash (more starts than stops
that day) can lose up to ``FLUSH_SECONDS`` of counts, so the gate does not count
that day as clean. Before migration 0013 is applied every write fails and the
mirror keeps working; the function is then looked for less and less often, down to
once every ``MISSING_RETRY_SECONDS``, because a query every 5 s keeps the database
compute awake around the clock. The gate is ``unknown`` until the table exists, so a
late first write cannot make a day look clean. Any other failure is retried as above.
"""

from __future__ import annotations

import atexit
import logging
import queue
import re
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import httpx
import psycopg

from empire_platform._sentry import capture

# The shadow runs once per authorization decision: report each failure kind at most once an hour.
_REPORT_INTERVAL_SECONDS = 3600.0
_last_reported: dict[str, float] = {}


def _report(kind: str, exc: BaseException) -> None:
    now = time.monotonic()
    if (
        now - _last_reported.get(kind, -_REPORT_INTERVAL_SECONDS)
        >= _REPORT_INTERVAL_SECONDS
    ):
        _last_reported[kind] = now
        capture(exc)


log = logging.getLogger("platform_api.identity_shadow")
TIMEOUT = httpx.Timeout(2.0, connect=1.0, pool=0.5)
QUEUE_SIZE = 256
FLUSH_SECONDS = 5.0
# The longest wait between tries while migration 0013 is not applied (the write function is missing).
MISSING_RETRY_SECONDS = 3600.0
# Counts older than this are given up when they still cannot be written (the function refuses them).
KEEP_DAYS = 7
Counts = dict[tuple[date, str], int]
_UNSAFE = re.compile(r"[^a-z0-9_.:-]")
_KEY = re.compile(r"[A-Za-z0-9_.~-]+")


def _code(value: object) -> str:
    """A decision or reason from the other service, reduced to a short code before it is logged."""
    return _UNSAFE.sub("?", str(value).lower())[:40]


def enable_logging() -> None:
    """Every comparison is one line on stderr (uvicorn configures only its own loggers)."""
    if not log.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
        log.addHandler(handler)
    log.setLevel(logging.INFO)
    log.propagate = False


def shadow_url(raw: str | None) -> str | None:
    """The decide URL of the identity service, or None when the mirror is off."""
    if raw is None or not raw.strip():
        return None
    base = raw.strip().rstrip("/")
    parts = urlsplit(base)
    local = parts.scheme == "http" and parts.hostname in ("127.0.0.1", "localhost")
    if not (parts.scheme == "https" and parts.hostname) and not local:
        raise SystemExit("IDENTITY_SHADOW_URL must be an HTTPS URL")
    return f"{base}/v1/authz/decide"


def mirror_key(raw: str | None) -> str | None:
    """The key that marks mirrored requests for identity, or None when unset."""
    if raw is None or not raw.strip():
        return None
    key = raw.strip()
    # Header-safe only: httpx would refuse a bad value per request and quote it in the error it raises.
    if len(key) < 32 or not _KEY.fullmatch(key):
        raise SystemExit(
            "IDENTITY_SHADOW_MIRROR_KEY must be at least 32 characters of A-Z a-z 0-9 _ - . ~"
        )
    return key


def _today() -> date:
    return datetime.now(UTC).date()


class MigrationMissing(Exception):
    """Migration 0013 is not applied: neither the write function nor the table exists."""


def record_outcome(connect: Callable[[], Any]) -> Callable[[Counts], None]:
    """A writer that adds a batch of (day, outcome) counts in one transaction; it raises on failure."""

    def write(counts: Counts) -> None:
        with connect() as conn:
            try:
                for (day, outcome), n in sorted(counts.items()):
                    conn.execute(
                        "SELECT platform.add_identity_shadow_counts(%s, %s, %s)",
                        (day, outcome, n),
                    )
            except psycopg.errors.UndefinedFunction as exc:
                conn.rollback()
                row = conn.execute(
                    "SELECT to_regclass('platform.identity_shadow_daily') IS NULL AS missing"
                ).fetchone()
                missing = row["missing"] if isinstance(row, dict) else row and row[0]
                if missing:
                    raise MigrationMissing from exc
                raise
            conn.commit()

    return write


class IdentityShadow:
    """Callable handed to the decide route; ``start=False`` keeps it synchronous for tests."""

    def __init__(
        self,
        url: str,
        client: httpx.Client | None = None,
        *,
        start: bool = True,
        queue_size: int = QUEUE_SIZE,
        record: Callable[[Counts], None] | None = None,
        key: str | None = None,
    ) -> None:
        self.url = url
        self._key = key
        self._write = record
        self._pending: Counter[tuple[date, str]] = Counter()
        self._lock = threading.Lock()
        self._write_failing = False
        self._missing = 0  # tries in a row that found no write function
        self._retry_at = 0.0  # monotonic; no try before this while it is missing
        self._last_flush = time.monotonic()
        self.client = client or httpx.Client(timeout=TIMEOUT, follow_redirects=False)
        self.dropped = 0
        self._queue: queue.Queue[tuple[Any, ...]] | None = None
        if start:
            self._queue = queue.Queue(maxsize=queue_size)
            self.count("started")
            threading.Thread(
                target=self._work, name="identity-shadow", daemon=True
            ).start()
            atexit.register(self.close)

    def __call__(
        self,
        body: dict[str, Any],
        authorization: str | None,
        channel: str | None,
        decision: str,
        reason: str,
    ) -> None:
        job = (body, authorization, channel, decision, reason)
        if self._queue is None:
            self.compare(*job)
            self.flush()
            return
        try:
            self._queue.put_nowait(job)
        except queue.Full:
            self.dropped += 1
            self.count("dropped")  # memory only: the request thread never writes
            if self.dropped % 100 == 1:
                log.warning("identity_shadow outcome=dropped total=%s", self.dropped)

    def _work(self) -> None:
        assert self._queue is not None
        while True:
            try:
                job = self._queue.get(timeout=FLUSH_SECONDS)
            except queue.Empty:  # idle: retry what a failed write kept
                self.flush()
                continue
            try:
                self.compare(*job)
            except Exception as exc:  # noqa: BLE001 - the mirror must never stop or surface errors
                _report("error", exc)
                self.count("error")
                log.warning(
                    "identity_shadow outcome=error error=%s", type(exc).__name__
                )
            finally:
                if (
                    self._queue.empty()
                    or time.monotonic() - self._last_flush >= FLUSH_SECONDS
                ):
                    self.flush()
                self._queue.task_done()

    def close(self) -> bool:
        """Final flush at a clean exit; ``stopped`` is written only together with the rest."""
        self.count("stopped")
        return self.flush(final=True)

    def count(self, outcome: str) -> None:
        """Add one to today's count; memory only, safe from any thread."""
        if self._write is None:
            return
        with self._lock:
            self._pending[(_today(), outcome)] += 1

    def flush(self, *, final: bool = False) -> bool:
        """Write the pending counts (background worker only). On failure keep them and mark the day."""
        self._last_flush = time.monotonic()
        if self._write is None:
            return True
        today = _today()
        if self._missing and not final and self._last_flush < self._retry_at:
            with self._lock:  # nothing was written today either: the day is not clean
                self._pending.setdefault((today, "write_failed"), 1)
            return False
        with self._lock:
            batch = {
                key: n
                for key, n in self._pending.items()
                if key[0] >= today - timedelta(days=KEEP_DAYS)
            }
            self._pending.clear()
        if not batch:
            return True
        try:
            self._write(batch)
        except Exception as exc:  # noqa: BLE001 - counting must never stop the mirror
            with self._lock:
                self._pending.update(batch)
                self._pending[(today, "write_failed")] += 1
            if isinstance(exc, MigrationMissing):
                # The exponent is capped so a long wait for the migration cannot overflow the float.
                delay = FLUSH_SECONDS * 2 ** min(self._missing, 16)
                self._missing += 1
                self._retry_at = time.monotonic() + min(MISSING_RETRY_SECONDS, delay)
            else:
                self._missing = 0
            _report("record", exc)
            if not self._write_failing:
                log.warning(
                    "identity_shadow record_failed error=%s", type(exc).__name__
                )
            self._write_failing = True
            return False
        self._missing = 0
        if self._write_failing:
            log.warning("identity_shadow record_recovered")
            self._write_failing = False
        return True

    def compare(
        self,
        body: dict[str, Any],
        authorization: str | None,
        channel: str | None,
        decision: str,
        reason: str,
    ) -> None:
        action = body.get("action")
        headers = {"Authorization": authorization or ""}
        if channel is not None:
            headers["x-empire-channel"] = channel
        if self._key is not None:
            headers["x-identity-shadow-key"] = self._key
        try:
            response = self.client.post(self.url, json=body, headers=headers)
        except httpx.HTTPError as exc:
            _report("unreachable", exc)
            self.count("unreachable")
            log.warning(
                "identity_shadow outcome=unreachable action=%s error=%s",
                action,
                type(exc).__name__,
            )
            return
        if response.status_code != 200:
            # Logged as a mismatch (as before, so log searches keep working) but counted apart:
            # identity failed to answer, which is not a different decision.
            self.count("shadow_error")
            log.warning(
                "identity_shadow outcome=mismatch action=%s primary=%s/%s shadow_status=%s",
                action,
                decision,
                reason,
                response.status_code,
            )
            return
        try:
            shadow = response.json()
            shadow_decision, shadow_reason = shadow["decision"], shadow["reason"]
        except (ValueError, KeyError, TypeError) as exc:
            _report("invalid_response", exc)
            self.count("invalid_response")
            log.warning("identity_shadow outcome=invalid_response action=%s", action)
            return
        outcome = (
            "match"
            if (shadow_decision, shadow_reason) == (decision, reason)
            else "mismatch"
        )
        self.count(outcome)
        level = logging.INFO if outcome == "match" else logging.WARNING
        log.log(
            level,
            "identity_shadow outcome=%s action=%s primary=%s/%s shadow=%s/%s",
            outcome,
            action,
            decision,
            reason,
            _code(shadow_decision),
            _code(shadow_reason),
        )
