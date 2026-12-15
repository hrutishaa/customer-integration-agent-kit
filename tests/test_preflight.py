"""M6: preflight checks for a new customer deployment."""
from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest
import yaml

from agentkit.mock import AcmeCRM
from agentkit.mock.server import make_server
from agentkit.preflight import PreflightConfigError, main, run_preflight

ROOT = Path(__file__).resolve().parents[1]
SECRET = "s3cr3t-" + "a" * 40
TOKEN = "preflight-test-token"


@pytest.fixture
def crm_url():
    server = make_server(AcmeCRM(token=TOKEN), "127.0.0.1", 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("CRM_TOKEN", TOKEN)
    monkeypatch.setenv("HOOK_SECRET", SECRET)
    monkeypatch.delenv("HOOK_SECRET_OLD", raising=False)


def write_cfg(tmp_path: Path, crm_url: str, **overrides) -> Path:
    cfg = {
        "customer": "Test Co",
        "env": {"required": ["CRM_TOKEN", "HOOK_SECRET"]},
        "webhooks": {"helpdesk": {"secret_env": "HOOK_SECRET"}},
        "connectors": {
            "crm": {"type": "crm", "base_url": crm_url, "token_env": "CRM_TOKEN"},
            "exports": {"type": "csv", "root": str(ROOT / "deploy" / "samples")},
        },
        "mappings": [{"file": str(ROOT / "examples" / "contacts.yaml"),
                      "sample": str(ROOT / "deploy" / "samples" / "contacts_export.csv"),
                      "max_reject_rate": 0.2}],
        "outputs": [str(tmp_path / "run" / "exports")],
    }
    cfg.update(overrides)
    path = tmp_path / "deploy.yaml"
    path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    return path


def by_name(report):
    return {(c.group, c.name): c for c in report.checks}


def test_healthy_deployment_is_ready(tmp_path, crm_url, env):
    report = run_preflight(write_cfg(tmp_path, crm_url))
    assert report.ok, report.text()
    checks = by_name(report)
    assert checks[("connector", "crm")].status == "pass"
    assert checks[("webhook", "helpdesk")].detail == f"HOOK_SECRET set, {len(SECRET)} chars"
    # one row in the sample has no email: under the 20% limit, so a warning with the fix
    mapping = checks[("mapping", "contacts")]
    assert mapping.status == "warn"
    assert "5/6 rows mapped" in mapping.detail and "record 4, field 'email'" in mapping.detail


def test_secrets_never_appear_in_the_report(tmp_path, crm_url, env):
    report = run_preflight(write_cfg(tmp_path, crm_url))
    out = report.text() + json.dumps(report.to_dict())
    assert SECRET not in out and TOKEN not in out


def test_missing_env_fails_every_dependent_check(tmp_path, crm_url, monkeypatch):
    monkeypatch.delenv("CRM_TOKEN", raising=False)
    monkeypatch.delenv("HOOK_SECRET", raising=False)
    report = run_preflight(write_cfg(tmp_path, crm_url))
    checks = by_name(report)
    assert not report.ok
    assert checks[("env", "CRM_TOKEN")].status == "fail"
    assert checks[("webhook", "helpdesk")].status == "fail"
    assert "CRM_TOKEN is not set" in checks[("connector", "crm")].detail


@pytest.mark.parametrize("value, needle", [("changeme", "placeholder"), ("short", "5 chars")])
def test_weak_webhook_secret_fails(tmp_path, crm_url, env, monkeypatch, value, needle):
    monkeypatch.setenv("HOOK_SECRET", value)
    check = by_name(run_preflight(write_cfg(tmp_path, crm_url)))[("webhook", "helpdesk")]
    assert check.status == "fail" and needle in check.detail


def test_rotation_without_previous_secret_warns(tmp_path, crm_url, env):
    hooks = {"helpdesk": {"secret_env": "HOOK_SECRET", "previous_secret_env": "HOOK_SECRET_OLD"}}
    report = run_preflight(write_cfg(tmp_path, crm_url, webhooks=hooks))
    assert by_name(report)[("webhook", "helpdesk rotation")].status == "warn"
    assert report.ok


def test_literal_secret_in_config_fails(tmp_path, crm_url, env):
    conns = {"crm": {"type": "crm", "base_url": crm_url, "token_env": "CRM_TOKEN",
                     "api_token": "abc123"}}
    check = by_name(run_preflight(write_cfg(tmp_path, crm_url, connectors=conns)))[
        ("config", "no literal secrets")]
    assert check.status == "fail" and "connectors.crm.api_token" in check.detail
    assert "abc123" not in check.detail


def test_wrong_token_or_dead_host_fails_connector(tmp_path, crm_url, env, monkeypatch):
    monkeypatch.setenv("CRM_TOKEN", "wrong")
    assert by_name(run_preflight(write_cfg(tmp_path, crm_url)))[("connector", "crm")].status == "fail"
    monkeypatch.setenv("CRM_TOKEN", TOKEN)
    dead = write_cfg(tmp_path, "http://127.0.0.1:9")
    assert by_name(run_preflight(dead))[("connector", "crm")].status == "fail"


def test_offline_skips_network_checks(tmp_path, env):
    report = run_preflight(write_cfg(tmp_path, "http://127.0.0.1:9"), offline=True)
    check = by_name(report)[("connector", "crm")]
    assert check.status == "warn" and "skipped" in check.detail
    assert report.ok


def test_mapping_over_reject_limit_fails(tmp_path, crm_url, env):
    maps = [{"file": str(ROOT / "examples" / "contacts.yaml"),
             "sample": str(ROOT / "deploy" / "samples" / "contacts_export.csv")}]
    check = by_name(run_preflight(write_cfg(tmp_path, crm_url, mappings=maps)))[
        ("mapping", "contacts")]
    assert check.status == "fail" and "limit 0%" in check.detail


def test_unwritable_output_fails(tmp_path, crm_url, env):
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x")
    report = run_preflight(write_cfg(tmp_path, crm_url, outputs=[str(blocker / "exports")]))
    assert by_name(report)[("output", str(blocker / "exports"))].status == "fail"


def test_bad_config_is_exit_2(tmp_path, capsys):
    bad = tmp_path / "bad.yaml"
    bad.write_text("customer: X\nconnectors:\n  crm: {type: ftp}\n")
    with pytest.raises(PreflightConfigError, match="type must be one of"):
        run_preflight(bad)
    assert main([str(bad)]) == 2
    assert main([str(tmp_path / "missing.yaml")]) == 2
    assert "cannot read deployment file" in capsys.readouterr().err


def test_cli_exit_codes_and_json(tmp_path, crm_url, env, monkeypatch):
    cfg = write_cfg(tmp_path, crm_url)
    out = tmp_path / "pf.json"
    assert main([str(cfg), "--json", str(out)]) == 0
    data = json.loads(out.read_text())
    assert data["ok"] is True and data["counts"]["fail"] == 0
    monkeypatch.delenv("HOOK_SECRET")
    assert main([str(cfg)]) == 1


def test_shipped_example_deployment_file(env, monkeypatch):
    monkeypatch.setenv("AGENTKIT_DEMO_CRM_TOKEN", TOKEN)
    monkeypatch.setenv("ACME_WEBHOOK_SECRET", SECRET)
    report = run_preflight(ROOT / "deploy" / "acme.example.yaml", offline=True)
    assert report.customer == "Acme Outdoor Co."
    assert report.ok, report.text()
