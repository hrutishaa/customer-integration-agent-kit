"""M7b: source schema drift against a YAML mapping."""
from __future__ import annotations

import csv
import json
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from agentkit.drift import (
    DriftError,
    detect_drift,
    expected_fields,
    load_records,
    main,
    run_drift,
)
from agentkit.mapping import load_mapping
from agentkit.preflight import run_preflight

ROOT = Path(__file__).resolve().parents[1]
MAPPING = ROOT / "examples" / "contacts.yaml"
BASELINE = ROOT / "deploy" / "samples" / "contacts_export.csv"
CHANGED = ROOT / "deploy" / "samples" / "contacts_export_changed.csv"
JS = ROOT / "docs" / "drift.js"


def kinds(report):
    return {(f.severity, f.kind, f.field) for f in report.findings}


def test_expected_fields_include_compute_sources_and_casts():
    fields = expected_fields(load_mapping(MAPPING))
    assert fields["Email Address"].required and fields["Email Address"].cast is None
    assert fields["First Name"].required and fields["Last Name"].required
    assert fields["Deal Value"].cast == "float" and not fields["Deal Value"].required
    assert fields["Active?"].cast == "bool"
    assert "Phone" in fields and not fields["Phone"].required


def test_clean_sample_matches_the_mapping():
    report = run_drift(MAPPING, BASELINE)
    assert report.ok, report.text()
    assert report.findings == []
    assert report.rows == 6


def test_changed_export_is_breaking_against_the_mapping():
    report = run_drift(MAPPING, CHANGED, baseline=BASELINE)
    assert not report.ok
    found = kinds(report)
    assert ("break", "missing_required", "Email Address") in found
    assert ("warn", "missing_optional", "Phone") in found
    assert ("warn", "new_field", "Email") in found
    assert ("warn", "new_field", "Loyalty Tier") in found
    assert ("break", "type_change", "Deal Value") in found
    # Company is empty on 3/6 rows vs 1/6 on the baseline (jump 33% >= 25%)
    assert ("warn", "null_jump", "Company") in found


def test_null_jump_on_a_required_field_is_breaking(tmp_path):
    mapper = load_mapping(MAPPING)
    baseline = load_records(BASELINE)
    live = [dict(r) for r in baseline]
    live[0]["Email Address"] = ""
    live[1]["Email Address"] = ""
    live[2]["Email Address"] = ""
    report = detect_drift(mapper, live, baseline_rows=baseline, baseline="old.csv")
    assert ("break", "null_jump", "Email Address") in kinds(report)


def test_json_and_jsonl_and_nested_keys(tmp_path):
    mapping = tmp_path / "tickets.yaml"
    mapping.write_text(
        "name: tickets\nfields:\n  ticket_id: {from: ticket.id, cast: int, required: true}\n"
        "  email: {from: ticket.requester.email, required: true}\n",
        encoding="utf-8")
    nested = [{"ticket": {"id": 9, "requester": {"email": "a@b.co"}}}]
    path = tmp_path / "events.json"
    path.write_text(json.dumps({"records": nested}), encoding="utf-8")
    report = run_drift(mapping, path)
    assert report.ok, report.text()

    bad = tmp_path / "events.jsonl"
    bad.write_text(json.dumps({"ticket": {"id": "nope", "requester": {"email": "a@b.co"}}}) + "\n",
                   encoding="utf-8")
    report = run_drift(mapping, bad)
    assert ("break", "type_change", "ticket.id") in kinds(report)


def test_empty_sample_and_bad_files(tmp_path):
    empty = tmp_path / "empty.csv"
    empty.write_text("Email Address,First Name,Last Name\n", encoding="utf-8")
    report = run_drift(MAPPING, empty)
    assert not report.ok and report.findings[0].kind == "empty_sample"
    notes = tmp_path / "notes.txt"
    notes.write_text("x", encoding="utf-8")
    with pytest.raises(DriftError, match="unsupported"):
        load_records(notes)


def test_cli_exit_codes(tmp_path, capsys):
    assert main([str(MAPPING), str(BASELINE)]) == 0
    assert "no drift" in capsys.readouterr().out
    out = tmp_path / "drift.json"
    assert main([str(MAPPING), str(CHANGED), "--baseline", str(BASELINE), "--json", str(out)]) == 1
    data = json.loads(out.read_text())
    assert data["ok"] is False and data["breaking"] >= 1
    assert main([str(MAPPING), str(tmp_path / "missing.csv")]) == 2
    assert "cannot read sample" in capsys.readouterr().err
    # a new optional column is a warning; --strict fails the job
    extra = tmp_path / "extra.csv"
    rows = list(csv_rows(BASELINE))
    with extra.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=[*rows[0], "Loyalty Tier"])
        writer.writeheader()
        for row in rows:
            writer.writerow({**row, "Loyalty Tier": "gold"})
    assert main([str(MAPPING), str(extra)]) == 0
    assert main([str(MAPPING), str(extra), "--strict"]) == 1


def csv_rows(path: Path):
    with path.open(newline="", encoding="utf-8") as fh:
        yield from csv.DictReader(fh)


def test_preflight_optional_drift_check(tmp_path, monkeypatch):
    monkeypatch.setenv("CRM_TOKEN", "t")
    monkeypatch.setenv("HOOK_SECRET", "s" * 32)
    sample = tmp_path / "export.csv"
    shutil.copy(CHANGED, sample)
    mapping = tmp_path / "contacts.yaml"
    shutil.copy(MAPPING, mapping)
    cfg = {
        "customer": "Drift Co",
        "connectors": {"exports": {"type": "csv", "root": str(tmp_path)}},
        "mappings": [{"file": str(mapping), "sample": str(sample), "drift": True,
                      "max_reject_rate": 1.0}],
        "outputs": [str(tmp_path / "out")],
    }
    path = tmp_path / "deploy.yaml"
    path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    report = run_preflight(path, offline=True)
    check = next(c for c in report.checks if c.group == "drift")
    assert check.status == "fail" and "missing_required" in check.detail
    assert not report.ok

    cfg["mappings"][0]["sample"] = str(BASELINE)
    path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    report = run_preflight(path, offline=True)
    check = next(c for c in report.checks if c.group == "drift")
    assert check.status == "pass"


def test_js_parity_with_python_on_the_changed_export():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    mapper = load_mapping(MAPPING)
    py = run_drift(MAPPING, CHANGED, baseline=BASELINE).to_dict()
    script = f"""
      const fs = require('fs');
      const drift = require({json.dumps(str(JS))});
      const mapping = {json.dumps(_mapping_spec())};
      const live = drift.parseCsv(fs.readFileSync({json.dumps(str(CHANGED))}, 'utf8'));
      const base = drift.parseCsv(fs.readFileSync({json.dumps(str(BASELINE))}, 'utf8'));
      const report = drift.detectDrift(mapping, live, {{
        sample: {json.dumps(str(CHANGED))},
        baseline: {json.dumps(str(BASELINE))},
        baselineRows: base,
      }});
      process.stdout.write(JSON.stringify(report.findings.map(f => [f.severity, f.kind, f.field])));
    """
    raw = subprocess.check_output([node, "-e", script], text=True)
    js_findings = {tuple(x) for x in json.loads(raw)}
    py_findings = {(f["severity"], f["kind"], f["field"]) for f in py["findings"]}
    assert js_findings == py_findings
    # keep the mapper loaded so a broken YAML still fails this test first
    assert mapper.name == "contacts_csv"


def _mapping_spec():
    return yaml.safe_load(MAPPING.read_text(encoding="utf-8"))
