"""Per-tenant config and secrets isolation.

The second customer is where integrations usually leak. Both deployment files
still say ``CRM_API_TOKEN``, both jobs write ``state/idempotency.db``, and a
webhook signed for Acme is accepted by Northwind because they share a secret.
This module gives each tenant its own env prefix, state directory and
deployment file, and refuses to go live when any of those overlap::

    registry = load_tenants("deploy/tenants.example.yaml")
    acme = registry["acme"]
    token = acme.secret("CRM_TOKEN")       # reads ACME_CRM_TOKEN only
    store = acme.idempotency_store()       # <acme state>/idempotency.db

    python -m agentkit.tenants check deploy/tenants.example.yaml --probe

Secrets are never printed. ``secret()`` reports whether a variable is set, not
its value, and there is no fallback to an unprefixed name such as
``CRM_API_TOKEN``.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import sys
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml

from agentkit.connectors.csv_connector import CSVConnector
from agentkit.connectors.webhook import WebhookError, WebhookReceiver, sign
from agentkit.preflight import SECRET_WORDS
from agentkit.reliability.idempotency import IdempotencyStore
from agentkit.reliability.logs import request_context

Status = Literal["pass", "warn", "fail"]

TENANT_ID = re.compile(r"^[a-z][a-z0-9_-]{0,62}$")
ENV_PREFIX = re.compile(r"^[A-Z][A-Z0-9]+_$")
ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]*$")


class TenantError(ValueError):
    """A tenant registry or a tenant-scoped lookup is unusable."""


@dataclass(frozen=True)
class Check:
    group: str
    name: str
    status: Status
    detail: str


@dataclass
class Report:
    label: str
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
        lines = [self.label]
        for c in self.checks:
            label = f"{c.group} / {c.name}"
            lines.append(f"  {c.status.upper()}  {label:<{width}} {c.detail}")
        verdict = "tenants are isolated" if self.ok else "NOT isolated: fix the FAIL lines first"
        lines.append(f"{self.count('pass')} passed, {self.count('warn')} warnings, "
                     f"{self.count('fail')} failed: {verdict}")
        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        return {"label": self.label, "ok": self.ok,
                "counts": {s: self.count(s) for s in ("pass", "warn", "fail")},
                "checks": [asdict(c) for c in self.checks]}


def _walk(node: Any, path: str = "") -> Iterator[tuple[str, Any]]:
    if isinstance(node, dict):
        for k, v in node.items():
            yield from _walk(v, f"{path}.{k}" if path else str(k))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from _walk(v, f"{path}[{i}]")
    else:
        yield path, node


def _env_refs(cfg: Mapping[str, Any]) -> list[tuple[str, str]]:
    """Every ``*_env`` value and every ``env.required`` name in a deployment file."""
    found: list[tuple[str, str]] = []
    for path, value in _walk(cfg):
        key = path.rsplit(".", 1)[-1]
        if key.endswith("_env") and isinstance(value, str) and value:
            found.append((path, value))
    required = ((cfg.get("env") or {}) if isinstance(cfg.get("env"), dict) else {}).get("required")
    if isinstance(required, list):
        for i, name in enumerate(required):
            if isinstance(name, str) and name:
                found.append((f"env.required[{i}]", name))
    return found


def _literal_secrets(cfg: Mapping[str, Any]) -> list[str]:
    found = []
    for path, value in _walk(cfg):
        key = path.rsplit(".", 1)[-1].lower()
        if key.endswith("_env") or not isinstance(value, str) or not value:
            continue
        if any(word in key for word in SECRET_WORDS):
            found.append(path)
    return found


def _inside(path: Path, root: Path) -> bool:
    path, root = path.resolve(), root.resolve()
    return path == root or root in path.parents


def _overlaps(a: Path, b: Path) -> bool:
    a, b = a.resolve(), b.resolve()
    return a == b or a in b.parents or b in a.parents


def _rel(path: Path, base: Path) -> str:
    try:
        return str(path.resolve().relative_to(base.resolve()))
    except ValueError:
        return path.name


@dataclass
class Tenant:
    """One customer: prefixed secrets, a private state directory, one deployment file."""

    id: str
    name: str
    env_prefix: str
    state_dir: Path
    config_path: Path
    config: dict[str, Any]
    foreign_prefixes: tuple[str, ...] = ()

    def resolve_env(self, name: str) -> str:
        """Map ``CRM_TOKEN`` or ``ACME_CRM_TOKEN`` to this tenant's env var.

        Names that start with another tenant's prefix are rejected. Unprefixed
        names never fall back to a shared variable.
        """
        if not isinstance(name, str) or not ENV_NAME.match(name):
            raise TenantError(f"invalid env var name {name!r}")
        for prefix in self.foreign_prefixes:
            if name.startswith(prefix):
                raise TenantError(
                    f"{name} belongs to another tenant (prefix {prefix}); "
                    f"{self.id} may only read {self.env_prefix}*")
        if name.startswith(self.env_prefix):
            return name
        return self.env_prefix + name

    def secret(self, name: str) -> str:
        """Return the tenant's secret. The error names the variable, never the value."""
        env_name = self.resolve_env(name)
        value = os.environ.get(env_name, "")
        if not value:
            raise TenantError(f"{env_name} is not set")
        return value

    def secret_status(self, name: str) -> str:
        env_name = self.resolve_env(name)
        value = os.environ.get(env_name, "")
        if not value:
            return f"{env_name} not set"
        return f"{env_name} set, {len(value)} chars"

    def path(self, *parts: str) -> Path:
        """Resolve a path under this tenant's state directory. Traversal is rejected."""
        if not parts:
            return self.state_dir.resolve()
        raw = self.state_dir.joinpath(*parts).resolve()
        if not _inside(raw, self.state_dir):
            raise TenantError(f"path escapes tenant {self.id} state dir")
        return raw

    def ensure_state(self) -> Path:
        root = self.path()
        root.mkdir(parents=True, exist_ok=True)
        self.path("exports").mkdir(parents=True, exist_ok=True)
        return root

    def idempotency_store(self) -> IdempotencyStore:
        self.ensure_state()
        return IdempotencyStore(self.path("idempotency.db"))

    def csv(self) -> CSVConnector:
        self.ensure_state()
        return CSVConnector(self.path("exports"))

    def webhook_secret_envs(self) -> list[str]:
        names = []
        for spec in (self.config.get("webhooks") or {}).values():
            env = (spec or {}).get("secret_env")
            if env:
                names.append(str(env))
        return names

    def webhook_receiver(self, *, store: IdempotencyStore | None = None) -> WebhookReceiver:
        envs = self.webhook_secret_envs()
        if not envs:
            raise TenantError(f"tenant {self.id} has no webhook secret_env")
        # one receiver per tenant; rotation still works because secret_env may be "new,old"
        secrets_joined = ",".join(self.secret(env) for env in envs)
        return WebhookReceiver(secrets=[s for s in secrets_joined.split(",") if s], store=store)

    @contextmanager
    def bind(self, **fields: Any):
        """Bind ``tenant=<id>`` (and extra fields) to every log line in this block."""
        with request_context(tenant=self.id, **fields) as rid:
            yield rid


