"""Circuit breaker per connector.

When a customer's API goes down, retries alone make it worse: every caller
keeps hammering it, each request burns its full timeout and backoff budget,
and an agent spends its whole tool-call budget waiting. A breaker notices the
failures and fails fast instead:

* **closed**: calls flow; consecutive failures are counted.
* **open**: after ``failure_threshold`` failures in a row, calls are rejected
  instantly with :class:`CircuitOpenError` (which says when to retry) for
  ``reset_timeout`` seconds.
* **half_open**: after the timeout, up to ``half_open_max_calls`` trial calls
  go through. A success closes the circuit; a failure opens it again.

Wrap any connector with :func:`with_breaker`; the agent's tool layer turns a
``CircuitOpenError`` into a message the model can act on ("CRM is down, retry
in 30s") instead of a stack trace. Pass ``dlq=`` and a failed write (including
one rejected because the circuit is open) is kept for replay.
"""
from __future__ import annotations

import copy
import logging
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from typing import Any, Literal, TypeVar

from agentkit.connectors.base import Connector, ConnectorError, Record
from agentkit.reliability.dlq import DeadLetterQueue
from agentkit.reliability.idempotency import key_for

log = logging.getLogger(__name__)
T = TypeVar("T")
State = Literal["closed", "open", "half_open"]


class CircuitOpenError(ConnectorError):
    """Raised instead of calling a system whose circuit is open."""

    def __init__(self, name: str, retry_after: float) -> None:
        super().__init__(f"{name} circuit is open after repeated failures; "
                         f"retry in {retry_after:.0f}s")
        self.name, self.retry_after = name, retry_after


