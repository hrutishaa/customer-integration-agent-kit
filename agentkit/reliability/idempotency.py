"""SQLite-backed idempotency store: run each write at most once, even across restarts.

Webhook senders retry, agents repeat themselves and cron jobs get re-run by
hand. The in-memory replay set in ``WebhookReceiver`` forgets everything on
restart and is not shared between workers. This store keeps the same promise
on disk, so every process pointed at one SQLite file agrees on what already ran.

Each key moves through two states:

* ``pending``: claimed by a worker that is running the operation right now.
  The claim is a lease: if the worker crashes, the key frees itself after
  ``lease_seconds`` instead of blocking the retry forever.
* ``done``: finished; the JSON result is cached and returned to every repeat
  until ``ttl_seconds`` passes.

A failed operation releases its key, so the next retry runs it again instead
of being dropped as a duplicate. An optional fingerprint (a hash of the
payload) catches a reused key with a *different* payload, which is a client
bug that must not be answered with someone else's cached result.

    store = IdempotencyStore("state/idempotency.db")
    result = store.run(event_id, lambda: crm.write("contacts", rows))
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Self

from agentkit.connectors.base import ConnectorError

_SCHEMA = """
CREATE TABLE IF NOT EXISTS idempotency (
    key         TEXT PRIMARY KEY,
    state       TEXT NOT NULL CHECK (state IN ('pending', 'done')),
    fingerprint TEXT,
    result      TEXT,
    updated_at  REAL NOT NULL,
    expires_at  REAL NOT NULL
)
"""


class IdempotencyConflict(ConnectorError):
    """The key was already used with a different payload fingerprint."""


class InProgress(ConnectorError):
    """Another worker holds the key right now; retry after the lease ends."""

    def __init__(self, key: str, retry_after: float) -> None:
        super().__init__(f"{key!r} is already being processed; retry in {retry_after:.0f}s")
        self.key, self.retry_after = key, retry_after


@dataclass(frozen=True)
class Claim:
    key: str
    state: Literal["new", "done", "in_progress"]
    result: Any = None
    retry_after: float = 0.0

    @property
    def is_new(self) -> bool:
        return self.state == "new"


def key_for(*parts: Any) -> str:
    """Deterministic key from any JSON-able parts (dict key order does not matter)."""
    blob = json.dumps(parts, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode()).hexdigest()


class IdempotencyStore:
    """Exactly-once bookkeeping in one SQLite file (``":memory:"`` for tests)."""

    def __init__(
        self,
        path: str | Path = ":memory:",
        *,
        ttl_seconds: float = 7 * 24 * 3600,
        lease_seconds: float = 300,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if ttl_seconds <= 0 or lease_seconds <= 0:
            raise ValueError("ttl_seconds and lease_seconds must be positive")
        self.ttl, self.lease = ttl_seconds, lease_seconds
        self._clock = clock
        self._lock = threading.Lock()
        # autocommit mode; transactions are opened explicitly with BEGIN IMMEDIATE
        self._db = sqlite3.connect(
            str(path), timeout=10, isolation_level=None, check_same_thread=False
        )
        if str(path) != ":memory:":
            self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute(_SCHEMA)

    # -- core protocol ---------------------------------------------------------
    def claim(self, key: str, *, fingerprint: str | None = None) -> Claim:
        """Atomically claim ``key``. Only a ``new`` claim may run the operation."""
        if not key:
            raise ValueError("idempotency key must be a non-empty string")
        now = self._clock()
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")  # one writer at a time, across processes
            try:
                row = self._db.execute(
                    "SELECT state, fingerprint, result, expires_at FROM idempotency WHERE key = ?",
                    (key,),
                ).fetchone()
                if row and row[3] > now:
                    state, fp, result, expires_at = row
                    if fingerprint and fp and fp != fingerprint:
                        raise IdempotencyConflict(
                            f"key {key!r} was already used with a different payload"
                        )
                    self._db.execute("COMMIT")
                    if state == "done":
                        return Claim(key, "done", json.loads(result) if result else None)
                    return Claim(key, "in_progress", retry_after=max(0.0, expires_at - now))
                self._db.execute(
                    "INSERT OR REPLACE INTO idempotency VALUES (?, 'pending', ?, NULL, ?, ?)",
                    (key, fingerprint, now, now + self.lease),
                )
                self._db.execute("COMMIT")
                return Claim(key, "new")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise

    def complete(self, key: str, result: Any = None) -> None:
        """Mark ``key`` done and cache ``result`` (must be JSON-serialisable)."""
        now = self._clock()
        blob = json.dumps(result, default=str)
        with self._lock:
            cur = self._db.execute(
                "UPDATE idempotency SET state = 'done', result = ?, updated_at = ?, "
                "expires_at = ? WHERE key = ?",
                (blob, now, now + self.ttl, key),
            )
        if cur.rowcount == 0:
            raise KeyError(f"complete() for unclaimed key {key!r}")

    def release(self, key: str) -> None:
        """Drop a pending claim after a failure so the next retry runs again."""
        with self._lock:
            self._db.execute("DELETE FROM idempotency WHERE key = ? AND state = 'pending'", (key,))

    def run(self, key: str, fn: Callable[[], Any], *, fingerprint: str | None = None) -> Any:
        """Run ``fn`` once per key and return its result; repeats get the cached result.

        Raises :class:`InProgress` if another worker is mid-flight on the same key.
        """
        claim = self.claim(key, fingerprint=fingerprint)
        if claim.state == "done":
            return claim.result
        if claim.state == "in_progress":
            raise InProgress(key, claim.retry_after)
        try:
            result = fn()
        except BaseException:
            self.release(key)
            raise
        self.complete(key, result)
        return result

    # -- housekeeping ----------------------------------------------------------
    def get(self, key: str) -> dict[str, Any] | None:
        row = self._db.execute(
            "SELECT state, result, expires_at FROM idempotency WHERE key = ?", (key,)
        ).fetchone()
        if not row or row[2] <= self._clock():
            return None
        return {"state": row[0], "result": json.loads(row[1]) if row[1] else None}

    def purge(self) -> int:
        """Delete expired keys; returns how many were removed. Run it from a nightly job."""
        with self._lock:
            cur = self._db.execute(
                "DELETE FROM idempotency WHERE expires_at <= ?", (self._clock(),)
            )
        return cur.rowcount

    def __len__(self) -> int:
        return self._db.execute(
            "SELECT COUNT(*) FROM idempotency WHERE expires_at > ?", (self._clock(),)
        ).fetchone()[0]

    def close(self) -> None:
        self._db.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