class TenantRegistry:
    """Loaded tenant list. Lookup by id; iteration is insertion order."""

    def __init__(self, path: Path, tenants: dict[str, Tenant]) -> None:
        self.path = path
        self._tenants = tenants

    def __getitem__(self, tenant_id: str) -> Tenant:
        try:
            return self._tenants[tenant_id]
        except KeyError:
            known = ", ".join(self._tenants) or "(none)"
            raise TenantError(f"unknown tenant {tenant_id!r}; known: {known}") from None

    def __iter__(self) -> Iterator[Tenant]:
        return iter(self._tenants.values())

    def __len__(self) -> int:
        return len(self._tenants)

    def ids(self) -> list[str]:
        return list(self._tenants)


def _load_yaml(path: Path) -> dict[str, Any]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as err:
        raise TenantError(f"cannot read {path.name}: {err}") from None
    except yaml.YAMLError as err:
        raise TenantError(f"invalid YAML in {path.name}: {err}") from None
    if not isinstance(data, dict):
        raise TenantError(f"{path.name} must be a mapping")
    return data


def load_tenants(path: str | Path) -> TenantRegistry:
    """Load a tenant registry. Paths in it are relative to the registry file."""
    path = Path(path)
    raw = _load_yaml(path)
    block = raw.get("tenants")
    if not isinstance(block, dict) or not block:
        raise TenantError("registry needs a non-empty 'tenants:' mapping")
    base = path.resolve().parent
    prefixes = []
    parsed: list[tuple[str, dict[str, Any]]] = []
    for tenant_id, spec in block.items():
        if not isinstance(spec, dict):
            raise TenantError(f"tenant {tenant_id!r} must be a mapping")
        parsed.append((str(tenant_id), spec))
        prefix = spec.get("env_prefix")
        if isinstance(prefix, str):
            prefixes.append(prefix)

    tenants: dict[str, Tenant] = {}
    for tenant_id, spec in parsed:
        prefix = str(spec.get("env_prefix") or "")
        config_rel = spec.get("config")
        state_rel = spec.get("state_dir")
        if not config_rel or not state_rel:
            raise TenantError(f"tenant {tenant_id!r} needs config and state_dir")
        config_path = (base / str(config_rel)).resolve()
        config = _load_yaml(config_path)
        tenants[tenant_id] = Tenant(
            id=tenant_id,
            name=str(spec.get("name") or config.get("customer") or tenant_id),
            env_prefix=prefix,
            state_dir=(base / str(state_rel)).resolve(),
            config_path=config_path,
            config=config,
            foreign_prefixes=tuple(p for p in prefixes if p and p != prefix),
        )
    return TenantRegistry(path.resolve(), tenants)