class CircuitBreaker:
    def __init__(
        self,
        name: str = "connector",
        *,
        failure_threshold: int = 5,
        reset_timeout: float = 30.0,
        half_open_max_calls: int = 1,
        failure_on: tuple[type[BaseException], ...] = (Exception,),
        ignore: tuple[type[BaseException], ...] = (),
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if failure_threshold < 1 or reset_timeout <= 0 or half_open_max_calls < 1:
            raise ValueError("failure_threshold, reset_timeout, half_open_max_calls must be > 0")
        self.name = name
        self.failure_threshold = failure_threshold
        self.reset_timeout = reset_timeout
        self.half_open_max_calls = half_open_max_calls
        self.failure_on, self.ignore = failure_on, ignore
        self._clock = clock
        self._lock = threading.Lock()
        self._state: State = "closed"
        self._failures = 0
        self._opened_at = 0.0
        self._trials = 0

    @property
    def state(self) -> State:
        with self._lock:
            self._maybe_half_open()
            return self._state

    @property
    def failures(self) -> int:
        return self._failures

    def _set(self, state: State) -> None:
        if state != self._state:
            log.warning("circuit %s: %s -> %s", self.name, self._state, state,
                        extra={"circuit": self.name, "from_state": self._state,
                               "to_state": state, "failures": self._failures})
            self._state = state

    def _maybe_half_open(self) -> None:
        if self._state == "open" and self._clock() - self._opened_at >= self.reset_timeout:
            self._set("half_open")
            self._trials = 0

    def before_call(self) -> None:
        """Raise :class:`CircuitOpenError` unless a call may go through now."""
        with self._lock:
            self._maybe_half_open()
            if self._state == "open":
                left = self.reset_timeout - (self._clock() - self._opened_at)
                raise CircuitOpenError(self.name, max(0.0, left))
            if self._state == "half_open":
                if self._trials >= self.half_open_max_calls:
                    raise CircuitOpenError(self.name, self.reset_timeout)
                self._trials += 1

    def record_success(self) -> None:
        with self._lock:
            self._failures = 0
            self._set("closed")

    def record_failure(self, exc: BaseException | None = None) -> None:
        if exc is not None and (isinstance(exc, self.ignore)
                                or not isinstance(exc, self.failure_on)):
            # e.g. a 422 for bad input: the caller's fault, not an outage
            with self._lock:
                if self._state == "half_open":
                    self._trials = max(0, self._trials - 1)
            return
        with self._lock:
            self._failures += 1
            if self._state == "half_open" or self._failures >= self.failure_threshold:
                self._opened_at = self._clock()
                self._set("open")

    def call(self, fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        self.before_call()
        try:
            result = fn(*args, **kwargs)
        except BaseException as exc:
            self.record_failure(exc)
            raise
        self.record_success()
        return result

    def reset(self) -> None:
        with self._lock:
            self._failures, self._trials = 0, 0
            self._set("closed")


class GuardedConnector(Connector):
    """A connector whose read / write / health_check go through a circuit breaker.

    When ``dlq`` is set, a failed ``write`` is enqueued (secrets redacted) and
    the original exception is raised unchanged. Reads are not captured.
    """

    def __init__(
        self,
        inner: Connector,
        breaker: CircuitBreaker,
        *,
        dlq: DeadLetterQueue | None = None,
        dlq_source: str | None = None,
    ) -> None:
        self.inner, self.breaker = inner, breaker
        self.name = inner.name
        self.dlq = dlq
        self.dlq_source = dlq_source or inner.name

    def read(self, resource: str, **params: Any) -> Iterator[Record]:
        self.breaker.before_call()  # eager: fail fast at call time, not at first next()
        return self._read(resource, params)

    def _read(self, resource: str, params: dict[str, Any]) -> Iterator[Record]:
        try:
            yield from self.inner.read(resource, **params)
        except GeneratorExit:
            raise  # consumer stopped early; not a failure
        except BaseException as exc:
            self.breaker.record_failure(exc)
            raise
        self.breaker.record_success()

    def write(self, resource: str, records: Iterable[Record], **kwargs: Any) -> int:
        if self.dlq is None:
            return self.breaker.call(self.inner.write, resource, records, **kwargs)
        materialized = list(records)
        try:
            rows = copy.deepcopy(materialized)
            options = copy.deepcopy(dict(kwargs))
        except (TypeError, ValueError, copy.Error, RecursionError):
            rows, options = materialized, dict(kwargs)
        try:
            return self.breaker.call(self.inner.write, resource, rows, **kwargs)
        except Exception as exc:
            self._capture_write(resource, rows, options, exc)
            raise

    def _capture_write(
        self,
        resource: str,
        rows: list[Record],
        options: dict[str, Any],
        exc: Exception,
    ) -> None:
        queue = self.dlq
        if queue is None:
            return
        payload: dict[str, Any] = {"resource": resource, "records": rows}
        if options:
            payload["options"] = options
        source = self.dlq_source or self.name
        try:
            queue.enqueue(
                source,
                "write",
                payload,
                exc,
                idempotency_key=key_for(source, "write", resource, payload),
            )
        except Exception:
            log.exception("failed to capture dead letter for %s write", self.name)

    def health_check(self) -> bool:
        try:
            self.breaker.before_call()
        except CircuitOpenError:
            return False
        ok = self.inner.health_check()
        if ok:
            self.breaker.record_success()
        else:
            self.breaker.record_failure()
        return ok

    def close(self) -> None:
        self.inner.close()

    def __getattr__(self, attr: str) -> Any:
        # sync(), query(), schema()... pass through to the wrapped connector
        return getattr(self.inner, attr)


def with_breaker(
    connector: Connector,
    *,
    dlq: DeadLetterQueue | None = None,
    dlq_source: str | None = None,
    **breaker_kwargs: Any,
) -> GuardedConnector:
    """Wrap ``connector`` in its own :class:`CircuitBreaker` named after it.

    ``dlq`` is optional. Omit it and the wrapper behaves exactly as before.
    """
    breaker_kwargs.setdefault("name", connector.name)
    return GuardedConnector(
        connector, CircuitBreaker(**breaker_kwargs), dlq=dlq, dlq_source=dlq_source
    )
