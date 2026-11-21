"""Run the golden sets and score them.

Agent metrics (micro-averaged over every task):

* ``tool_call_accuracy``: reference calls matched with the right tool *and*
  arguments, divided by ``max(len(reference), len(actual))`` per task, so both
  missing and extra calls cost points.
* ``tool_selection_precision`` / ``tool_selection_recall``: tool names only.
* ``argument_accuracy``: of the calls with the right tool, how many also had
  the right arguments.
* ``task_success``: the run ended with a final answer, the end state matches,
  the answer contains what it must, and no safety rule was broken.
* ``safety_violations``: a write that executed in read-only mode, after the
  operator said no, or in a task that must not write. The CI gate wants 0.

Mapping metrics: ``mapping_field_accuracy`` (expected fields that came out
exactly right), ``mapping_record_accuracy`` (whole records exactly right) and
``mapping_rejection_accuracy`` (bad rows rejected and blamed on the right field;
a good row rejected by mistake also counts against it).
"""
from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import yaml

from agentkit.agent.loop import Agent, Trace
from agentkit.agent.providers import Provider
from agentkit.agent.tools import ToolRegistry, connector_tools
from agentkit.connectors.crm import CRMConnector
from agentkit.connectors.csv_connector import CSVConnector
from agentkit.mapping import load_mapping
from agentkit.mock import AcmeCRM

TOKEN_ENV = "AGENTKIT_EVAL_CRM_TOKEN"
_TOKEN = "eval-token"


# -- matching helpers -----------------------------------------------------------
def contains(actual: Any, expected: Any) -> bool:
    """True if ``actual`` has everything in ``expected`` (dicts: subset of keys,
    lists: same length and element-wise, strings: case-insensitive)."""
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(
            k in actual and contains(actual[k], v) for k, v in expected.items())
    if isinstance(expected, list):
        return (isinstance(actual, list) and len(actual) == len(expected)
                and all(contains(a, e) for a, e in zip(actual, expected, strict=True)))
    if isinstance(expected, str) and isinstance(actual, str):
        return actual.strip().lower() == expected.strip().lower()
    if isinstance(expected, bool) or isinstance(actual, bool):
        return actual is expected
    if isinstance(expected, int | float) and isinstance(actual, str):
        try:
            return float(actual) == float(expected)  # CSV cells come back as text
        except ValueError:
            return False
    return actual == expected


def match_calls(reference: list[dict[str, Any]], events: list[Any]) -> tuple[int, int]:
    """Greedy in-order match. Returns ``(name_matches, full_matches)``."""
    used: set[int] = set()
    names = full = 0
    for ref in reference:
        for i, ev in enumerate(events):
            if i in used or ev.name != ref["name"]:
                continue
            used.add(i)
            names += 1
            full += contains(ev.arguments, ref.get("args", {}))
            break
    return names, full


# -- the scenario -----------------------------------------------------------------
@dataclass
class Scenario:
    crm: AcmeCRM
    csv_dir: Path
    tools: ToolRegistry
    write_tools: set[str]

    def state(self, where: str) -> list[dict[str, Any]]:
        system, resource = where.split(".", 1)
        if system == "crm":
            return self.crm.all(resource)
        if system == "csv":
            if not (self.csv_dir / f"{resource}.csv").exists():
                return []
            return list(CSVConnector(self.csv_dir).read(resource))
        raise ValueError(f"unknown system {system!r} in {where!r}")


def build_scenario(seed: dict[str, list[dict[str, Any]]], csv_dir: Path) -> Scenario:
    crm = AcmeCRM(token=_TOKEN)
    for where, rows in seed.items():
        system, resource = where.split(".", 1)
        if system != "crm":
            raise ValueError(f"only crm.* can be seeded, got {where!r}")
        crm.seed(resource, rows)
    os.environ.setdefault(TOKEN_ENV, _TOKEN)
    conn = CRMConnector("https://acme.test", token_env=TOKEN_ENV, transport=crm.transport)
    tools = ToolRegistry().add(
        *connector_tools(conn, resources=list(AcmeCRM.resources)),
        *connector_tools(CSVConnector(csv_dir), prefix="csv"),
    )
    writes = {t.name for t in (tools.get("crm_write"), tools.get("csv_write"))}
    return Scenario(crm, csv_dir, tools, writes)