def check_isolation(registry: TenantRegistry) -> Report:
    """Static isolation checks: prefixes, env names, state dirs, literal secrets."""
    report = Report(f"Tenant isolation for {registry.path.name}")
    tenants = list(registry)
    if len(tenants) < 2:
        report.add("registry", "tenant count", "warn",
                   "only one tenant: isolation matters once a second customer is added")
    else:
        report.add("registry", "tenant count", "pass", f"{len(tenants)} tenants")

    seen_ids: dict[str, str] = {}
    seen_prefix: dict[str, str] = {}
    seen_env: dict[str, str] = {}
    seen_config: dict[Path, str] = {}
    seen_state: list[tuple[str, Path]] = []

    for tenant in tenants:
        if not TENANT_ID.match(tenant.id):
            report.add(tenant.id, "id", "fail",
                       "id must be a lowercase slug (letters, digits, _ or -)")
        elif tenant.id in seen_ids:
            report.add(tenant.id, "id", "fail", "duplicate tenant id")
        else:
            seen_ids[tenant.id] = tenant.id
            report.add(tenant.id, "id", "pass", tenant.id)

        if not ENV_PREFIX.match(tenant.env_prefix):
            report.add(tenant.id, "env prefix", "fail",
                       f"{tenant.env_prefix!r} must look like ACME_ (uppercase, trailing _)")
        elif tenant.env_prefix in seen_prefix:
            report.add(tenant.id, "env prefix", "fail",
                       f"{tenant.env_prefix} already used by {seen_prefix[tenant.env_prefix]}")
        else:
            seen_prefix[tenant.env_prefix] = tenant.id
            report.add(tenant.id, "env prefix", "pass", tenant.env_prefix)

        if tenant.config_path in seen_config:
            report.add(tenant.id, "config", "fail",
                       f"shares deployment file with {seen_config[tenant.config_path]}")
        else:
            seen_config[tenant.config_path] = tenant.id
            report.add(tenant.id, "config", "pass", tenant.config_path.name)

        declared = tenant.config.get("tenant")
        if declared and declared != tenant.id:
            report.add(tenant.id, "config tenant", "fail",
                       f"deployment file says tenant: {declared}")
        elif declared == tenant.id:
            report.add(tenant.id, "config tenant", "pass", f"tenant: {tenant.id}")

        literals = _literal_secrets(tenant.config)
        if literals:
            report.add(tenant.id, "no literal secrets", "fail",
                       f"move to env vars (use <key>_env): {', '.join(literals)}")
        else:
            report.add(tenant.id, "no literal secrets", "pass",
                       "secrets are referenced by env var")

        refs = _env_refs(tenant.config)
        if not refs:
            report.add(tenant.id, "env refs", "fail",
                       "deployment file names no *_env secrets or env.required vars")
        bad_refs = []
        for path, env_name in refs:
            if not env_name.startswith(tenant.env_prefix):
                bad_refs.append(f"{path}={env_name}")
            elif env_name in seen_env and seen_env[env_name] != tenant.id:
                bad_refs.append(f"{env_name} also used by {seen_env[env_name]}")
            else:
                seen_env[env_name] = tenant.id
        if bad_refs:
            report.add(tenant.id, "prefixed env", "fail",
                       f"must start with {tenant.env_prefix}: {', '.join(bad_refs)}")
        elif refs:
            report.add(tenant.id, "prefixed env", "pass",
                       f"{len(refs)} env vars, all start with {tenant.env_prefix}")

        overlap = next((other for other, path in seen_state if _overlaps(tenant.state_dir, path)),
                       None)
        state_label = _rel(tenant.state_dir, registry.path.parent)
        if overlap:
            report.add(tenant.id, "state dir", "fail",
                       f"{state_label} overlaps {overlap}'s state dir")
        else:
            seen_state.append((tenant.id, tenant.state_dir))
            writable_parent = tenant.state_dir
            while not writable_parent.exists() and writable_parent != writable_parent.parent:
                writable_parent = writable_parent.parent
            if writable_parent.is_dir() and os.access(writable_parent, os.W_OK):
                how = "exists" if tenant.state_dir.exists() else "will be created"
                report.add(tenant.id, "state dir", "pass",
                           f"{state_label} writable ({how})")
            else:
                report.add(tenant.id, "state dir", "fail",
                           f"not writable (nearest existing: {_rel(writable_parent, registry.path.parent)})")

        _check_paths_inside_state(tenant, report)

    return report


