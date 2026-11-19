"""Reliability layer end to end, offline: JSON logs, durable webhook dedup, a circuit breaker.

    python examples/reliability_demo.py

1. A signed webhook is delivered twice (the sender retried) and the receiver is
   "restarted" in between; the SQLite idempotency store makes the second delivery a no-op.
2. The mock CRM goes down; after 2 failed reads the breaker opens and further
   calls fail fast instead of burning retries. It recovers after the timeout.
Every line on stderr is one JSON object carrying the same request_id.
"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

import httpx

from agentkit import ConnectorError, CRMConnector, RetryPolicy, WebhookReceiver, sign
from agentkit.mock import AcmeCRM
from agentkit.reliability import (
    CircuitOpenError,
    IdempotencyStore,
    configure_logging,
    request_context,
    with_breaker,
)

SECRET = "whsec_demo"


class Clock:
    t = 0.0

    def __call__(self) -> float:
        return self.t


def main() -> None:
    configure_logging()
    db = Path(tempfile.mkdtemp()) / "idempotency.db"
    created: list[str] = []

    with request_context(customer="acme", job="demo") as rid:
        print(f"request_id={rid}  (look for it in the JSON lines on stderr)\n")

        body = json.dumps({"id": "evt_1", "type": "contact.created",
                           "data": {"email": "grace@acme.com"}}).encode()
        headers = {"X-Signature": sign(SECRET, body)}
        for attempt in (1, 2):  # a fresh receiver each time = the process restarted
            rx = WebhookReceiver([SECRET], store=IdempotencyStore(db))
            rx.on("contact.created", lambda e: created.append(e["data"]["email"]) or "ok")
            res = rx.handle(body, headers)
            print(f"delivery {attempt}: status={res.status} duplicate={res.duplicate}")
        print(f"contacts created: {created}  (once, despite two deliveries)\n")

        crm = AcmeCRM()
        crm.seed("contacts", [{"email": "ada@acme.com", "name": "Ada"}])
        up = [True]

        def transport(req: httpx.Request) -> httpx.Response:
            return crm.handle(req) if up[0] else httpx.Response(503, json={"error": "down"})

        os.environ.setdefault("ACME_TOKEN", "acme-test-token")
        clock = Clock()
        conn = with_breaker(
            CRMConnector("https://acme.test", token_env="ACME_TOKEN",
                         transport=httpx.MockTransport(transport),
                         retry=RetryPolicy(max_attempts=2), sleep=lambda s: None),
            failure_threshold=2, reset_timeout=30, clock=clock)

        up[0] = False
        for i in range(1, 5):
            try:
                list(conn.read("contacts"))
            except CircuitOpenError as exc:
                print(f"read {i}: fail fast, no HTTP sent ({exc})")
            except ConnectorError:
                print(f"read {i}: CRM error, breaker is {conn.breaker.state}")
        up[0], clock.t = True, 30
        rows = list(conn.read("contacts"))
        print(f"after 30s: trial read ok ({len(rows)} row), breaker is {conn.breaker.state}")


if __name__ == "__main__":
    main()
