"""SQLite dead-letter queue: keep failed events, redact secrets, replay them later.

A 503, an open circuit or a mapping row the customer has to fix should not
vanish into a log line. The queue stores the operation so someone (or
``python -m agentkit.dlq replay``) can run it again after the outage, or
discard it with a reason when the payload itself is wrong.

Secrets are removed with :func:`agentkit.reliability.logs.redact` *before*
the row is written, so a key such as ``api_key`` or ``Authorization`` never
reaches the file. A repeated ``idempotency_key`` while the row is still
``pending`` increments ``attempts`` instead of inserting a duplicate.

    queue = DeadLetterQueue("state/dlq.db")
    queue.enqueue("crm", "write", payload, error)
    queue.replay(handler, dry_run=True)
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, Self

from agentkit.reliability.idempotency import key_for
from agentkit.reliability.logs import get_request_id, redact

Status = Literal["pending", "replayed", "discarded"]
_STATUSES: tuple[Status, ...] = ("pending", "replayed", "discarded")

# Fake values baked into the sample queue. Tests assert none of them reach
# the database file or docs/dlq-results.json.
DEMO_SECRET = "sk-live-dlq-demo-secret"
DEMO_BEARER = "Bearer dlq-demo-auth"
DEMO_PASSWORD = "hunter2-dlq"
DEMO_TOKEN = "tok_demo_secret"

_SELECT = (
    "SELECT id, source, operation, payload, error_type, error_message, attempts, "
    "status, created_at, last_attempt_at, replayed_at, discard_reason, request_id, "
    "idempotency_key FROM dead_letters"
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS dead_letters (
    id              TEXT PRIMARY KEY,
    source          TEXT NOT NULL,
    operation       TEXT NOT NULL,
    payload         TEXT NOT NULL,
    error_type      TEXT NOT NULL,
    error_message   TEXT NOT NULL,
    attempts        INTEGER NOT NULL CHECK (attempts >= 1),
    status          TEXT NOT NULL CHECK (status IN ('pending', 'replayed', 'discarded')),
    created_at      TEXT NOT NULL,
    last_attempt_at TEXT NOT NULL,
    replayed_at     TEXT,
    discard_reason  TEXT,
    request_id      TEXT,
    idempotency_key TEXT
);
CREATE INDEX IF NOT EXISTS idx_dead_letters_status_created
    ON dead_letters (status, created_at);
CREATE INDEX IF NOT EXISTS idx_dead_letters_source
    ON dead_letters (source, status);
CREATE INDEX IF NOT EXISTS idx_dead_letters_idem_pending
    ON dead_letters (idempotency_key)
    WHERE status = 'pending' AND idempotency_key IS NOT NULL;
"""


@dataclass(frozen=True)
class DeadLetterRecord:
    """One failed operation. ``payload`` is already redacted."""

    id: str
    source: str
    operation: str
    payload: dict[str, Any]
    error_type: str
    error_message: str
    attempts: int
    status: Status
    created_at: str
    last_attempt_at: str
    replayed_at: str | None = None
    discard_reason: str | None = None
    request_id: str | None = None
    idempotency_key: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ReplayFailure:
    id: str
    error_type: str
    error_message: str


@dataclass(frozen=True)
class ReplaySkip:
    """A requested id that was not replayed (already replayed, discarded, or filtered)."""

    id: str
    status: str
    reason: str


@dataclass
class ReplayResult:
    """What :meth:`DeadLetterQueue.replay` did, or would do when ``dry_run`` is set."""

    dry_run: bool
    inspected: list[DeadLetterRecord] = field(default_factory=list)
    succeeded: list[str] = field(default_factory=list)
    failed: list[ReplayFailure] = field(default_factory=list)
    skipped: list[ReplaySkip] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.failed

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["ok"] = self.ok
        return data