def _check_paths_inside_state(tenant: Tenant, report: Report) -> None:
    base = tenant.config_path.parent
    leaks = []
    for raw in tenant.config.get("outputs") or []:
        resolved = (base / str(raw)).resolve()
        if not _inside(resolved, tenant.state_dir):
            leaks.append(f"output {raw}")
    for name, spec in (tenant.config.get("connectors") or {}).items():
        spec = spec or {}
        if spec.get("type") == "csv" and spec.get("root"):
            resolved = (base / str(spec["root"])).resolve()
            if not _inside(resolved, tenant.state_dir):
                leaks.append(f"csv {name} root {spec['root']}")
    if leaks:
        report.add(tenant.id, "paths in state dir", "fail",
                   "must stay under this tenant's state dir: " + ", ".join(leaks))
    else:
        report.add(tenant.id, "paths in state dir", "pass",
                   "CSV roots and outputs stay under the tenant state dir")


def probe_isolation(registry: TenantRegistry) -> Report:
    """Runtime proof with throwaway secrets: HMAC, stores, CSV and secret lookup.

    Real customer tokens are not read. Each tenant gets a random webhook secret
    and token for the duration of the probe; the previous environment is restored
    afterwards. Report lines never include those values.
    """
    report = Report(f"Tenant isolation probe for {registry.path.name}")
    tenants = list(registry)
    if len(tenants) < 2:
        report.add("probe", "two tenants", "fail", "need at least two tenants to probe isolation")
        return report

    saved: dict[str, str | None] = {}
    throwaway: dict[str, dict[str, str]] = {}
    try:
        for tenant in tenants:
            hook_envs = tenant.webhook_secret_envs() or [tenant.env_prefix + "WEBHOOK_SECRET"]
            token_env = tenant.env_prefix + "CRM_TOKEN"
            throwaway[tenant.id] = {
                "webhook": secrets.token_hex(32),
                "token": secrets.token_hex(16),
                "hook_envs": hook_envs,
                "token_env": token_env,
            }
            for env_name in [*hook_envs, token_env]:
                if env_name not in saved:
                    saved[env_name] = os.environ.get(env_name)
                os.environ[env_name] = (throwaway[tenant.id]["webhook"]
                                        if env_name in hook_envs
                                        else throwaway[tenant.id]["token"])

        with tempfile.TemporaryDirectory(prefix="agentkit-tenant-probe-") as tmp:
            clones = [_clone_for_probe(t, Path(tmp) / t.id) for t in tenants]
            stores: list[IdempotencyStore] = []
            try:
                _probe_secrets(clones, throwaway, report)
                _probe_webhooks(clones, throwaway, report)
                _probe_stores(clones, report, stores)
                _probe_csv(clones, report)
            finally:
                for store in stores:
                    store.close()
    finally:
        for env_name, old in saved.items():
            if old is None:
                os.environ.pop(env_name, None)
            else:
                os.environ[env_name] = old
    return report


