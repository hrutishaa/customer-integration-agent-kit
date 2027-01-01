"""M8: per-tenant config and secrets isolation."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from agentkit.connectors.webhook import WebhookError, sign
from agentkit.reliability.logs import configure_logging
from agentkit.tenants import (
    TenantError,
    check_isolation,
    demo_snapshot,
    load_tenants,
    main,
    merge_reports,
    probe_isolation,
)

ROOT = Path(__file__).resolve().parents[1]
GOOD = ROOT / "deploy" / "tenants.example.yaml"
BROKEN = ROOT / "deploy" / "tenants.broken.example.yaml"


def by_name(report):
    return {(c.group, c.name): c for c in report.checks}


def write_registry(tmp_path: Path, tenants: dict, configs: dict[str, dict]) -> Path:
    for name, cfg in configs.items():
        (tmp_path / name).write_text(yaml.safe_dump(cfg), encoding="utf-8")
    path = tmp_path / "tenants.yaml"
    path.write_text(yaml.safe_dump({"tenants": tenants}), encoding="utf-8")
    return path


def tenant_cfg(tenant: str, prefix: str, state: str, **extra) -> dict:
    cfg = {
        "customer": tenant.title(),
        "tenant": tenant,
        "env": {"required": [f"{prefix}CRM_TOKEN", f"{prefix}WEBHOOK_SECRET"]},
        "webhooks": {"helpdesk": {"secret_env": f"{prefix}WEBHOOK_SECRET"}},
        "connectors": {
            "crm": {"type": "crm", "base_url": "http://127.0.0.1:9",
                    "token_env": f"{prefix}CRM_TOKEN"},
            "exports": {"type": "csv", "root": f"{state}/exports"},
        },
        "outputs": [f"{state}/exports"],
    }
    cfg.update(extra)
    return cfg


def two_tenants(tmp_path: Path, **overrides) -> Path:
    tenants = {
        "acme": {"name": "Acme", "env_prefix": "ACME_",
                 "state_dir": "state/acme", "config": "acme.yaml"},
        "northwind": {"name": "Northwind", "env_prefix": "NORTHWIND_",
                      "state_dir": "state/northwind", "config": "northwind.yaml"},
    }
    configs = {
        "acme.yaml": tenant_cfg("acme", "ACME_", "state/acme"),
        "northwind.yaml": tenant_cfg("northwind", "NORTHWIND_", "state/northwind"),
    }
    for key, value in overrides.items():
        if key in tenants:
            tenants[key].update(value)
        elif key in configs:
            configs[key].update(value)
    return write_registry(tmp_path, tenants, configs)


def test_load_shipped_registry():
    registry = load_tenants(GOOD)
    assert registry.ids() == ["acme", "northwind"]
    acme = registry["acme"]
    assert acme.env_prefix == "ACME_"
    assert acme.config["tenant"] == "acme"
    assert registry["northwind"].webhook_secret_envs() == ["NORTHWIND_WEBHOOK_SECRET"]


def test_unknown_tenant():
    with pytest.raises(TenantError, match="unknown tenant"):
        load_tenants(GOOD)["initech"]


def test_secret_reads_only_prefixed_var(tmp_path, monkeypatch):
    registry = load_tenants(two_tenants(tmp_path))
    monkeypatch.setenv("ACME_CRM_TOKEN", "acme-token-value")
    monkeypatch.setenv("NORTHWIND_CRM_TOKEN", "northwind-token-value")
    monkeypatch.setenv("CRM_TOKEN", "shared-token-must-not-be-used")
    acme = registry["acme"]
    assert acme.secret("CRM_TOKEN") == "acme-token-value"
    assert acme.secret("ACME_CRM_TOKEN") == "acme-token-value"
    with pytest.raises(TenantError, match="belongs to another tenant"):
        acme.secret("NORTHWIND_CRM_TOKEN")
    with pytest.raises(TenantError, match="ACME_MISSING is not set"):
        acme.secret("MISSING")


def test_secret_error_never_includes_the_value(tmp_path, monkeypatch):
    registry = load_tenants(two_tenants(tmp_path))
    monkeypatch.setenv("ACME_CRM_TOKEN", "super-secret-token-value")
    status = registry["acme"].secret_status("CRM_TOKEN")
    assert "super-secret-token-value" not in status
    assert "set, 24 chars" in status


def test_path_traversal_is_rejected(tmp_path):
    acme = load_tenants(two_tenants(tmp_path))["acme"]
    acme.ensure_state()
    inside = acme.path("exports", "contacts.csv")
    assert acme.state_dir in inside.parents
    with pytest.raises(TenantError, match="escapes"):
        acme.path("..", "northwind", "idempotency.db")
    with pytest.raises(TenantError, match="escapes"):
        acme.path("/etc/passwd")


def test_webhook_from_one_tenant_is_rejected_by_the_other(tmp_path, monkeypatch):
    registry = load_tenants(two_tenants(tmp_path))
    monkeypatch.setenv("ACME_WEBHOOK_SECRET", "a" * 32)
    monkeypatch.setenv("NORTHWIND_WEBHOOK_SECRET", "b" * 32)
    body = b'{"id":"evt_1","type":"ticket.created"}'
    header = sign("a" * 32, body)
    registry["acme"].webhook_receiver().verify(body, {"X-Signature": header})
    with pytest.raises(WebhookError, match="invalid signature"):
        registry["northwind"].webhook_receiver().verify(body, {"X-Signature": header})


def test_idempotency_and_csv_are_per_tenant(tmp_path):
    registry = load_tenants(two_tenants(tmp_path))
    acme, north = registry["acme"], registry["northwind"]
    acme.idempotency_store().run("evt_1", lambda: {"who": "acme"})
    assert north.idempotency_store().get("evt_1") is None
    acme.csv().write("contacts", [{"email": "ada@acme.test"}], append=False)
    with pytest.raises(Exception, match="no such resource"):
        list(north.csv().read("contacts"))
    north.csv().write("contacts", [{"email": "nora@northwind.test"}], append=False)
    assert [r["email"] for r in acme.csv().read("contacts")] == ["ada@acme.test"]


def test_bind_puts_tenant_on_log_lines(tmp_path):
    import io
    buf = io.StringIO()
    configure_logging(stream=buf)
    acme = load_tenants(two_tenants(tmp_path))["acme"]
    import logging
    with acme.bind(job="sync"):
        logging.getLogger("agentkit").info("hello")
    line = json.loads(buf.getvalue().splitlines()[-1])
    assert line["tenant"] == "acme" and line["job"] == "sync"


def test_shipped_registry_is_isolated():
    report = check_isolation(load_tenants(GOOD))
    assert report.ok, report.text()
    checks = by_name(report)
    assert checks[("acme", "prefixed env")].status == "pass"
    assert checks[("northwind", "state dir")].status == "pass"


def test_probe_on_shipped_registry():
    report = probe_isolation(load_tenants(GOOD))
    assert report.ok, report.text()
    assert any(c.name == "webhook acme->northwind" and c.status == "pass" for c in report.checks)


def test_probe_restores_environment(monkeypatch):
    monkeypatch.setenv("ACME_WEBHOOK_SECRET", "keep-me-" + "x" * 24)
    probe_isolation(load_tenants(GOOD))
    import os
    assert os.environ["ACME_WEBHOOK_SECRET"].startswith("keep-me-")


def test_shared_prefix_fails(tmp_path):
    path = two_tenants(tmp_path, northwind={"env_prefix": "ACME_"})
    report = check_isolation(load_tenants(path))
    assert not report.ok
    assert "already used" in by_name(report)[("northwind", "env prefix")].detail


def test_shared_state_dir_fails(tmp_path):
    path = two_tenants(tmp_path, northwind={"state_dir": "state/acme"})
    # northwind config still points csv/outputs at state/northwind, so also rewrite config
    cfg = tenant_cfg("northwind", "NORTHWIND_", "state/acme")
    (tmp_path / "northwind.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    report = check_isolation(load_tenants(path))
    assert not report.ok
    assert "overlaps" in by_name(report)[("northwind", "state dir")].detail


def test_nested_state_dir_fails(tmp_path):
    path = two_tenants(tmp_path, northwind={"state_dir": "state/acme/nested"})
    cfg = tenant_cfg("northwind", "NORTHWIND_", "state/acme/nested")
    (tmp_path / "northwind.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    report = check_isolation(load_tenants(path))
    assert not report.ok
    assert by_name(report)[("northwind", "state dir")].status == "fail"


def test_unprefixed_env_in_config_fails(tmp_path):
    path = two_tenants(tmp_path)
    cfg = tenant_cfg("acme", "ACME_", "state/acme")
    cfg["connectors"]["crm"]["token_env"] = "CRM_API_TOKEN"
    cfg["env"]["required"] = ["CRM_API_TOKEN", "ACME_WEBHOOK_SECRET"]
    (tmp_path / "acme.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    report = check_isolation(load_tenants(path))
    detail = by_name(report)[("acme", "prefixed env")].detail
    assert by_name(report)[("acme", "prefixed env")].status == "fail"
    assert "CRM_API_TOKEN" in detail


def test_csv_root_outside_state_dir_fails(tmp_path):
    path = two_tenants(tmp_path)
    cfg = tenant_cfg("acme", "ACME_", "state/acme")
    cfg["connectors"]["exports"]["root"] = "state/northwind/exports"
    (tmp_path / "acme.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    report = check_isolation(load_tenants(path))
    assert by_name(report)[("acme", "paths in state dir")].status == "fail"


def test_literal_secret_in_tenant_config_fails(tmp_path):
    path = two_tenants(tmp_path)
    cfg = tenant_cfg("acme", "ACME_", "state/acme")
    cfg["connectors"]["crm"]["api_token"] = "abc123"
    (tmp_path / "acme.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    check = by_name(check_isolation(load_tenants(path)))[("acme", "no literal secrets")]
    assert check.status == "fail" and "abc123" not in check.detail


def test_broken_example_fails():
    report = check_isolation(load_tenants(BROKEN))
    assert not report.ok
    text = report.text()
    assert "CRM_API_TOKEN" in text
    assert "overlaps" in text


def test_secrets_never_appear_in_reports(tmp_path, monkeypatch):
    path = two_tenants(tmp_path)
    monkeypatch.setenv("ACME_CRM_TOKEN", "acme-live-token-value")
    monkeypatch.setenv("ACME_WEBHOOK_SECRET", "acme-live-webhook-secret-value-32")
    monkeypatch.setenv("NORTHWIND_CRM_TOKEN", "north-live-token-value")
    monkeypatch.setenv("NORTHWIND_WEBHOOK_SECRET", "north-live-webhook-secret-value32")
    registry = load_tenants(path)
    report = merge_reports("t", check_isolation(registry), probe_isolation(registry))
    blob = report.text() + json.dumps(report.to_dict())
    for secret in ("acme-live-token-value", "acme-live-webhook-secret-value-32",
                   "north-live-token-value", "north-live-webhook-secret-value32"):
        assert secret not in blob


def test_probe_secrets_are_not_logged(monkeypatch):
    known = {"n": 0}

    def fake_hex(n):
        known["n"] += 1
        return f"{known['n']:02d}" + ("ab" * n)[: n * 2 - 2]

    monkeypatch.setattr("agentkit.tenants.secrets.token_hex", fake_hex)
    report = probe_isolation(load_tenants(GOOD))
    blob = report.text() + json.dumps(report.to_dict())
    assert "01" + ("ab" * 32)[:62] not in blob
    assert report.ok, report.text()


def test_cli_list_check_and_exit_codes(tmp_path, capsys):
    assert main(["list", str(GOOD)]) == 0
    out = capsys.readouterr().out
    assert "ACME_" in out and "NORTHWIND_" in out
    assert main(["check", str(GOOD), "--probe"]) == 0
    assert main(["check", str(BROKEN)]) == 1
    assert main(["check", str(tmp_path / "missing.yaml")]) == 2
    assert "cannot read" in capsys.readouterr().err
    bad = tmp_path / "bad.yaml"
    bad.write_text("tenants: []\n")
    assert main(["check", str(bad)]) == 2


def test_cli_json(tmp_path):
    out = tmp_path / "iso.json"
    assert main(["check", str(GOOD), "--json", str(out)]) == 0
    data = json.loads(out.read_text())
    assert data["ok"] is True and data["counts"]["fail"] == 0


def test_bad_registry_shapes(tmp_path):
    empty = tmp_path / "empty.yaml"
    empty.write_text("customer: X\n")
    with pytest.raises(TenantError, match="tenants"):
        load_tenants(empty)
    missing = tmp_path / "missing-fields.yaml"
    missing.write_text("tenants:\n  acme: {name: Acme}\n")
    with pytest.raises(TenantError, match="config and state_dir"):
        load_tenants(missing)


def test_published_demo_results_are_up_to_date():
    published = json.loads((ROOT / "docs" / "tenant-results.json").read_text())
    assert published == demo_snapshot(), (
        "re-run: python -m agentkit.tenants demo --json docs/tenant-results.json")


def test_demo_cli_writes_snapshot(tmp_path):
    out = tmp_path / "tenant-results.json"
    assert main(["demo", "--json", str(out)]) == 0
    data = json.loads(out.read_text())
    assert data["runs"][0]["report"]["ok"] is True
    assert data["runs"][1]["report"]["ok"] is False