def _require_text(name: str, value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value.strip()


class DeadLetterQueue:
    """Failed events in one SQLite file (``":memory:"`` for tests)."""

    def __init__(
        self,
        path: str | Path = ":memory:",
        *,
        clock: Callable[[], datetime | float] | None = None,
    ) -> None:
        self.path = str(path)
        self._clock = clock or (lambda: datetime.now(UTC))
        self._lock = threading.Lock()
        self._db: sqlite3.Connection | None = sqlite3.connect(
            self.path, timeout=10, isolation_level=None, check_same_thread=False
        )
        self._db.row_factory = sqlite3.Row
        if self.path != ":memory:":
            self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(_SCHEMA)

    # -- writes -----------------------------------------------------------------
    def enqueue(
        self,
        source: str,
        operation: str,
        payload: dict[str, Any],
        error: BaseException,
        *,
        request_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> DeadLetterRecord:
        """Store a failure. A pending row with the same key is updated, not duplicated.

        ``request_id`` falls back to the active :func:`request_context` when omitted.
        """
        source = _require_text("source", source)
        operation = _require_text("operation", operation)
        if not isinstance(payload, dict):
            raise TypeError("payload must be a JSON object")
        if not isinstance(error, BaseException):
            raise TypeError("error must be an exception")
        if idempotency_key is not None:
            idempotency_key = _require_text("idempotency_key", idempotency_key)
        if isinstance(request_id, str):
            request_id = request_id.strip() or None
        if request_id is None:
            request_id = get_request_id()
        try:
            blob = json.dumps(redact(payload), sort_keys=True, default=str)
        except (TypeError, ValueError) as err:
            raise TypeError(f"payload is not JSON-serialisable: {err}") from err
        now = self._now()
        err_type, err_msg = type(error).__name__, str(error)
        with self._lock:
            self._ensure_open()
            with self._immediate():
                record_id = self._upsert(
                    source, operation, blob, err_type, err_msg, now, request_id, idempotency_key
                )
            return self._must(record_id)

    def discard(self, record_id: str, *, reason: str) -> DeadLetterRecord:
        """Mark a pending row discarded. Missing -> KeyError; not pending -> ValueError."""
        reason = _require_text("reason", reason)
        record_id = _require_text("record_id", record_id)
        with self._lock:
            self._ensure_open()
            with self._immediate():
                current = self._fetch(record_id)
                if current is None:
                    raise KeyError(record_id)
                if current.status != "pending":
                    raise ValueError(f"{record_id} is already {current.status}")
                self._db.execute(  # type: ignore[union-attr]
                    "UPDATE dead_letters SET status = 'discarded', discard_reason = ? "
                    "WHERE id = ?",
                    (reason, record_id),
                )
            return self._must(record_id)

    def replay(
        self,
        handler: Callable[[DeadLetterRecord], Any] | None = None,
        *,
        ids: Sequence[str] | None = None,
        source: str | None = None,
        limit: int = 100,
        dry_run: bool = False,
    ) -> ReplayResult:
        """Replay pending rows through ``handler(record)``.

        Success marks the row ``replayed`` and sets ``replayed_at``. An exception
        leaves it ``pending``, increments ``attempts`` and records the new error.
        ``dry_run=True`` only reports what would run: the handler is not called
        and the database is not modified. Rows that are already replayed or
        discarded are skipped. An unknown id raises :class:`KeyError`.
        """
        if limit < 0:
            raise ValueError("limit must be >= 0")
        if not dry_run and not callable(handler):
            raise ValueError("replay requires a handler (or dry_run=True)")
        chosen = list(dict.fromkeys(ids)) if ids is not None else None
        with self._lock:
            self._ensure_open()
            inspected, skipped = self._select(chosen, source, limit)
        result = ReplayResult(dry_run=dry_run, inspected=list(inspected), skipped=skipped)
        if dry_run:
            return result
        assert handler is not None  # checked above; kept for type checkers
        for rec in inspected:
            try:
                handler(rec)
            except Exception as exc:  # noqa: BLE001 - record any handler failure, then continue
                self._mark_failure(rec.id, exc)
                result.failed.append(ReplayFailure(rec.id, type(exc).__name__, str(exc)))
            else:
                self._mark_replayed(rec.id)
                result.succeeded.append(rec.id)
        return result

    # -- reads ------------------------------------------------------------------
    def get(self, record_id: str) -> DeadLetterRecord | None:
        with self._lock:
            self._ensure_open()
            return self._fetch(record_id)

    def list(
        self,
        *,
        status: Status | None = None,
        source: str | None = None,
        limit: int = 100,
    ) -> list[DeadLetterRecord]:
        """Newest first. ``status`` and ``source`` are optional filters."""
        if limit < 0:
            raise ValueError("limit must be >= 0")
        if status is not None and status not in _STATUSES:
            raise ValueError(f"status must be one of {', '.join(_STATUSES)}")
        sql = _SELECT + " WHERE 1 = 1"
        args: list[Any] = []
        if status is not None:
            sql += " AND status = ?"
            args.append(status)
        if source is not None:
            sql += " AND source = ?"
            args.append(source)
        sql += " ORDER BY created_at DESC, id ASC LIMIT ?"
        args.append(limit)
        with self._lock:
            self._ensure_open()
            rows = self._db.execute(sql, args).fetchall()  # type: ignore[union-attr]
        return [_from_row(row) for row in rows]

    def stats(self) -> dict[str, Any]:
        """Counts by status and by source, plus the total number of rows."""
        with self._lock:
            self._ensure_open()
            db = self._db
            assert db is not None
            total = db.execute("SELECT COUNT(*) AS n FROM dead_letters").fetchone()["n"]
            by_status = dict.fromkeys(_STATUSES, 0)
            for row in db.execute("SELECT status, COUNT(*) AS n FROM dead_letters GROUP BY status"):
                by_status[row["status"]] = row["n"]
            by_source = {
                row["source"]: row["n"]
                for row in db.execute(
                    "SELECT source, COUNT(*) AS n FROM dead_letters GROUP BY source ORDER BY source"
                )
            }
        return {"total": total, "by_status": by_status, "by_source": by_source}

    def find_idempotency_key(self, key: str) -> DeadLetterRecord | None:
        """Most recent row for ``key``, any status. Used to keep the demo seed idempotent."""
        key = _require_text("idempotency_key", key)
        with self._lock:
            self._ensure_open()
            row = self._db.execute(  # type: ignore[union-attr]
                _SELECT + " WHERE idempotency_key = ? ORDER BY created_at DESC, id ASC LIMIT 1",
                (key,),
            ).fetchone()
        return _from_row(row) if row else None

    def close(self) -> None:
        with self._lock:
            db, self._db = self._db, None
            if db is not None:
                db.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- internals --------------------------------------------------------------
    def _ensure_open(self) -> None:
        if self._db is None:
            raise RuntimeError("DeadLetterQueue is closed")

    @contextmanager
    def _immediate(self) -> Iterator[None]:
        """One writer at a time, including across processes. Caller holds ``_lock``."""
        assert self._db is not None
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self._db.execute("ROLLBACK")
            raise
        else:
            self._db.execute("COMMIT")

    def _now(self) -> str:
        moment = self._clock()
        if isinstance(moment, int | float):
            moment = datetime.fromtimestamp(moment, UTC)
        elif moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        else:
            moment = moment.astimezone(UTC)
        return moment.isoformat(timespec="milliseconds")

    def _fetch(self, record_id: str) -> DeadLetterRecord | None:
        assert self._db is not None
        row = self._db.execute(_SELECT + " WHERE id = ?", (record_id,)).fetchone()
        return _from_row(row) if row else None

    def _must(self, record_id: str) -> DeadLetterRecord:
        rec = self._fetch(record_id)
        if rec is None:
            raise RuntimeError(f"dead letter {record_id} disappeared")
        return rec

    def _new_id(self, idempotency_key: str | None, source: str, operation: str, now: str) -> str:
        if idempotency_key:
            base = "dlq_" + hashlib.sha256(f"dlq:{idempotency_key}".encode()).hexdigest()[:12]
        else:
            raw = f"{source}\0{operation}\0{now}\0{uuid.uuid4().hex}"
            base = "dlq_" + hashlib.sha256(raw.encode()).hexdigest()[:12]
        candidate, n = base, 2
        while self._fetch(candidate) is not None:
            candidate = f"{base}_{n}"
            n += 1
        return candidate

    def _upsert(
        self,
        source: str,
        operation: str,
        blob: str,
        err_type: str,
        err_msg: str,
        now: str,
        request_id: str | None,
        idempotency_key: str | None,
    ) -> str:
        assert self._db is not None
        if idempotency_key:
            found = self._db.execute(
                "SELECT id FROM dead_letters WHERE idempotency_key = ? AND status = 'pending'",
                (idempotency_key,),
            ).fetchone()
            if found:
                self._db.execute(
                    "UPDATE dead_letters SET attempts = attempts + 1, last_attempt_at = ?, "
                    "error_type = ?, error_message = ?, payload = ?, "
                    "request_id = COALESCE(?, request_id) WHERE id = ?",
                    (now, err_type, err_msg, blob, request_id, found["id"]),
                )
                return str(found["id"])
        new_id = self._new_id(idempotency_key, source, operation, now)
        self._db.execute(
            "INSERT INTO dead_letters ("
            "id, source, operation, payload, error_type, error_message, attempts, status, "
            "created_at, last_attempt_at, replayed_at, discard_reason, request_id, "
            "idempotency_key) VALUES (?, ?, ?, ?, ?, ?, 1, 'pending', ?, ?, NULL, NULL, ?, ?)",
            (new_id, source, operation, blob, err_type, err_msg, now, now, request_id,
             idempotency_key),
        )
        return new_id

    def _select(
        self,
        ids: list[str] | None,
        source: str | None,
        limit: int,
    ) -> tuple[list[DeadLetterRecord], list[ReplaySkip]]:
        assert self._db is not None
        skipped: list[ReplaySkip] = []
        if ids is not None:
            chosen: list[DeadLetterRecord] = []
            for record_id in ids:
                row = self._db.execute(_SELECT + " WHERE id = ?", (record_id,)).fetchone()
                if row is None:
                    raise KeyError(record_id)
                rec = _from_row(row)
                if rec.status != "pending":
                    skipped.append(ReplaySkip(rec.id, rec.status, f"already {rec.status}"))
                    continue
                if source is not None and rec.source != source:
                    skipped.append(
                        ReplaySkip(rec.id, rec.status, f"source is {rec.source}, not {source}")
                    )
                    continue
                chosen.append(rec)
            chosen.sort(key=lambda rec: (rec.created_at, rec.id))
            return chosen[:limit], skipped
        sql = _SELECT + " WHERE status = 'pending'"
        args: list[Any] = []
        if source is not None:
            sql += " AND source = ?"
            args.append(source)
        sql += " ORDER BY created_at ASC, id ASC LIMIT ?"
        args.append(limit)
        rows = self._db.execute(sql, args).fetchall()
        return [_from_row(row) for row in rows], skipped

    def _mark_failure(self, record_id: str, exc: Exception) -> None:
        now = self._now()
        with self._lock:
            self._ensure_open()
            with self._immediate():
                self._db.execute(  # type: ignore[union-attr]
                    "UPDATE dead_letters SET attempts = attempts + 1, last_attempt_at = ?, "
                    "error_type = ?, error_message = ? WHERE id = ? AND status = 'pending'",
                    (now, type(exc).__name__, str(exc), record_id),
                )

    def _mark_replayed(self, record_id: str) -> None:
        now = self._now()
        with self._lock:
            self._ensure_open()
            with self._immediate():
                self._db.execute(  # type: ignore[union-attr]
                    "UPDATE dead_letters SET status = 'replayed', replayed_at = ?, "
                    "last_attempt_at = ? WHERE id = ? AND status = 'pending'",
                    (now, now, record_id),
                )


def _from_row(row: sqlite3.Row) -> DeadLetterRecord:
    return DeadLetterRecord(
        id=row["id"],
        source=row["source"],
        operation=row["operation"],
        payload=json.loads(row["payload"]),
        error_type=row["error_type"],
        error_message=row["error_message"],
        attempts=int(row["attempts"]),
        status=row["status"],
        created_at=row["created_at"],
        last_attempt_at=row["last_attempt_at"],
        replayed_at=row["replayed_at"],
        discard_reason=row["discard_reason"],
        request_id=row["request_id"],
        idempotency_key=row["idempotency_key"],
    )


def capture_mapping_error(
    queue: DeadLetterQueue,
    operation: str,
    index: int,
    row: Mapping[str, Any],
    errors: Sequence[Any],
) -> DeadLetterRecord:
    """Store one rejected mapping row. ``enqueue`` redacts secrets in ``row``."""
    if not errors:
        raise ValueError("capture_mapping_error needs at least one error")
    parts: list[str] = []
    stored: list[dict[str, str]] = []
    for err in errors:
        field_name = str(getattr(err, "field", "") or "<record>")
        message = str(getattr(err, "message", err))
        parts.append(f"{field_name}: {message}")
        stored.append({"field": field_name, "message": message})
    payload = {"index": index, "row": dict(row), "errors": stored}
    return queue.enqueue(
        "mapping",
        operation,
        payload,
        ValueError("; ".join(parts)),
        idempotency_key=key_for("mapping", operation, index, dict(row)),
    )


class _SteppingClock:
    """Fixed clock so the published demo JSON does not change between runs."""

    def __init__(self) -> None:
        self._t = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        now = self._t
        self._t += timedelta(seconds=1)
        return now


def seed_demo(queue: DeadLetterQueue) -> list[DeadLetterRecord]:
    """Insert the sample dead letters. Existing keys (any status) are left as they are."""
    from agentkit.connectors.base import ConnectorError
    from agentkit.reliability.breaker import CircuitOpenError

    specs: list[dict[str, Any]] = [
        {
            "source": "crm",
            "operation": "write",
            "payload": {
                "resource": "contacts",
                "records": [{
                    "email": "maya.chen@trailhead.example",
                    "name": "Maya Chen",
                    "company": "Trailhead",
                }],
                "upsert_on": "email",
                "api_key": DEMO_SECRET,
            },
            "error": ConnectorError(
                'POST /v1/contacts -> HTTP 503: {"error": "unavailable"}'
            ),
            "request_id": "req-demo-503",
            "idempotency_key": "demo:crm:503",
        },
        {
            "source": "crm",
            "operation": "write",
            "payload": {
                "resource": "contacts",
                "records": [{
                    "email": "luis.ortega@ridgeline.example",
                    "name": "Luis Ortega",
                    "company": "Ridgeline",
                }],
                "upsert_on": "email",
            },
            "error": CircuitOpenError("crm", 30),
            "request_id": "req-demo-circuit",
            "idempotency_key": "demo:crm:circuit-open",
        },
        {
            "source": "crm",
            "operation": "write",
            "payload": {
                "poison": True,
                "resource": "contacts",
                "records": [{
                    "email": "poison@example.com",
                    "name": "Poison Pill",
                    "ssn": "000-00-0000",
                }],
                "password": DEMO_PASSWORD,
            },
            "error": ConnectorError("POST /v1/contacts -> HTTP 422: unknown fields: ['ssn']"),
            "request_id": "req-demo-poison",
            "idempotency_key": "demo:crm:poison",
        },
        {
            "source": "webhook",
            "operation": "ticket.created",
            "payload": {
                "id": "evt_demo_1",
                "type": "ticket.created",
                "data": {"ticket_id": 9001},
                "headers": {"Authorization": DEMO_BEARER, "content-type": "application/json"},
            },
            "error": TimeoutError("handler timed out calling CRM"),
            "request_id": "req-demo-webhook",
            "idempotency_key": "demo:webhook:evt-1",
        },
        {
            "source": "mapping",
            "operation": "contacts",
            "payload": {
                "poison": True,
                "index": 4,
                "row": {"Email Address": "", "Name": "No Email", "token": DEMO_TOKEN},
                "errors": [{
                    "field": "email",
                    "message": "required value is missing or empty",
                }],
            },
            "error": ValueError("email: required value is missing or empty"),
            "request_id": "req-demo-mapping",
            "idempotency_key": "demo:mapping:contacts:4",
        },
    ]
    out: list[DeadLetterRecord] = []
    for spec in specs:
        existing = queue.find_idempotency_key(spec["idempotency_key"])
        if existing is not None:
            out.append(existing)
            continue
        out.append(queue.enqueue(
            spec["source"],
            spec["operation"],
            spec["payload"],
            spec["error"],
            request_id=spec["request_id"],
            idempotency_key=spec["idempotency_key"],
        ))
    return out


def demo_snapshot() -> dict[str, Any]:
    """The document the live demo loads. A fixed clock keeps it byte-stable."""
    with DeadLetterQueue(":memory:", clock=_SteppingClock()) as queue:
        seed_demo(queue)
        return {
            "generated": "2026-12-21",
            "command": "python -m agentkit.dlq list --db state/dlq.db --json",
            "note": "Sample dead letters. Secrets were redacted before they were stored.",
            "records": [rec.to_dict() for rec in queue.list(limit=100)],
            "stats": queue.stats(),
        }