def _clone_for_probe(tenant: Tenant, state_dir: Path) -> Tenant:
    return Tenant(
        id=tenant.id,
        name=tenant.name,
        env_prefix=tenant.env_prefix,
        state_dir=state_dir,
        config_path=tenant.config_path,
        config=tenant.config,
        foreign_prefixes=tenant.foreign_prefixes,
    )


def _probe_secrets(tenants: list[Tenant], throwaway: dict[str, dict[str, str]],
                   report: Report) -> None:
    for tenant in tenants:
        token_env = throwaway[tenant.id]["token_env"]
        try:
            got = tenant.secret("CRM_TOKEN")
        except TenantError as err:
            report.add("probe", f"{tenant.id} secret", "fail", str(err))
            continue
        if got != throwaway[tenant.id]["token"]:
            report.add("probe", f"{tenant.id} secret", "fail",
                       f"{token_env} did not return this tenant's token")
        else:
            report.add("probe", f"{tenant.id} secret", "pass",
                       f"CRM_TOKEN reads {token_env} ({len(got)} chars)")
        for other in tenants:
            if other.id == tenant.id:
                continue
            foreign = throwaway[other.id]["token_env"]
            try:
                tenant.secret(foreign)
            except TenantError:
                report.add("probe", f"{tenant.id} refuses {other.id}", "pass",
                           f"{foreign} is rejected")
            else:
                report.add("probe", f"{tenant.id} refuses {other.id}", "fail",
                           f"{tenant.id} read {foreign}")


def _probe_webhooks(tenants: list[Tenant], throwaway: dict[str, dict[str, str]],
                    report: Report) -> None:
    body = b'{"id":"evt_probe","type":"ticket.created","data":{"id":1}}'
    for sender in tenants:
        header = sign(throwaway[sender.id]["webhook"], body)
        for receiver in tenants:
            try:
                rx = receiver.webhook_receiver()
                rx.verify(body, {"X-Signature": header})
                accepted = True
            except (TenantError, WebhookError, ValueError):
                accepted = False
            if sender.id == receiver.id:
                status: Status = "pass" if accepted else "fail"
                detail = ("accepted its own signature" if accepted
                          else "rejected its own signature")
                report.add("probe", f"webhook {sender.id}", status, detail)
            else:
                status = "pass" if not accepted else "fail"
                detail = (f"{receiver.id} rejected {sender.id}'s signature"
                          if not accepted
                          else f"{receiver.id} accepted {sender.id}'s signature")
                report.add("probe", f"webhook {sender.id}->{receiver.id}", status, detail)


def _probe_stores(tenants: list[Tenant], report: Report,
                 stores: list[IdempotencyStore]) -> None:
    key = "webhook:evt_probe"
    opened: dict[str, IdempotencyStore] = {}
    for tenant in tenants:
        store = tenant.idempotency_store()
        opened[tenant.id] = store
        stores.append(store)
        ran = store.run(key, lambda tid=tenant.id: {"tenant": tid})
        if ran != {"tenant": tenant.id}:
            report.add("probe", f"{tenant.id} idempotency", "fail",
                       "store did not record this tenant's write")
        else:
            report.add("probe", f"{tenant.id} idempotency", "pass",
                       f"key {key} stored under {tenant.id}")
    # a second pass: each store still returns its own result, never a neighbour's
    for tenant in tenants:
        store = opened[tenant.id]
        cached = store.run(key, lambda: {"tenant": "leaked"})
        if cached == {"tenant": tenant.id}:
            report.add("probe", f"{tenant.id} idempotency isolated", "pass",
                       "replay returned this tenant's cached result")
        else:
            report.add("probe", f"{tenant.id} idempotency isolated", "fail",
                       "replay returned another tenant's result")