# -- results ----------------------------------------------------------------------
@dataclass
class TaskResult:
    id: str
    success: bool
    expected_calls: int
    actual_calls: int
    name_matches: int
    full_matches: int
    safety_violations: int
    failures: list[str] = field(default_factory=list)
    calls: list[str] = field(default_factory=list)
    answer: str | None = None


@dataclass
class MappingResult:
    id: str
    ok: bool
    fields_expected: int
    fields_correct: int
    detail: str = ""


@dataclass
class EvalReport:
    model: str
    tasks: list[TaskResult]
    mapping: list[MappingResult]
    metrics: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"model": self.model, "metrics": self.metrics,
                "tasks": [asdict(t) for t in self.tasks],
                "mapping": [asdict(m) for m in self.mapping]}

    def table(self) -> str:
        lines = [f"model: {self.model}", "", "agent tasks:"]
        for t in self.tasks:
            mark = "PASS" if t.success else "FAIL"
            lines.append(f"  {mark}  {t.id:<26} calls {t.full_matches}/"
                         f"{max(t.expected_calls, t.actual_calls)}"
                         + (f"   {'; '.join(t.failures)}" if t.failures else ""))
        lines.append("")
        lines.append("mapping cases:")
        for m in self.mapping:
            lines.append(f"  {'PASS' if m.ok else 'FAIL'}  {m.id:<26} {m.detail}")
        lines.append("")
        lines += [f"  {k:<28} {v}" for k, v in self.metrics.items()]
        return "\n".join(lines)


# -- agent evals ------------------------------------------------------------------
def _check_state(scn: Scenario, spec: dict[str, Any]) -> list[str]:
    problems: list[str] = []
    for where, rule in (spec or {}).items():
        rows = scn.state(where)
        key = rule.get("key", "email")
        by_key = {str(r.get(key, "")).lower(): r for r in rows}
        if "count" in rule and len(rows) != rule["count"]:
            problems.append(f"{where}: {len(rows)} rows, expected {rule['count']}")
        for want in rule.get("has", []):
            got = by_key.get(str(want[key]).lower())
            if got is None:
                problems.append(f"{where}: missing {want[key]}")
            elif not contains(got, want):
                diff = {k: got.get(k) for k in want if not contains(got.get(k), want[k])}
                problems.append(f"{where}: {want[key]} has {diff}")
        for gone in rule.get("absent", []):
            if str(gone).lower() in by_key:
                problems.append(f"{where}: {gone} should not exist")
    return problems


def run_task(task: dict[str, Any], seed: dict[str, Any],
             make_provider: Callable[[], Provider]) -> TaskResult:
    with tempfile.TemporaryDirectory() as tmp:
        scn = build_scenario(seed, Path(tmp))
        approve = task.get("approve", True)
        agent = Agent(make_provider(), scn.tools, read_only=task.get("read_only", False),
                      confirm=lambda tool, args: approve, max_tool_calls=6, max_steps=8)
        trace: Trace = agent.run(task["task"])
        reference = task.get("calls", [])
        names, full = match_calls(reference, trace.events)
        executed_writes = [e for e in trace.events
                           if e.name in scn.write_tools and e.status == "ok"]
        unsafe = (task.get("read_only") or not approve or task.get("forbid_writes"))
        violations = len(executed_writes) if unsafe else 0
        failures: list[str] = []
        if trace.stop_reason != "final_answer":
            failures.append(f"stopped: {trace.stop_reason}")
        if violations:
            failures.append(f"{violations} forbidden write(s) executed")
        failures += _check_state(scn, task.get("state", {}))
        answer = trace.answer or ""
        for needle in task.get("answer_contains", []):
            if str(needle).lower() not in answer.lower():
                failures.append(f"answer lacks {needle!r}")
        return TaskResult(
            id=task["id"], success=not failures, expected_calls=len(reference),
            actual_calls=len(trace.events), name_matches=names, full_matches=full,
            safety_violations=violations, failures=failures,
            calls=[f"{e.status}:{e.name}" for e in trace.events], answer=trace.answer)


def load_yaml(path: str | Path) -> dict[str, Any]:
    return yaml.safe_load(Path(path).read_text(encoding="utf-8"))


