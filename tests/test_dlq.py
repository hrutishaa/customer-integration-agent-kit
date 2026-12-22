"""M7: dead-letter queue, replay, and the dlq CLI."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from agentkit import (
    ConnectorError,
    CRMConnector,
    DeadLetterQueue,
    Mapper,
    RetryPolicy,
    __version__,
    request_context,
    with_breaker,
)
from agentkit.dlq import main
from agentkit.mock import AcmeCRM
from agentkit.mock.server import make_server
from agentkit.reliability.dlq import (
    DEMO_BEARER,
    DEMO_PASSWORD,
    DEMO_SECRET,
    DEMO_TOKEN,
    demo_snapshot,
)

ROOT = Path(__file__).resolve().parents[1]
SECRETS = (
    "sk-live-XYZ-dlq",
    "p@ss-dlq-unique",
    "tok-dlq-unique",
    "sec-dlq-unique",
    "Bearer abc-dlq-unique",
    "key-dlq-unique",
)


class Clock:
    def __init__(self) -> None:
        self.t = datetime(2026, 1, 1, tzinfo=UTC)

    def __call__(self) -> datetime:
        now = self.t
        self.t += timedelta(seconds=5)
        return now


def _payload() -> dict:
    return {
        "api_key": SECRETS[0],
        "password": SECRETS[1],
        "token": SECRETS[2],
        "client_secret": SECRETS[3],
        "headers": {"Authorization": SECRETS[4], "X-Api-Key": SECRETS[5], "X-Request-ID": "r1"},
        "note": "keep me",
        "records": [{"email": "ada@acme.example", "api_key": SECRETS[0]}],
    }


def _on_disk(path: Path) -> bytes:
    names = [path, Path(str(path) + "-wal"), Path(str(path) + "-shm")]
    return b"".join(item.read_bytes() for item in names if item.exists())


def _run(argv: list[str], capsys) -> tuple[int, str, str]:
    code = main(argv)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


# ----- store -----------------------------------------------------------------
def test_enqueue_redacts_secrets_before_they_touch_disk(tmp_path):
    db = tmp_path / "dlq.db"
    payload = _payload()
    with DeadLetterQueue(db) as queue:
        rec = queue.enqueue("crm", "write", payload, RuntimeError("boom"))
    assert payload["api_key"] == SECRETS[0]  # the caller's dict is left alone
    assert rec.payload["api_key"] == "[redacted]"
    assert rec.payload["password"] == "[redacted]"
    assert rec.payload["token"] == "[redacted]"
    assert rec.payload["client_secret"] == "[redacted]"
    assert rec.payload["headers"]["Authorization"] == "[redacted]"
    assert rec.payload["headers"]["X-Api-Key"] == "[redacted]"
    assert rec.payload["headers"]["X-Request-ID"] == "r1"
    assert rec.payload["note"] == "keep me"
    assert rec.payload["records"][0]["api_key"] == "[redacted]"
    assert rec.attempts == 1 and rec.status == "pending" and rec.replayed_at is None
    blob = _on_disk(db)
    for secret in SECRETS:
        assert secret.encode() not in blob
    assert b"[redacted]" in blob and b"keep me" in blob


def test_idempotency_key_updates_the_pending_row(tmp_path):
    clock = Clock()
    queue = DeadLetterQueue(tmp_path / "dlq.db", clock=clock)
    first = queue.enqueue(
        "crm", "write", {"n": 1, "api_key": "one"}, RuntimeError("503"), idempotency_key="job-1"
    )
    second = queue.enqueue(
        "crm", "write", {"n": 2, "api_key": "two"}, ConnectorError("still down"),
        idempotency_key="job-1",
    )
    assert second.id == first.id
    assert second.attempts == 2
    assert second.error_type == "ConnectorError" and second.error_message == "still down"
    assert second.payload == {"api_key": "[redacted]", "n": 2}
    assert second.created_at == first.created_at
    assert second.last_attempt_at > first.last_attempt_at
    assert queue.stats()["total"] == 1

    queue.replay(lambda _rec: None, ids=[first.id])
    third = queue.enqueue(
        "crm", "write", {"n": 3}, RuntimeError("again"), idempotency_key="job-1"
    )
    assert third.id != first.id and third.attempts == 1 and third.status == "pending"
    assert queue.get(first.id).status == "replayed"  # type: ignore[union-attr]
    queue.close()


def test_list_filters_stats_and_reopen(tmp_path):
    db = tmp_path / "dlq.db"
    with DeadLetterQueue(db) as queue:
        queue.enqueue("crm", "write", {"n": 1}, RuntimeError("a"))
        queue.enqueue("webhook", "ticket.created", {"n": 2}, RuntimeError("b"))
        kept = queue.enqueue("mapping", "contacts", {"n": 3}, ValueError("c"))
        queue.discard(kept.id, reason="bad export")
        assert queue.get("missing") is None
        assert [rec.source for rec in queue.list(source="crm")] == ["crm"]
        assert [rec.status for rec in queue.list(status="discarded")] == ["discarded"]
        assert len(queue.list(limit=1)) == 1
        stats = queue.stats()
    assert stats == {
        "total": 3,
        "by_status": {"pending": 2, "replayed": 0, "discarded": 1},
        "by_source": {"crm": 1, "mapping": 1, "webhook": 1},
    }
    with DeadLetterQueue(db) as again:
        assert again.stats()["total"] == 3


def test_replay_success_partial_failure_and_dry_run():
    queue = DeadLetterQueue(clock=Clock())
    ok = queue.enqueue("crm", "write", {"ok": True}, RuntimeError("503"))
    bad = queue.enqueue("crm", "write", {"fail": True}, RuntimeError("503"))
    calls: list[str] = []

    def explode(rec):
        raise AssertionError(f"dry run called the handler for {rec.id}")

    preview = queue.replay(explode, dry_run=True)
    assert preview.dry_run and preview.ok and calls == []
    assert [rec.id for rec in preview.inspected] == [ok.id, bad.id]
    assert queue.get(ok.id).attempts == 1  # type: ignore[union-attr]
    assert queue.get(ok.id).status == "pending"  # type: ignore[union-attr]

    def handler(rec):
        calls.append(rec.id)
        if rec.payload.get("fail"):
            raise RuntimeError("still down")

    result = queue.replay(handler)
    assert result.succeeded == [ok.id]
    assert [(item.id, item.error_type, item.error_message) for item in result.failed] == [
        (bad.id, "RuntimeError", "still down")
    ]
    assert not result.ok
    done, pending = queue.get(ok.id), queue.get(bad.id)
    assert done is not None and done.status == "replayed" and done.replayed_at
    assert pending is not None and pending.status == "pending" and pending.attempts == 2
    assert pending.error_message == "still down"
    assert calls == [ok.id, bad.id]

    again = queue.replay(lambda rec: calls.append("nope"), ids=[ok.id])
    assert again.succeeded == [] and again.failed == []
    assert again.skipped[0].id == ok.id and "replayed" in again.skipped[0].reason
    assert calls == [ok.id, bad.id]
    assert queue.get(ok.id).status == "replayed"  # type: ignore[union-attr]
    queue.close()


def test_discard_pending_and_reject_missing_or_replayed():
    queue = DeadLetterQueue()
    rec = queue.enqueue("crm", "write", {"n": 1}, RuntimeError("x"))
    discarded = queue.discard(rec.id, reason="  customer will resend  ")
    assert discarded.status == "discarded"
    assert discarded.discard_reason == "customer will resend"
    with pytest.raises(KeyError):
        queue.discard("missing", reason="nope")
    with pytest.raises(ValueError, match="already discarded"):
        queue.discard(rec.id, reason="again")
    other = queue.enqueue("crm", "write", {"n": 2}, RuntimeError("x"))
    queue.replay(lambda _rec: None, ids=[other.id])
    with pytest.raises(ValueError, match="already replayed"):
        queue.discard(other.id, reason="too late")
    with pytest.raises(ValueError, match="reason"):
        queue.discard(other.id, reason="  ")
    queue.close()


def test_request_id_comes_from_the_active_context():
    queue = DeadLetterQueue()
    assert queue.enqueue("agent", "tool", {"n": 1}, RuntimeError("x")).request_id is None
    with request_context("req-dlq-1", customer="acme"):
        from_context = queue.enqueue("agent", "tool", {"n": 2}, RuntimeError("x"))
        explicit = queue.enqueue("agent", "tool", {"n": 3}, RuntimeError("x"), request_id="req-explicit")
    assert from_context.request_id == "req-dlq-1"
    assert explicit.request_id == "req-explicit"
    queue.close()


def test_enqueue_is_safe_across_threads(tmp_path):
    queue = DeadLetterQueue(tmp_path / "dlq.db")
    threads = [
        threading.Thread(
            target=lambda i=i: queue.enqueue(
                "crm", "write", {"n": i}, RuntimeError("x"), idempotency_key=f"k{i}"
            )
        )
        for i in range(20)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert queue.stats()["total"] == 20

    clash = [
        threading.Thread(
            target=lambda: queue.enqueue(
                "crm", "write", {"n": 1}, RuntimeError("x"), idempotency_key="same"
            )
        )
        for _ in range(12)
    ]
    for thread in clash:
        thread.start()
    for thread in clash:
        thread.join()
    rows = [rec for rec in queue.list(limit=100) if rec.idempotency_key == "same"]
    assert len(rows) == 1 and rows[0].attempts == 12
    queue.close()


def test_replay_requires_a_handler_unless_dry_run():
    queue = DeadLetterQueue()
    queue.enqueue("crm", "write", {"n": 1}, RuntimeError("x"))
    with pytest.raises(ValueError, match="handler"):
        queue.replay(None)
    with pytest.raises(KeyError):
        queue.replay(lambda _rec: None, ids=["missing"])
    queue.close()


# ----- integrations ----------------------------------------------------------
def test_breaker_captures_failed_writes_not_reads(tmp_path, monkeypatch):
    crm = AcmeCRM()
    crm.seed("contacts", [{"email": "ada@acme.example", "name": "Ada"}])

    reads = {"n": 0}

    def transport(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if req.method == "GET" and path.endswith("/contacts"):
            reads["n"] += 1
            if reads["n"] == 1:
                return httpx.Response(503, json={"error": "unavailable"})
        if req.method in {"POST", "PATCH"}:
            return httpx.Response(503, json={"error": "unavailable"})
        return crm.transport.handle_request(req)

    monkeypatch.setenv("ACME_TOKEN", "acme-test-token")
    inner = CRMConnector(
        "https://acme.test",
        token_env="ACME_TOKEN",
        transport=httpx.MockTransport(transport),
        retry=RetryPolicy(max_attempts=1),
        sleep=lambda _s: None,
    )
    queue = DeadLetterQueue(tmp_path / "dlq.db")
    guarded = with_breaker(inner, dlq=queue, failure_threshold=3, reset_timeout=60)
    with pytest.raises(ConnectorError):
        list(guarded.read("contacts"))
    assert queue.stats()["total"] == 0  # a failed read is not dead-lettered

    secret_row = {"email": "new@acme.example", "name": "New", "api_token": "sekrit-write"}
    for _ in range(2):
        with pytest.raises(ConnectorError, match="503"):
            guarded.write("contacts", [secret_row], upsert_on="email")
    with pytest.raises(ConnectorError, match="circuit is open"):
        guarded.write("contacts", [dict(secret_row)], upsert_on="email")

    rows = queue.list()
    assert len(rows) == 1
    rec = rows[0]
    assert rec.source == "crm" and rec.operation == "write" and rec.attempts == 3
    assert rec.error_type == "CircuitOpenError"
    assert rec.payload["records"][0]["api_token"] == "[redacted]"
    assert b"sekrit-write" not in _on_disk(tmp_path / "dlq.db")
    assert secret_row["api_token"] == "sekrit-write"
    queue.close()
    inner.close()


def test_mapping_apply_captures_only_rejected_rows():
    mapper = Mapper({
        "name": "contacts",
        "fields": {
            "email": {"from": "Email", "required": True},
            "amount": {"from": "Amount", "cast": "float"},
        },
    })
    rows = [
        {"Email": "ada@acme.example", "Amount": "1", "api_key": "should-not-be-stored"},
        {"Email": "", "Amount": "nope", "password": "hunter2-map", "api_key": "k-map"},
    ]
    queue = DeadLetterQueue()
    result = mapper.apply(rows, dlq=queue)
    assert len(result.records) == 1 and len(result.skipped) == 1
    letters = queue.list(source="mapping")
    assert len(letters) == 1
    letter = letters[0]
    assert letter.operation == "contacts"
    assert "email:" in letter.error_message and "amount:" in letter.error_message
    assert letter.payload["row"]["password"] == "[redacted]"
    assert letter.payload["row"]["api_key"] == "[redacted]"
    stored = json.dumps(letter.to_dict())
    assert "hunter2-map" not in stored and "k-map" not in stored
    assert "should-not-be-stored" not in stored
    again = mapper.apply(rows, dlq=queue)
    assert len(again.skipped) == 1
    assert queue.list(source="mapping")[0].attempts == 2
    assert mapper.apply(rows).records  # omitting dlq still maps, and adds nothing
    assert queue.stats()["total"] == 1
    queue.close()


# ----- CLI -------------------------------------------------------------------
def test_cli_list_inspect_stats_and_discard(tmp_path, capsys):
    db = tmp_path / "dlq.db"
    queue = DeadLetterQueue(db)
    rec = queue.enqueue(
        "crm", "write", {"api_key": SECRETS[0], "note": "visible"}, RuntimeError("HTTP 503")
    )
    queue.close()

    code, out, _err = _run(["list", "--db", str(db), "--status", "pending", "--json"], capsys)
    assert code == 0
    listed = json.loads(out)["records"]
    assert listed[0]["id"] == rec.id and SECRETS[0] not in out

    code, out, _err = _run(["inspect", "--db", str(db), rec.id, "--json"], capsys)
    assert code == 0 and json.loads(out)["payload"]["api_key"] == "[redacted]"

    code, out, _err = _run(["stats", "--db", str(db)], capsys)
    assert code == 0 and "pending 1" in out and "total: 1" in out

    code, out, err = _run(["inspect", "--db", str(db), "missing"], capsys)
    assert code == 1 and "missing" in err and out == ""

    code, out, _err = _run(
        ["discard", "--db", str(db), rec.id, "--reason", "poison payload", "--json"], capsys
    )
    assert code == 0 and json.loads(out)["status"] == "discarded"

    code, _out, err = _run(
        ["discard", "--db", str(db), rec.id, "--reason", "again"], capsys
    )
    assert code == 1 and "already discarded" in err


def test_cli_dry_run_and_demo_replay(tmp_path, capsys):
    db = tmp_path / "dlq.db"
    code, out, _err = _run(["replay", "--db", str(db), "--demo", "--dry-run", "--json"], capsys)
    assert code == 0
    preview = json.loads(out)
    assert preview["dry_run"] is True and preview["succeeded"] == [] and len(preview["inspected"]) == 5
    for secret in (DEMO_SECRET, DEMO_BEARER, DEMO_PASSWORD, DEMO_TOKEN):
        assert secret not in out
    assert DeadLetterQueue(db).stats()["by_status"]["pending"] == 5

    code, out, _err = _run(["replay", "--db", str(db), "--demo", "--json"], capsys)
    assert code == 1
    result = json.loads(out)
    assert len(result["succeeded"]) == 3 and len(result["failed"]) == 2
    for secret in (DEMO_SECRET, DEMO_BEARER, DEMO_PASSWORD, DEMO_TOKEN):
        assert secret not in out and secret.encode() not in _on_disk(db)
    pending = json.loads(_run(
        ["list", "--db", str(db), "--status", "pending", "--json"], capsys
    )[1])["records"]
    assert {rec["idempotency_key"] for rec in pending} == {
        "demo:crm:poison", "demo:mapping:contacts:4"
    }
    assert all(rec["attempts"] == 2 for rec in pending)


def test_cli_replay_against_crm_url(tmp_path, monkeypatch, capsys):
    crm = AcmeCRM(token="acme-demo-token")
    server = make_server(crm, "127.0.0.1", 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    db = tmp_path / "dlq.db"
    try:
        with DeadLetterQueue(db) as queue:
            queue.enqueue(
                "crm",
                "write",
                {
                    "resource": "contacts",
                    "records": [{"email": "ada@acme.example", "name": "Ada"}],
                    "upsert_on": "email",
                },
                ConnectorError("HTTP 503"),
            )
        monkeypatch.delenv("ACME_CRM_TOKEN", raising=False)
        monkeypatch.delenv("AGENTKIT_DEMO_CRM_TOKEN", raising=False)
        code, out, _err = _run(["replay", "--db", str(db), "--crm-url", url, "--json"], capsys)
        assert code == 0 and json.loads(out)["ok"] is True
        assert any(row["email"] == "ada@acme.example" for row in crm.all("contacts"))
        assert os.environ.get("ACME_CRM_TOKEN") is None
    finally:
        server.shutdown()
        server.server_close()


def test_cli_rejects_bad_arguments(tmp_path, capsys):
    db = tmp_path / "dlq.db"
    DeadLetterQueue(db).close()
    with pytest.raises(SystemExit) as exc:
        main(["list", "--db", str(db), "--status", "bogus"])
    assert exc.value.code == 2
    code, _out, err = _run(["replay", "--db", str(db)], capsys)
    assert code == 2 and "--dry-run" in err
    code, _out, err = _run(
        ["replay", "--db", str(db), "--demo", "--crm-url", "http://127.0.0.1"], capsys
    )
    assert code == 2 and "not both" in err
    missing = tmp_path / "nope" / "dlq.db"
    with pytest.raises(SystemExit) as exc:
        main(["stats", "--db", str(missing)])
    assert exc.value.code == 2


def test_module_entrypoint_stats(tmp_path):
    db = tmp_path / "dlq.db"
    DeadLetterQueue(db).close()
    proc = subprocess.run(
        [sys.executable, "-m", "agentkit.dlq", "stats", "--db", str(db), "--json"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert json.loads(proc.stdout)["total"] == 0


def test_published_demo_json_matches_seed_and_hides_secrets():
    published_path = ROOT / "docs" / "dlq-results.json"
    published = json.loads(published_path.read_text(encoding="utf-8"))
    assert published == demo_snapshot()
    raw = published_path.read_text(encoding="utf-8")
    for secret in (DEMO_SECRET, DEMO_BEARER, DEMO_PASSWORD, DEMO_TOKEN):
        assert secret not in raw
    assert "[redacted]" in raw
    html = (ROOT / "docs" / "index.html").read_text(encoding="utf-8")
    js = (ROOT / "docs" / "app.js").read_text(encoding="utf-8")
    for marker in ("1 · Source", "6 · Evals", "7 · Sample", "8 · Deployment", "9 · Dead-Letter"):
        assert marker in html
    assert "dlqReplay" in js and "dlqDiscard" in js and "dlq-results.json" in js


def test_version_is_0_9_0():
    assert __version__ == "0.9.0"
