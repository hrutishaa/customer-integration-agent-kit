"""M6: the mock Acme CRM over real HTTP (what docker-compose runs) and the deploy files."""
from __future__ import annotations

import json
import socket
import threading
from pathlib import Path

import httpx
import pytest
import yaml

from agentkit.connectors.base import ConnectorError
from agentkit.mock import AcmeCRM
from agentkit.mock.server import MAX_BODY, make_server
from agentkit.scenarios.acme_support import run_demo
from agentkit.scenarios.acme_support.__main__ import main
from agentkit.scenarios.acme_support.data import CRM_SEED
from agentkit.scenarios.acme_support.pipeline import _TOKEN, TOKEN_ENV

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def served():
    """A seeded mock CRM on a free localhost port; yields (base_url, crm)."""
    crm = AcmeCRM(token=_TOKEN)
    for resource, rows in CRM_SEED.items():
        crm.seed(resource, rows)
    server = make_server(crm, "127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", crm
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture(autouse=True)
def demo_token(monkeypatch):
    monkeypatch.setenv(TOKEN_ENV, _TOKEN)


def test_healthz_needs_no_auth_but_api_does(served):
    url, _ = served
    assert httpx.get(f"{url}/healthz").json() == {"ok": True}
    assert httpx.get(f"{url}/v1/contacts").status_code == 401
    ok = httpx.get(f"{url}/v1/contacts", headers={"Authorization": f"Bearer {_TOKEN}"})
    assert ok.status_code == 200
    assert len(ok.json()["data"]) == len(CRM_SEED["contacts"])


def test_idempotent_post_over_http(served):
    url, crm = served
    headers = {"Authorization": f"Bearer {_TOKEN}", "Idempotency-Key": "k-1"}
    body = {"email": "new@example.com", "name": "New"}
    first = httpx.post(f"{url}/v1/contacts", json=body, headers=headers)
    second = httpx.post(f"{url}/v1/contacts", json=body, headers=headers)
    assert first.status_code == second.status_code
    assert first.json() == second.json()
    assert sum(c["email"] == "new@example.com" for c in crm.all("contacts")) == 1


def test_oversized_body_is_refused_before_reading(served):
    url, _ = served
    host, port = url.removeprefix("http://").split(":")
    with socket.create_connection((host, int(port)), timeout=5) as sock:
        sock.sendall(f"POST /v1/contacts HTTP/1.1\r\nHost: x\r\n"
                     f"Content-Length: {MAX_BODY + 1}\r\n\r\n".encode())
        status_line = sock.recv(64).split(b"\r\n", 1)[0]
    assert b" 413 " in status_line


def test_scenario_over_http_matches_in_process(served, tmp_path):
    url, crm = served
    local, _ = run_demo(tmp_path / "local")
    remote, remote_crm = run_demo(tmp_path / "remote", crm_url=url)
    strip = lambda r: {k: v for k, v in r.to_dict().items() if k != "model"}
    assert strip(remote) == strip(local)
    assert remote.agent_writes == 0
    # the new lead really landed in the server's CRM, read back over HTTP
    leads = [c["email"] for c in remote_crm.all("contacts") if c.get("stage") == "lead"]
    assert leads == [c["email"] for c in crm.all("contacts") if c.get("stage") == "lead"]
    assert "jordan@pinecrest.com" in leads  # the unknown requester became a lead


def test_cli_crm_url(served, tmp_path, capsys):
    url, _ = served
    out = tmp_path / "report.json"
    assert main(["--crm-url", url, "--out", str(tmp_path / "w"), "--json", str(out)]) == 0
    counts = json.loads(out.read_text())["counts"]
    assert counts["triaged"] == 5 and counts["agent_writes"] == 0
    assert "CRM leads:" in capsys.readouterr().out


def test_wrong_token_fails_loudly(served, tmp_path, monkeypatch):
    url, _ = served
    monkeypatch.setenv(TOKEN_ENV, "wrong-token")
    with pytest.raises(ConnectorError, match="401"):
        run_demo(tmp_path, crm_url=url, replay=False)


def test_dockerfile_runs_as_non_root_and_compose_is_wired():
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert "\nUSER " in dockerfile and "USER root" not in dockerfile
    assert "COPY .env" not in dockerfile
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    services = compose["services"]
    assert services["mock-crm"]["healthcheck"]
    dep = services["scenario"]["depends_on"]["mock-crm"]
    assert dep["condition"] == "service_healthy"
    assert "--crm-url" in services["scenario"]["command"]
    assert ".env" in (ROOT / ".dockerignore").read_text()