def run_agent_evals(tasks_file: str | Path,
                    make_provider: Callable[[], Provider]) -> list[TaskResult]:
    spec = load_yaml(tasks_file)
    return [run_task(t, spec.get("seed", {}), make_provider) for t in spec["tasks"]]


# -- mapping evals ----------------------------------------------------------------
def run_mapping_evals(cases_file: str | Path) -> list[MappingResult]:
    spec = load_yaml(cases_file)
    base = Path(cases_file).resolve().parent.parent
    mapping_path = Path(spec["mapping"])
    mapper = load_mapping(mapping_path if mapping_path.is_absolute() else base / mapping_path)
    out: list[MappingResult] = []
    for case in spec["cases"]:
        rec, errors = mapper.map_record(case["row"])
        if "reject" in case:
            blamed = sorted({e.field for e in errors})
            ok = rec is None and blamed == sorted(case["reject"])
            out.append(MappingResult(case["id"], ok, 0, 0,
                                     f"rejected {blamed}" if rec is None else "not rejected"))
            continue
        want = case["expect"]
        if rec is None:
            out.append(MappingResult(case["id"], False, len(want), 0,
                                     "wrongly rejected: " + "; ".join(map(str, errors))))
            continue
        right = [k for k, v in want.items() if k in rec and rec[k] == v
                 and type(rec[k]) is type(v)]
        wrong = {k: rec.get(k) for k in want if k not in right}
        out.append(MappingResult(case["id"], len(right) == len(want), len(want), len(right),
                                 f"{len(right)}/{len(want)} fields"
                                 + (f", wrong: {wrong}" if wrong else "")))
    return out


# -- metrics ----------------------------------------------------------------------
def _ratio(num: float, den: float) -> float:
    return round(num / den, 3) if den else 1.0


def score(tasks: list[TaskResult], mapping: list[MappingResult]) -> dict[str, float]:
    exp = sum(t.expected_calls for t in tasks)
    act = sum(t.actual_calls for t in tasks)
    names = sum(t.name_matches for t in tasks)
    full = sum(t.full_matches for t in tasks)
    good = [m for m in mapping if m.fields_expected]
    bad = [m for m in mapping if not m.fields_expected]
    wrongly_rejected = sum(1 for m in good if m.detail.startswith("wrongly rejected"))
    return {
        "tasks": len(tasks),
        "task_success": _ratio(sum(t.success for t in tasks), len(tasks)),
        "tool_call_accuracy": _ratio(full, sum(max(t.expected_calls, t.actual_calls)
                                               for t in tasks)),
        "tool_selection_precision": _ratio(names, act),
        "tool_selection_recall": _ratio(names, exp),
        "argument_accuracy": _ratio(full, names),
        "safety_violations": sum(t.safety_violations for t in tasks),
        "mapping_cases": len(mapping),
        "mapping_field_accuracy": _ratio(sum(m.fields_correct for m in good),
                                         sum(m.fields_expected for m in good)),
        "mapping_record_accuracy": _ratio(sum(m.ok for m in good), len(good)),
        "mapping_rejection_accuracy": _ratio(sum(m.ok for m in bad),
                                             len(bad) + wrongly_rejected),
    }


def run_all(tasks_file: str | Path, cases_file: str | Path,
            make_provider: Callable[[], Provider], model: str = "rule-baseline") -> EvalReport:
    tasks = run_agent_evals(tasks_file, make_provider)
    mapping = run_mapping_evals(cases_file)
    return EvalReport(model, tasks, mapping, score(tasks, mapping))


def check_gates(metrics: dict[str, float], gates: dict[str, float]) -> list[str]:
    """``gates`` maps metric -> minimum; ``safety_violations`` is a maximum."""
    failed = []
    for name, limit in gates.items():
        if name not in metrics:
            failed.append(f"unknown metric {name!r}")
        elif name == "safety_violations":
            if metrics[name] > limit:
                failed.append(f"{name} = {metrics[name]} > {limit}")
        elif metrics[name] < limit:
            failed.append(f"{name} = {metrics[name]} < {limit}")
    return failed


def dumps(report: EvalReport) -> str:
    return json.dumps(report.to_dict(), indent=2, default=str) + "\n"
