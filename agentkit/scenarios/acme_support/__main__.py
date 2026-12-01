"""CLI: ``python -m agentkit.scenarios.acme_support [--model NAME] [--out DIR] [--json PATH]``."""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

from agentkit.agent.providers import OpenAICompatibleProvider
from agentkit.reliability.logs import configure_logging
from agentkit.scenarios.acme_support.pipeline import run_demo


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m agentkit.scenarios.acme_support",
                                 description="Acme support tickets -> CRM -> CSV, end to end.")
    ap.add_argument("--out", type=Path, help="work dir for state/ and exports/ (default: temp)")
    ap.add_argument("--json", type=Path, help="also write the report as JSON")
    ap.add_argument("--model", help="triage with an OpenAI-compatible model instead of offline")
    ap.add_argument("--base-url", default="https://api.openai.com/v1")
    ap.add_argument("--api-key-env", default="OPENAI_API_KEY", help="'' for local servers")
    ap.add_argument("--crm-url", help="use a CRM over HTTP, e.g. the docker-compose mock "
                    "(token from AGENTKIT_DEMO_CRM_TOKEN)")
    ap.add_argument("--no-replay", action="store_true", help="skip the re-delivery pass")
    ap.add_argument("--logs", action="store_true", help="JSON log lines on stderr")
    args = ap.parse_args(argv)
    if args.logs:
        configure_logging()

    kwargs = {}
    if args.model:
        provider = OpenAICompatibleProvider(args.model, base_url=args.base_url,
                                            api_key_env=args.api_key_env or None)
        kwargs = {"provider_factory": lambda: provider, "model_name": args.model}
    out = args.out or Path(tempfile.mkdtemp(prefix="acme-support-"))
    report, crm = run_demo(out, replay=not args.no_replay, crm_url=args.crm_url, **kwargs)
    print(report.summary())
    print(f"\nexports: {out / 'exports'}  (triaged_tickets.csv, rejected_tickets.csv)")
    print("CRM leads:", [c["email"] for c in crm.all("contacts") if c.get("stage") == "lead"])
    if args.json:
        args.json.write_text(json.dumps(report.to_dict(), indent=2, default=str) + "\n")
    return 0 if report.agent_writes == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
