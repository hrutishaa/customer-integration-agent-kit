import io
import json
import logging
import threading

import httpx
import pytest

from agentkit import (
    ConnectorError,
    CRMConnector,
    RestConnector,
    WebhookError,
    WebhookReceiver,
    sign,
)
from agentkit.agent import (
    Agent,
    ModelResponse,
    ScriptedProvider,
    ToolRegistry,
    call,
    connector_tools,
    tool,
)
from agentkit.mock import AcmeCRM
from agentkit.reliability import (
    CircuitBreaker,
    CircuitOpenError,
    IdempotencyConflict,
    IdempotencyStore,
    InProgress,
    configure_logging,
    get_request_id,
    key_for,
    redact,
    request_context,
    with_breaker,
)


class Clock:
    def __init__(self, t: float = 1_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


# ----- idempotency store -----------------------------------------------------
def test_run_executes_once_and_caches_result():
    store, calls = IdempotencyStore(), []
    for _ in range(3):
        out = store.run("k1", lambda: calls.append(1) or {"written": 2})
    assert out == {"written": 2} and len(calls) == 1


def test_failure_releases_key_so_retry_runs_again():
    store, calls = IdempotencyStore(), []

    def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("CRM 503")
        return "ok"

    with pytest.raises(RuntimeError):
        store.run("k", flaky)
    assert store.get("k") is None
    assert store.run("k", flaky) == "ok" and len(calls) == 2


def test_concurrent_claim_reports_in_progress():
    store = IdempotencyStore()
    assert store.claim("k").is_new
    second = store.claim("k")
    assert second.state == "in_progress" and second.retry_after > 0
    with pytest.raises(InProgress):
        store.run("k", lambda: 1)


def test_crashed_worker_lease_expires():
    clock = Clock()
    store = IdempotencyStore(lease_seconds=60, clock=clock)
    assert store.claim("k").is_new  # worker dies without complete()/release()
    clock.t += 61
    assert store.claim("k").is_new


def test_done_keys_expire_after_ttl_and_purge():
    clock = Clock()
    store = IdempotencyStore(ttl_seconds=100, clock=clock)
    store.run("a", lambda: 1)
    store.run("b", lambda: 2)
    assert len(store) == 2
    clock.t += 101
    assert store.claim("a").is_new  # expired: runs again
    assert store.purge() == 1  # "b" removed; "a" is a fresh pending claim
    assert len(store) == 1


def test_same_key_different_payload_is_a_conflict():
    store = IdempotencyStore()
    store.run("pay-1", lambda: "charged", fingerprint=key_for({"amount": 10}))
    assert store.run("pay-1", lambda: "x", fingerprint=key_for({"amount": 10})) == "charged"
    with pytest.raises(IdempotencyConflict):
        store.run("pay-1", lambda: "x", fingerprint=key_for({"amount": 99}))


def test_state_survives_restart_and_is_shared_between_instances(tmp_path):
    db = tmp_path / "idem.db"
    with IdempotencyStore(db) as first:
        first.run("evt_1", lambda: {"id": 7})
    with IdempotencyStore(db) as second:
        assert second.claim("evt_1").result == {"id": 7}


def test_exactly_once_under_threads(tmp_path):
    db, calls, lock = tmp_path / "idem.db", [], threading.Lock()
    stores = [IdempotencyStore(db) for _ in range(8)]  # separate connections, like workers

    def worker(s):
        claim = s.claim("job")
        if claim.is_new:
            with lock:
                calls.append(1)
            s.complete("job", "done")

    threads = [threading.Thread(target=worker, args=(s,)) for s in stores]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(calls) == 1


def test_key_for_ignores_dict_order_and_rejects_empty_keys():
    assert key_for("w", {"a": 1, "b": 2}) == key_for("w", {"b": 2, "a": 1})
    assert key_for("w", {"a": 1}) != key_for("w", {"a": 2})
    with pytest.raises(ValueError):
        IdempotencyStore().claim("")


# ----- webhooks with a durable store -------------------------------------------
SECRET, NOW = "whsec_test", 1_800_000_000
BODY = b'{"id":"evt_9","type":"ticket.created","data":{"n":1}}'


def receiver(store):
    return WebhookReceiver([SECRET], clock=lambda: NOW, store=store)


def test_webhook_dedup_survives_receiver_restart(tmp_path):
    db, seen = tmp_path / "hooks.db", []
    rx = receiver(IdempotencyStore(db))
    rx.on("ticket.created", lambda e: seen.append(e["id"]) or "created")
    headers = {"X-Signature": sign(SECRET, BODY, NOW)}
    assert rx.handle(BODY, headers).duplicate is False

    rx2 = receiver(IdempotencyStore(db))  # process restarted
    rx2.on("ticket.created", lambda e: seen.append(e["id"]))
    res = rx2.handle(BODY, headers)
    assert res.duplicate and res.status == 200 and res.result == "created"
    assert seen == ["evt_9"]


def test_webhook_handler_failure_is_retried_and_in_flight_returns_409():
    store = IdempotencyStore()
    rx = receiver(store)
    attempts = []

    def handler(e):
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("db down")

    rx.on("*", handler)
    headers = {"X-Signature": sign(SECRET, BODY, NOW)}
    with pytest.raises(RuntimeError):
        rx.handle(BODY, headers)
    assert rx.handle(BODY, headers).duplicate is False and len(attempts) == 2

    other = b'{"id":"evt_10","type":"x"}'
    store.claim("webhook:evt_10")  # another worker holds it
    with pytest.raises(WebhookError) as err:
        rx.handle(other, {"X-Signature": sign(SECRET, other, NOW)})
    assert err.value.status == 409


# ----- agent write dedup --------------------------------------------------------
def write_agent(store, writes, scope=""):
    @tool(writes=True)
    def create_ticket(title: str) -> dict:
        """Create a support ticket."""
        writes.append(title)
        return {"id": len(writes), "title": title}

    script = [ModelResponse(tool_calls=[call("create_ticket", title="Printer on fire")]),
              ModelResponse(tool_calls=[call("create_ticket", title="Printer on fire")]),
              ModelResponse(content="done")]
    approvals = []
    agent = Agent(ScriptedProvider(script), [create_ticket], idempotency=store,
                  idempotency_scope=scope, confirm=lambda t, a: approvals.append(a) or True)
    return agent, approvals


def test_agent_repeated_write_is_deduped_without_asking_again():
    store, writes = IdempotencyStore(), []
    agent, approvals = write_agent(store, writes)
    trace = agent.run("open a ticket")
    assert [e.status for e in trace.events] == ["ok", "deduped"]
    assert "already applied" in trace.events[1].result
    assert writes == ["Printer on fire"] and len(approvals) == 1

    # whole job re-run: still no second ticket; a new scope (new task id) may write again
    agent2, _ = write_agent(store, writes)
    assert [e.status for e in agent2.run("again").events] == ["deduped", "deduped"]
    agent3, _ = write_agent(store, writes, scope="task-2")
    assert [e.status for e in agent3.run("new task").events] == ["ok", "deduped"]
    assert len(writes) == 2


def test_agent_rejected_or_failed_write_is_not_remembered():
    store = IdempotencyStore()

    @tool(writes=True)
    def boom(x: int) -> int:
        """Always fails."""
        raise ConnectorError("CRM 500")

    script = [ModelResponse(tool_calls=[call("boom", x=1)]), ModelResponse(content="gave up")]
    Agent(ScriptedProvider(script), [boom], idempotency=store, confirm=lambda t, a: True).run("t")
    script = [ModelResponse(tool_calls=[call("boom", x=1)]), ModelResponse(content="no")]
    Agent(ScriptedProvider(script), [boom], idempotency=store, confirm=lambda t, a: False).run("t")
    assert len(store) == 0


# ----- structured logging ---------------------------------------------------------
@pytest.fixture
def json_logs():
    buf = io.StringIO()
    handler = configure_logging("DEBUG", stream=buf)
    yield lambda: [json.loads(line) for line in buf.getvalue().splitlines()]
    logging.getLogger("agentkit").removeHandler(handler)


def test_json_lines_carry_request_id_and_context_fields(json_logs):
    log = logging.getLogger("agentkit.test")
    with request_context(customer="acme") as rid:
        log.info("synced %d rows", 3, extra={"resource": "contacts"})
        with request_context(job="nightly"):
            assert get_request_id() == rid  # nested keeps the outer id
            log.info("inner")
    log.info("outside")
    first, inner, outside = json_logs()
    assert first["msg"] == "synced 3 rows" and first["request_id"] == rid
    assert first["customer"] == "acme" and first["resource"] == "contacts"
    assert first["level"] == "info" and first["logger"] == "agentkit.test"
    assert inner["job"] == "nightly" and inner["request_id"] == rid
    assert "request_id" not in outside and "customer" not in outside
    assert get_request_id() is None


def test_secrets_are_redacted_and_errors_logged(json_logs):
    log = logging.getLogger("agentkit.test")
    try:
        raise ValueError("bad row")
    except ValueError:
        log.exception("failed", extra={"api_key": "sk-live-123",
                                       "payload": {"Authorization": "Bearer abc", "id": 1}})
    (line,) = json_logs()
    assert line["api_key"] == "[redacted]"
    assert line["payload"] == {"Authorization": "[redacted]", "id": 1}
    assert "ValueError: bad row" in line["error"]
    assert redact([{"password": "p"}]) == [{"password": "[redacted]"}]


def test_configure_logging_twice_does_not_duplicate_lines(json_logs):
    buf = io.StringIO()
    configure_logging(stream=io.StringIO())
    handler = configure_logging(stream=buf)
    logging.getLogger("agentkit.x").info("once")
    assert len(buf.getvalue().splitlines()) == 1
    logging.getLogger("agentkit").removeHandler(handler)


def test_rest_connector_forwards_request_id_and_agent_logs_tool_calls(json_logs):
    seen = []

    def app(req: httpx.Request) -> httpx.Response:
        seen.append(req.headers.get("X-Request-ID"))
        return httpx.Response(200, json=[{"id": 1}])

    with RestConnector("https://api.test", transport=httpx.MockTransport(app)) as api:
        list(api.read("/tickets"))
        with request_context("req-42"):
            list(api.read("/tickets"))
            reads = connector_tools(api, resources=["/tickets"])
            script = [ModelResponse(tool_calls=[call(reads[0].name, resource="/tickets")]),
                      ModelResponse(content="1 ticket")]
            Agent(ScriptedProvider(script), ToolRegistry().add(*reads)).run("count")
    assert seen == [None, "req-42", "req-42"]
    tool_lines = [line for line in json_logs() if line.get("tool")]
    assert tool_lines and tool_lines[0]["request_id"] == "req-42"
    assert tool_lines[0]["status"] == "ok"


# ----- circuit breaker --------------------------------------------------------------
def failing():
    raise ConnectorError("503")


def test_breaker_opens_after_threshold_and_fails_fast():
    clock = Clock()
    b = CircuitBreaker("crm", failure_threshold=3, reset_timeout=30, clock=clock)
    for _ in range(3):
        with pytest.raises(ConnectorError):
            b.call(failing)
    assert b.state == "open"
    calls = []
    clock.t += 10
    with pytest.raises(CircuitOpenError) as err:
        b.call(lambda: calls.append(1))
    assert calls == [] and err.value.retry_after == pytest.approx(20)
    assert "retry in 20s" in str(err.value)


def test_success_resets_the_consecutive_failure_count():
    b = CircuitBreaker(failure_threshold=2)
    with pytest.raises(ConnectorError):
        b.call(failing)
    b.call(lambda: "ok")
    with pytest.raises(ConnectorError):
        b.call(failing)
    assert b.state == "closed" and b.failures == 1


def test_half_open_trial_closes_or_reopens():
    clock = Clock()
    b = CircuitBreaker(failure_threshold=1, reset_timeout=30, clock=clock)
    with pytest.raises(ConnectorError):
        b.call(failing)
    clock.t += 30
    assert b.state == "half_open"
    with pytest.raises(ConnectorError):
        b.call(failing)  # trial failed
    assert b.state == "open"
    clock.t += 30
    b.before_call()  # the one trial slot
    with pytest.raises(CircuitOpenError):
        b.before_call()  # no second concurrent trial
    b.record_success()
    assert b.state == "closed"
    assert b.call(lambda: 5) == 5


def test_ignored_errors_do_not_trip_the_breaker():
    b = CircuitBreaker(failure_threshold=1, ignore=(ValueError,))
    with pytest.raises(ValueError):
        b.call(lambda: (_ for _ in ()).throw(ValueError("bad input")))
    assert b.state == "closed"
    with pytest.raises(ValueError):
        CircuitBreaker(failure_threshold=0)


def test_guarded_connector_wraps_reads_writes_and_passthrough(monkeypatch):
    crm = AcmeCRM()
    crm.seed("contacts", [{"email": "ada@acme.com", "name": "Ada"}])
    healthy = [True]

    def transport(req: httpx.Request) -> httpx.Response:
        if not healthy[0]:
            return httpx.Response(503, json={"error": "down"})
        return crm.transport.handle_request(req)

    monkeypatch.setenv("ACME_TOKEN", "acme-test-token")
    inner = CRMConnector("https://acme.test", token_env="ACME_TOKEN",
                         transport=httpx.MockTransport(transport), sleep=lambda s: None)
    clock = Clock()
    guarded = with_breaker(inner, failure_threshold=2, reset_timeout=60, clock=clock)
    assert guarded.name == inner.name == guarded.breaker.name
    assert [r["email"] for r in guarded.read("contacts")] == ["ada@acme.com"]
    assert guarded.sync("contacts").records  # passthrough to CRMConnector.sync

    healthy[0] = False
    for _ in range(2):
        with pytest.raises(ConnectorError):
            list(guarded.read("contacts"))
    assert guarded.breaker.state == "open"
    with pytest.raises(CircuitOpenError):
        guarded.read("contacts")  # raised at call time, before any HTTP
    with pytest.raises(CircuitOpenError):
        guarded.write("contacts", [{"email": "x@acme.com"}])
    assert guarded.health_check() is False

    # the agent sees a clear message instead of a crash
    tools = ToolRegistry().add(*connector_tools(guarded, resources=["contacts"]))
    read_tool = next(t for t in tools.tools.values() if not t.writes)
    script = [ModelResponse(tool_calls=[call(read_tool.name, resource="contacts")]),
              ModelResponse(content="CRM is down")]
    trace = Agent(ScriptedProvider(script), tools).run("list contacts")
    assert trace.events[0].status == "error" and "circuit is open" in trace.events[0].result

    healthy[0] = True
    clock.t += 60
    assert [r["email"] for r in guarded.read("contacts")] == ["ada@acme.com"]
    assert guarded.breaker.state == "closed"
