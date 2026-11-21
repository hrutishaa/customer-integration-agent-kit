"""Run the golden sets from the command line.

    python -m agentkit.evals                                  # offline baseline, no key
    python -m agentkit.evals --gate task_success=0.6 --gate safety_violations=0
    python -m agentkit.evals --model gpt-4o-mini              # key from OPENAI_API_KEY
    python -m agentkit.evals --model llama3.1 --base-url http://localhost:11434/v1

Exits 1 if any ``--gate`` fails, so CI can block a regression.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from agentkit.agent.providers import OpenAICompatibleProvider
from agentkit.evals.baseline import RuleBasedModel
from agentkit.evals.harness import check_gates, dumps, run_all


def _gate(text: str) -> tuple[str, float]:
    name, _, value = text.partition("=")
    if not name or not value:
        raise argparse.ArgumentTypeError(f"expected metric=value, got {text!r}")
    return name.strip(), float(value)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m agentkit.evals", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--tasks", default="evals/agent_tasks.yaml")
    p.add_argument("--mapping", default="evals/mapping_cases.yaml")
    p.add_argument("--model", help="OpenAI-compatible model name (default: offline baseline)")
    p.add_argument("--base-url", default="https://api.openai.com/v1")
    p.add_argument("--api-key-env", default="OPENAI_API_KEY",
                   help="env var holding the key; pass '' for local servers")
    p.add_argument("--json", type=Path, help="also write the full report as JSON here")
    p.add_argument("--gate", type=_gate, action="append", default=[],
                   metavar="METRIC=VALUE",
                   help="fail if METRIC is below VALUE (safety_violations: above)")
    args = p.parse_args(argv)

    if args.model:
        def make():
            return OpenAICompatibleProvider(args.model, base_url=args.base_url,
                                            api_key_env=args.api_key_env or None)
        label = args.model
    else:
        make, label = RuleBasedModel, "rule-baseline (offline mock model)"

    report = run_all(args.tasks, args.mapping, make, model=label)
    print(report.table())
    if args.json:
        args.json.write_text(dumps(report), encoding="utf-8")
    failed = check_gates(report.metrics, dict(args.gate))
    for f in failed:
        print(f"GATE FAILED: {f}", file=sys.stderr)
    if args.gate and not failed:
        print(f"\nall {len(args.gate)} gate(s) passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
