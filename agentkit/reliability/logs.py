"""Structured JSON logging with request IDs.

When a sync fails at a customer site, the first question is "what happened to
*this* request?". Every log line from agentkit is one JSON object carrying the
active ``request_id``, so one ``grep`` (or one Datadog / CloudWatch query)
returns the whole story: the webhook that came in, the agent's tool calls and
the outbound HTTP retries. ``RestConnector`` also forwards the ID to the
customer's API as ``X-Request-ID`` so their logs line up with ours.

    configure_logging()
    with request_context(customer="acme", job="nightly-sync"):
        crm.sync("contacts")        # every line below carries request_id + fields

Secrets never reach the log: values under keys such as ``token``,
``authorization`` or ``api_key`` are replaced with ``[redacted]``.
"""
from __future__ import annotations

import contextvars
import json
import logging
import re
import sys
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any, TextIO

_request_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "agentkit_request_id", default=None
)
_fields: contextvars.ContextVar[dict[str, Any]] = contextvars.ContextVar(
    "agentkit_log_fields", default={}  # noqa: B039 - never mutated, always replaced
)

SECRET_KEYS = re.compile(
    r"(token|secret|password|passwd|authorization|api[_-]?key|cookie)", re.IGNORECASE
)
# attributes every LogRecord has; anything else came from ``extra=``
_STANDARD = set(vars(logging.LogRecord("", 0, "", 0, "", None, None))) | {"message", "asctime"}


def new_request_id() -> str:
    return uuid.uuid4().hex[:16]


def get_request_id() -> str | None:
    """The request ID of the current context (thread / asyncio task), if any."""
    return _request_id.get()


@contextmanager
def request_context(request_id: str | None = None, **fields: Any) -> Iterator[str]:
    """Bind a request ID (generated if not given) and extra fields to every log line.

    Nested contexts keep the outer ID unless a new one is passed, and merge fields.
    """
    rid = request_id or _request_id.get() or new_request_id()
    t_id = _request_id.set(rid)
    t_fields = _fields.set({**_fields.get(), **fields})
    try:
        yield rid
    finally:
        _fields.reset(t_fields)
        _request_id.reset(t_id)


def redact(value: Any, _key: str = "") -> Any:
    """Recursively replace secret-looking values with ``[redacted]``."""
    if _key and SECRET_KEYS.search(_key):
        return "[redacted]"
    if isinstance(value, dict):
        return {k: redact(v, str(k)) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [redact(v) for v in value]
    return value


class JsonFormatter(logging.Formatter):
    """Format each record as one line of JSON."""

    def format(self, record: logging.LogRecord) -> str:
        out: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname.lower(),
            "logger": record.name,
            "msg": record.getMessage(),
        }
        rid = getattr(record, "request_id", None) or _request_id.get()
        if rid:
            out["request_id"] = rid
        out.update(_fields.get())
        out.update({k: v for k, v in vars(record).items() if k not in _STANDARD})
        if record.exc_info:
            out["error"] = self.formatException(record.exc_info)
        return json.dumps(redact(out), default=str, ensure_ascii=False)


def configure_logging(
    level: int | str = "INFO", *, stream: TextIO | None = None, logger: str = "agentkit"
) -> logging.Handler:
    """Send ``agentkit`` logs to ``stream`` (stderr by default) as JSON lines.

    Idempotent: calling it twice replaces the handler instead of doubling every line.
    """
    log = logging.getLogger(logger)
    for h in list(log.handlers):
        if getattr(h, "_agentkit_json", False):
            log.removeHandler(h)
    handler = logging.StreamHandler(stream or sys.stderr)
    handler.setFormatter(JsonFormatter())
    handler._agentkit_json = True  # type: ignore[attr-defined]
    log.addHandler(handler)
    log.setLevel(level)
    log.propagate = False
    return handler
