"""Preflight: check a customer deployment before the first real sync.

Day one at a new customer usually fails on boring things: a token that was never
exported, a webhook secret someone set to ``changeme``, a CRM URL behind a VPN, a CSV
export whose columns changed last week. ``preflight`` reads one deployment file and
checks all of it in a few seconds, with a pass / warn / fail line per check and a
non-zero exit code, so it can gate a deploy in CI::

    python -m agentkit.preflight deploy/acme.example.yaml
    python -m agentkit.preflight deploy/acme.example.yaml --json preflight.json --offline

A mapping entry may set ``drift: true`` (optional ``baseline``, ``null_jump``) to
also run ``agentkit.drift`` on the same sample.

Secrets are never printed: the report says whether a variable is set and how long a
secret is, never its value. A literal secret in the deployment file is itself a failure.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml

from agentkit.connectors.base import Connector, ConnectorError
from agentkit.connectors.crm import CRMConnector
from agentkit.connectors.csv_connector import CSVConnector
from agentkit.connectors.rest import RestConnector, RetryPolicy
from agentkit.drift import DriftError, detect_drift, load_records
from agentkit.mapping import Mapper, MappingError, load_mapping

Status = Literal["pass", "warn", "fail"]
SECRET_WORDS = ("token", "secret", "password", "api_key", "apikey")
PLACEHOLDERS = {"changeme", "change-me", "secret", "password", "test", "todo", "xxx", "dummy"}
CONNECTOR_TYPES = {"rest", "crm", "csv", "sql"}


class PreflightConfigError(ValueError):
    """The deployment file itself is unusable (missing, bad YAML, unknown type)."""


@dataclass(frozen=True)
class Check:
    group: str
    name: str
    status: Status
    detail: str


@dataclass
class Report:
    customer: str
    checks: list[Check] = field(default_factory=list)

    def add(self, group: str, name: str, status: Status, detail: str) -> None:
        self.checks.append(Check(group, name, status, detail))

    def count(self, status: Status) -> int:
        return sum(c.status == status for c in self.checks)

    @property
    def ok(self) -> bool:
        return self.count("fail") == 0

    def text(self) -> str:
        width = max((len(c.group) + len(c.name) for c in self.checks), default=10) + 3
        lines = [f"Preflight for {self.customer}"]
        for c in self.checks:
            label = f"{c.group} / {c.name}"
            lines.append(f"  {c.status.upper()}  {label:<{width}} {c.detail}")
        verdict = "ready to deploy" if self.ok else "NOT ready: fix the FAIL lines first"
        lines.append(f"{self.count('pass')} passed, {self.count('warn')} warnings, "
                     f"{self.count('fail')} failed: {verdict}")
        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        return {"customer": self.customer, "ok": self.ok,
                "counts": {s: self.count(s) for s in ("pass", "warn", "fail")},
                "checks": [asdict(c) for c in self.checks]}


def load_config(path: str | Path) -> dict[str, Any]:
    p = Path(path)
    try:
        cfg = yaml.safe_load(p.read_text(encoding="utf-8"))
    except OSError as err:
        raise PreflightConfigError(f"cannot read deployment file: {err}") from None
    except yaml.YAMLError as err:
        raise PreflightConfigError(f"invalid YAML in {p.name}: {err}") from None
    if not isinstance(cfg, dict) or not cfg.get("customer"):
        raise PreflightConfigError("deployment file needs at least a 'customer:' name")
    for name, spec in (cfg.get("connectors") or {}).items():
        kind = (spec or {}).get("type")
        if kind not in CONNECTOR_TYPES:
            raise PreflightConfigError(
                f"connector '{name}': type must be one of {sorted(CONNECTOR_TYPES)}, got {kind!r}")
    return cfg


def _walk(node: Any, path: str = "") -> Iterable[tuple[str, Any]]:
    if isinstance(node, dict):
        for k, v in node.items():
            yield from _walk(v, f"{path}.{k}" if path else str(k))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from _walk(v, f"{path}[{i}]")
    else:
        yield path, node


def check_literal_secrets(cfg: dict[str, Any], report: Report) -> None:
    """A key that looks like a secret must point at an env var (``*_env``), not hold one."""
    found = []
    for path, value in _walk(cfg):
        key = path.rsplit(".", 1)[-1].lower()
        if key.endswith("_env") or not isinstance(value, str) or not value:
            continue
        if any(word in key for word in SECRET_WORDS):
            found.append(path)
    if found:
        report.add("config", "no literal secrets", "fail",
                   f"move to env vars (use <key>_env): {', '.join(found)}")
    else:
        report.add("config", "no literal secrets", "pass", "secrets are referenced by env var")


def check_env(names: Iterable[str], report: Report) -> None:
    for name in names:
        if os.environ.get(name):
            report.add("env", name, "pass", "set")
        else:
            report.add("env", name, "fail", "not set (export it or add it to the secrets manager)")


def check_webhooks(hooks: dict[str, Any], report: Report) -> None:
    for name, spec in hooks.items():
        spec = spec or {}
        env = spec.get("secret_env")
        minimum = int(spec.get("min_secret_length", 32))
        value = os.environ.get(env or "", "")
        if not env:
            report.add("webhook", name, "fail", "no secret_env configured")
        elif not value:
            report.add("webhook", name, "fail", f"{env} is not set")
        elif value.strip().lower() in PLACEHOLDERS:
            report.add("webhook", name, "fail", f"{env} is a placeholder value; generate one "
                       "with: python -c \"import secrets; print(secrets.token_hex(32))\"")
        elif len(value) < minimum:
            report.add("webhook", name, "fail",
                       f"{env} is {len(value)} chars, needs at least {minimum}")
        else:
            report.add("webhook", name, "pass", f"{env} set, {len(value)} chars")
        prev = spec.get("previous_secret_env")
        if prev and not os.environ.get(prev):
            report.add("webhook", f"{name} rotation", "warn",
                       f"{prev} not set: only the current secret will verify")


def build_connector(spec: dict[str, Any], base: Path) -> Connector:
    kind = spec["type"]
    fast = RetryPolicy(max_attempts=1)  # preflight should fail fast, not back off for a minute
    timeout = float(spec.get("timeout", 5))
    if kind == "csv":
        return CSVConnector(base / spec.get("root", "."))
    if kind == "rest":
        return RestConnector(spec["base_url"], token_env=spec.get("token_env"),
                             timeout=timeout, retry=fast)
    if kind == "crm":
        return CRMConnector(spec["base_url"], token_env=spec.get("token_env"),
                            api_prefix=spec.get("api_prefix", "/v1"), timeout=timeout, retry=fast)
    from agentkit.connectors.sql import SQLConnector  # optional dependency

    return SQLConnector(spec.get("url"), url_env=spec.get("url_env"), read_only=True)


def check_connectors(conns: dict[str, Any], base: Path, report: Report, *,
                     offline: bool = False) -> None:
    for name, spec in conns.items():
        kind = spec["type"]
        if offline and kind in {"rest", "crm", "sql"}:
            report.add("connector", name, "warn", f"{kind}: skipped (--offline)")
            continue
        start = time.perf_counter()
        try:
            with build_connector(spec, base) as conn:
                healthy = conn.health_check()
        except (ConnectorError, KeyError, ValueError) as err:
            report.add("connector", name, "fail", f"{kind}: cannot build: {err}")
            continue
        ms = (time.perf_counter() - start) * 1000
        if healthy:
            report.add("connector", name, "pass", f"{kind}: healthy in {ms:.0f} ms")
        else:
            hint = {"csv": "folder does not exist", "sql": "database unreachable"}.get(
                kind, "unreachable or token rejected (check URL, VPN/allowlist, token)")
            report.add("connector", name, "fail", f"{kind}: health check failed: {hint}")


def check_mappings(maps: list[dict[str, Any]], base: Path, report: Report) -> None:
    for spec in maps:
        file = spec.get("file", "?")
        name = Path(file).stem
        try:
            mapper = load_mapping(base / file)
        except MappingError as err:
            report.add("mapping", name, "fail", f"cannot load {file}: {err}")
            continue
        sample = spec.get("sample")
        if not sample:
            report.add("mapping", name, "warn", "loads, but no sample export to test it on")
            continue
        sample_path = base / sample
        try:
            rows = list(CSVConnector(sample_path.parent).read(sample_path.name))
        except (ConnectorError, OSError) as err:
            report.add("mapping", name, "fail", f"cannot read sample {sample}: {err}")
            continue
        if not rows:
            report.add("mapping", name, "fail", f"sample {sample} has no rows")
            continue
        result = mapper.apply(rows)
        rejected, total = len(result.skipped), len(rows)
        rate = rejected / total
        limit = float(spec.get("max_reject_rate", 0.0))
        first = "; ".join(str(e) for e in result.errors[:3])
        detail = f"{total - rejected}/{total} rows mapped ({rate:.0%} rejected, limit {limit:.0%})"
        if rate > limit:
            report.add("mapping", name, "fail", f"{detail}. First errors: {first}")
        elif rejected:
            report.add("mapping", name, "warn", f"{detail}. Send the customer: {first}")
        else:
            report.add("mapping", name, "pass", detail)
        _check_mapping_drift(spec, mapper, rows, sample_path, base, report)


def _check_mapping_drift(spec: dict[str, Any], mapper: Mapper, rows: list[Any],
                         sample_path: Path, base: Path, report: Report) -> None:
    """Optional ``drift: true`` (or a small dict) on a mapping entry."""
    cfg = spec.get("drift")
    if not cfg:
        return
    opts = cfg if isinstance(cfg, dict) else {}
    name = Path(spec.get("file", "?")).stem
    baseline_rows = None
    baseline_label = None
    raw_base = opts.get("baseline")
    if raw_base:
        try:
            baseline_rows = load_records(base / raw_base)
            baseline_label = str(raw_base)
        except DriftError as err:
            report.add("drift", name, "fail", f"cannot read baseline {raw_base}: {err}")
            return
    drift = detect_drift(mapper, rows, sample=sample_path.name,
                         baseline_rows=baseline_rows, baseline=baseline_label,
                         null_jump=float(opts.get("null_jump", 0.25)))
    first = "; ".join(f"{f.kind} {f.field}" for f in (drift.breaking or drift.warnings)[:3])
    if drift.breaking:
        report.add("drift", name, "fail",
                   f"{len(drift.breaking)} breaking, {len(drift.warnings)} warnings. {first}")
    elif drift.warnings:
        report.add("drift", name, "warn",
                   f"{len(drift.warnings)} warnings. {first}")
    else:
        report.add("drift", name, "pass", "export matches the mapping")


def check_outputs(paths: list[str], base: Path, report: Report) -> None:
    for raw in paths:
        p = base / raw
        probe = p
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        if probe.is_dir() and os.access(probe, os.W_OK):
            how = "exists" if p.exists() else "will be created"
            report.add("output", raw, "pass", f"writable ({how})")
        else:
            report.add("output", raw, "fail", f"not writable (nearest existing: {probe})")


def run_preflight(path: str | Path, *, offline: bool = False) -> Report:
    """Run every check in a deployment file. Paths in it are relative to the file."""
    path = Path(path)
    cfg = load_config(path)
    base = path.resolve().parent
    report = Report(str(cfg["customer"]))
    check_literal_secrets(cfg, report)
    check_env((cfg.get("env") or {}).get("required") or [], report)
    check_webhooks(cfg.get("webhooks") or {}, report)
    check_connectors(cfg.get("connectors") or {}, base, report, offline=offline)
    check_mappings(cfg.get("mappings") or [], base, report)
    check_outputs(cfg.get("outputs") or [], base, report)
    return report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m agentkit.preflight",
                                 description="Check a customer deployment before going live.")
    ap.add_argument("config", type=Path, help="deployment YAML, e.g. deploy/acme.example.yaml")
    ap.add_argument("--json", type=Path, help="also write the report as JSON")
    ap.add_argument("--offline", action="store_true",
                    help="skip network checks (REST/CRM/SQL), e.g. on a laptop without VPN")
    args = ap.parse_args(argv)
    try:
        report = run_preflight(args.config, offline=args.offline)
    except PreflightConfigError as err:
        print(f"preflight: {err}", file=sys.stderr)
        return 2
    print(report.text())
    if args.json:
        args.json.write_text(json.dumps(report.to_dict(), indent=2) + "\n", encoding="utf-8")
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