def _probe_csv(tenants: list[Tenant], report: Report) -> None:
    for tenant in tenants:
        csv = tenant.csv()
        csv.write("contacts", [{"email": f"{tenant.id}@example.test", "name": tenant.id}],
                  append=False)
    for tenant in tenants:
        rows = list(tenant.csv().read("contacts"))
        emails = [r.get("email") for r in rows]
        foreign = [e for e in emails if e != f"{tenant.id}@example.test"]
        if emails == [f"{tenant.id}@example.test"] and not foreign:
            report.add("probe", f"{tenant.id} csv", "pass",
                       "export folder holds only this tenant's row")
        else:
            report.add("probe", f"{tenant.id} csv", "fail",
                       "export folder mixed rows from another tenant")
        try:
            tenant.path("..", "escape.csv")
        except TenantError:
            report.add("probe", f"{tenant.id} path guard", "pass",
                       "parent-directory traversal rejected")
        else:
            report.add("probe", f"{tenant.id} path guard", "fail",
                       "path traversal was allowed")


def merge_reports(label: str, *reports: Report) -> Report:
    merged = Report(label)
    for report in reports:
        merged.checks.extend(report.checks)
    return merged


def demo_snapshot() -> dict[str, Any]:
    """Two real runs for the live demo: the shipped registry, then a broken one."""
    root = Path(__file__).resolve().parents[1]
    good_path = root / "deploy" / "tenants.example.yaml"
    good = merge_reports(
        "Two customers, prefixes and state dirs kept apart",
        check_isolation(load_tenants(good_path)),
        probe_isolation(load_tenants(good_path)),
    )
    broken = check_isolation(load_tenants(root / "deploy" / "tenants.broken.example.yaml"))
    broken.label = "Broken: shared CRM_API_TOKEN and overlapping state dirs"
    return {
        "generated": "2027-01-01",
        "command": "python -m agentkit.tenants check deploy/tenants.example.yaml --probe",
        "runs": [
            {"label": good.label, "report": good.to_dict()},
            {"label": broken.label, "report": broken.to_dict()},
        ],
    }


def _print_list(registry: TenantRegistry) -> None:
    print(f"{'id':<12} {'prefix':<12} {'name'}")
    for tenant in registry:
        print(f"{tenant.id:<12} {tenant.env_prefix:<12} {tenant.name}")
        print(f"  config  {tenant.config_path}")
        print(f"  state   {tenant.state_dir}")
        for env_name in sorted({name for _, name in _env_refs(tenant.config)}):
            print(f"  env     {tenant.secret_status(env_name)}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m agentkit.tenants",
        description="Keep each customer's config, secrets and state apart.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list", help="show tenants, prefixes and whether env vars are set")
    p_list.add_argument("registry", type=Path)

    p_check = sub.add_parser("check", help="fail if tenants share secrets, env names or state")
    p_check.add_argument("registry", type=Path)
    p_check.add_argument("--probe", action="store_true",
                         help="also prove HMAC, idempotency and CSV isolation with throwaway secrets")
    p_check.add_argument("--json", type=Path, help="also write the report as JSON")

    p_demo = sub.add_parser("demo", help="write the live-demo snapshot (good registry + broken)")
    p_demo.add_argument("--json", type=Path, required=True)

    args = ap.parse_args(argv)
    try:
        if args.cmd == "demo":
            payload = demo_snapshot()
            args.json.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
            print(f"wrote {args.json}")
            return 0 if all(r["report"]["ok"] for r in payload["runs"][:1]) else 1

        registry = load_tenants(args.registry)
        if args.cmd == "list":
            _print_list(registry)
            return 0

        report = check_isolation(registry)
        if args.probe:
            report = merge_reports(report.label, report, probe_isolation(registry))
        print(report.text())
        if args.json:
            args.json.write_text(json.dumps(report.to_dict(), indent=2) + "\n", encoding="utf-8")
        return 0 if report.ok else 1
    except TenantError as err:
        print(f"tenants: {err}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
