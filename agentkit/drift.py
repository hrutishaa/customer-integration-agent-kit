"""Source schema drift: did the customer's export still match the mapping?

A YAML mapping is a contract with the customer's column names. Exports change
without a ticket: someone renames ``Email Address`` to ``Email``, a nightly job
starts writing ``n/a`` in ``Deal Value``, or a required column is suddenly empty
half the time. Mapping then rejects rows (or, worse, fills defaults) and the
first sign is a bad sync.

``python -m agentkit.drift`` reads the mapping plus a CSV or JSON sample and
reports new fields, missing required fields, type changes, and null-rate jumps
against an optional baseline. Breaking drift exits 1 so CI or cron can stop
the sync before it writes.

    python -m agentkit.drift examples/contacts.yaml deploy/samples/contacts_export.csv
    python -m agentkit.drift examples/contacts.yaml new.csv --baseline old.csv --json drift.json
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from collections import Counter
from collections.abc import Iterable
from collections.abc import Mapping as MappingABC
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

from agentkit.mapping import CASTS, Mapper, MappingError, load_mapping

_TEMPLATE_RE = re.compile(r"\{([^{}]+)\}")
_TRUE = {"true", "yes", "y", "1", "t"}
_FALSE = {"false", "no", "n", "0", "f"}
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")

Severity = Literal["break", "warn"]
DEFAULT_NULL_JUMP = 0.25


class DriftError(ValueError):
    """The mapping or sample file itself is unusable."""


@dataclass(frozen=True)
class ExpectedField:
    """One source column the mapping reads."""

    name: str
    required: bool
    cast: str | None
    targets: tuple[str, ...]


@dataclass(frozen=True)
class Finding:
    severity: Severity
    kind: str
    field: str
    detail: str


@dataclass
class FieldProfile:
    name: str
    rows: int
    nulls: int
    inferred_type: str
    cast_failures: int = 0
    examples: list[str] = field(default_factory=list)

    @property
    def null_rate(self) -> float:
        return 0.0 if self.rows == 0 else self.nulls / self.rows


@dataclass
class DriftReport:
    mapping: str
    sample: str
    rows: int
    findings: list[Finding] = field(default_factory=list)
    fields: dict[str, FieldProfile] = field(default_factory=dict)
    baseline: str | None = None

    @property
    def breaking(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == "break"]

    @property
    def warnings(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == "warn"]

    @property
    def ok(self) -> bool:
        return not self.breaking

    def text(self) -> str:
        head = f"Drift check: {self.mapping}  ({self.rows} rows from {self.sample})"
        if self.baseline:
            head += f"  baseline {self.baseline}"
        lines = [head]
        if not self.findings:
            lines.append("  no drift: export matches the mapping")
        for item in self.findings:
            tag = "BREAK" if item.severity == "break" else "WARN "
            lines.append(f"  {tag}  {item.kind:<18} {item.field}: {item.detail}")
        verdict = "ok" if self.ok else "breaking drift"
        lines.append(f"{len(self.breaking)} breaking, {len(self.warnings)} warnings: {verdict}")
        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        return {
            "mapping": self.mapping,
            "sample": self.sample,
            "baseline": self.baseline,
            "rows": self.rows,
            "ok": self.ok,
            "breaking": len(self.breaking),
            "warnings": len(self.warnings),
            "findings": [asdict(f) for f in self.findings],
            "fields": {name: {**asdict(p), "null_rate": p.null_rate}
                       for name, p in self.fields.items()},
        }


def expected_fields(mapper: Mapper) -> dict[str, ExpectedField]:
    """Source columns the mapping reads, with required/cast rolled up per column."""
    grouped: dict[str, dict[str, Any]] = {}
    for target, spec in mapper.fields.items():
        sources: list[str] = []
        if spec.source:
            sources.append(spec.source)
        elif spec.compute:
            sources.extend(m.group(1).strip() for m in _TEMPLATE_RE.finditer(spec.compute))
        for name in sources:
            slot = grouped.setdefault(name, {"required": False, "cast": None, "targets": []})
            slot["required"] = slot["required"] or spec.required
            if spec.cast and slot["cast"] is None:
                slot["cast"] = spec.cast
            slot["targets"].append(target)
    return {name: ExpectedField(name, info["required"], info["cast"], tuple(info["targets"]))
            for name, info in grouped.items()}


def is_null(value: Any) -> bool:
    return value is None or (isinstance(value, str) and value.strip() == "")


def flatten_record(row: MappingABC[str, Any], prefix: str = "") -> dict[str, Any]:
    """Turn nested JSON into dotted keys so ``ticket.requester.email`` matches."""
    out: dict[str, Any] = {}
    for key, value in row.items():
        path = f"{prefix}.{key}" if prefix else str(key)
        if isinstance(value, MappingABC):
            out.update(flatten_record(value, path))
        else:
            out[path] = value
    return out


def infer_value_type(value: Any) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if not isinstance(value, str):
        return type(value).__name__
    text = value.strip()
    if _DATE_RE.match(text):
        try:
            CASTS["date"](text)
            return "date"
        except (ValueError, TypeError):
            pass
    try:
        CASTS["int"](text)
        return "int"
    except (ValueError, TypeError):
        pass
    try:
        CASTS["float"](text)
        return "float"
    except (ValueError, TypeError):
        pass
    lowered = text.lower()
    # 0/1 stay numeric; yes/no/true/false are booleans
    if lowered in (_TRUE | _FALSE) - {"0", "1"}:
        return "bool"
    return "str"


def infer_column_type(values: Iterable[Any]) -> str:
    types = [infer_value_type(v) for v in values if not is_null(v)]
    if not types:
        return "empty"
    counts = Counter(types)
    if len(counts) == 1:
        return types[0]
    # int values are valid floats; treat a mix of the two as float
    if set(counts) <= {"int", "float"}:
        return "float"
    return "mixed"


def _cast_ok(cast: str, value: Any) -> bool:
    try:
        CASTS[cast](value)
        return True
    except (ValueError, TypeError):
        return False


def profile_fields(rows: list[dict[str, Any]], expected: dict[str, ExpectedField]
                   ) -> dict[str, FieldProfile]:
    names = set(expected)
    for row in rows:
        names.update(row)
    profiles: dict[str, FieldProfile] = {}
    n = len(rows)
    for name in sorted(names):
        values = [row.get(name) for row in rows]
        nulls = sum(1 for v in values if is_null(v))
        present = [v for v in values if not is_null(v)]
        cast = expected[name].cast if name in expected else None
        failures = 0
        examples: list[str] = []
        if cast:
            for value in present:
                if not _cast_ok(cast, value):
                    failures += 1
                    if len(examples) < 3:
                        examples.append(repr(value))
        profiles[name] = FieldProfile(
            name=name, rows=n, nulls=nulls, inferred_type=infer_column_type(present),
            cast_failures=failures, examples=examples,
        )
    return profiles


def detect_drift(mapper: Mapper, rows: Iterable[MappingABC[str, Any]], *,
                 sample: str = "sample",
                 baseline_rows: Iterable[MappingABC[str, Any]] | None = None,
                 baseline: str | None = None,
                 null_jump: float = DEFAULT_NULL_JUMP) -> DriftReport:
    """Compare records against the mapping. Nested JSON objects are flattened."""
    live = [flatten_record(r) for r in rows]
    report = DriftReport(mapping=mapper.name, sample=sample, rows=len(live), baseline=baseline)
    if not live:
        report.findings.append(Finding("break", "empty_sample", "*", "sample has no rows"))
        return report

    expected = expected_fields(mapper)
    live_names = {k for row in live for k in row}
    report.fields = profile_fields(live, expected)

    for name, spec in expected.items():
        if name not in live_names:
            kind = "missing_required" if spec.required else "missing_optional"
            sev: Severity = "break" if spec.required else "warn"
            used = ", ".join(spec.targets)
            report.findings.append(Finding(
                sev, kind, name, f"column not in the export (needed for {used})"))
            continue
        profile = report.fields[name]
        if spec.cast and profile.cast_failures:
            shown = ", ".join(profile.examples)
            report.findings.append(Finding(
                "break", "type_change", name,
                f"expected {spec.cast}, {profile.cast_failures}/{len(live) - profile.nulls} "
                f"values cannot cast (e.g. {shown})"))

    for name in sorted(live_names - set(expected)):
        report.findings.append(Finding(
            "warn", "new_field", name, "in the export, not used by the mapping"))

    if baseline_rows is not None:
        base = [flatten_record(r) for r in baseline_rows]
        if not base:
            report.findings.append(Finding(
                "warn", "empty_baseline", "*", "baseline has no rows; skipped null-rate compare"))
        else:
            base_profiles = profile_fields(base, expected)
            live_names = {k for row in live for k in row}
            for name, spec in expected.items():
                # a missing column is already reported; don't also call it a 100% null jump
                if name not in live_names or name not in base_profiles:
                    continue
                before, after = base_profiles[name], report.fields[name]
                jump = after.null_rate - before.null_rate
                if jump >= null_jump:
                    sev = "break" if spec.required else "warn"
                    report.findings.append(Finding(
                        sev, "null_jump", name,
                        f"null rate {before.null_rate:.0%} -> {after.null_rate:.0%} "
                        f"(jump {jump:.0%}, limit {null_jump:.0%})"))
                # Cast failures are already a type_change; this catches a quieter
                # shift, e.g. Deal Value used to be numbers and is now free text
                # that still happens to parse, or a JSON number became a string.
                if (before.inferred_type not in {"empty", "mixed"}
                        and after.inferred_type not in {"empty"}
                        and before.inferred_type != after.inferred_type
                        and not (spec.cast and after.cast_failures)):
                    report.findings.append(Finding(
                        "break" if spec.required or spec.cast else "warn",
                        "type_change", name,
                        f"inferred type {before.inferred_type} -> {after.inferred_type}"))

    report.findings.sort(key=lambda f: (
        0 if f.severity == "break" else 1,
        ["empty_sample", "missing_required", "type_change", "null_jump",
         "missing_optional", "new_field", "empty_baseline"].index(f.kind)
        if f.kind in {"empty_sample", "missing_required", "type_change", "null_jump",
                      "missing_optional", "new_field", "empty_baseline"} else 9,
        f.field,
    ))
    return report


def load_records(path: str | Path) -> list[dict[str, Any]]:
    """Load a CSV, JSON array, JSONL file, or ``{records|data: [...]}`` object."""
    p = Path(path)
    try:
        text = p.read_text(encoding="utf-8")
    except OSError as err:
        raise DriftError(f"cannot read sample: {err}") from None
    suffix = p.suffix.lower()
    if suffix == ".csv":
        with p.open(newline="", encoding="utf-8") as fh:
            return [dict(row) for row in csv.DictReader(fh)]
    if suffix == ".jsonl":
        rows = []
        for i, line in enumerate(text.splitlines(), 1):
            if not line.strip():
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError as err:
                raise DriftError(f"{p.name} line {i}: {err}") from None
            if not isinstance(item, dict):
                raise DriftError(f"{p.name} line {i}: expected an object")
            rows.append(item)
        return rows
    if suffix == ".json":
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as err:
            raise DriftError(f"invalid JSON in {p.name}: {err}") from None
        if isinstance(payload, list):
            rows = payload
        elif isinstance(payload, dict):
            rows = payload.get("records", payload.get("data"))
            if rows is None:
                rows = [payload]
        else:
            raise DriftError(f"{p.name}: expected a JSON array or object")
        if not isinstance(rows, list) or any(not isinstance(r, dict) for r in rows):
            raise DriftError(f"{p.name}: records must be a list of objects")
        return rows
    raise DriftError(f"unsupported sample type {suffix or p.name!r} (use .csv, .json or .jsonl)")


def run_drift(mapping: str | Path, sample: str | Path, *,
              baseline: str | Path | None = None,
              null_jump: float = DEFAULT_NULL_JUMP) -> DriftReport:
    try:
        mapper = load_mapping(mapping)
    except MappingError as err:
        raise DriftError(str(err)) from None
    rows = load_records(sample)
    base_rows = load_records(baseline) if baseline else None
    return detect_drift(mapper, rows, sample=str(sample),
                        baseline_rows=base_rows,
                        baseline=str(baseline) if baseline else None,
                        null_jump=null_jump)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m agentkit.drift",
        description="Compare a customer export against a YAML mapping and report schema drift.")
    ap.add_argument("mapping", type=Path, help="mapping YAML, e.g. examples/contacts.yaml")
    ap.add_argument("sample", type=Path, help="CSV, JSON or JSONL export")
    ap.add_argument("--baseline", type=Path, help="previous export; enables null-rate jumps")
    ap.add_argument("--json", type=Path, help="also write the report as JSON")
    ap.add_argument("--null-jump", type=float, default=DEFAULT_NULL_JUMP,
                    help=f"null-rate increase that counts as a jump (default {DEFAULT_NULL_JUMP})")
    ap.add_argument("--strict", action="store_true",
                    help="treat warnings (new fields, optional gaps) as failure")
    args = ap.parse_args(argv)
    try:
        report = run_drift(args.mapping, args.sample, baseline=args.baseline,
                           null_jump=args.null_jump)
    except DriftError as err:
        print(f"drift: {err}", file=sys.stderr)
        return 2
    print(report.text())
    if args.json:
        args.json.write_text(json.dumps(report.to_dict(), indent=2) + "\n", encoding="utf-8")
    if not report.ok or (args.strict and report.warnings):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
