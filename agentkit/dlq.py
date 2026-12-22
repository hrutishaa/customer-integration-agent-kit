"""Inspect and replay the dead-letter queue.

    python -m agentkit.dlq list --db state/dlq.db --status pending
    python -m agentkit.dlq inspect --db state/dlq.db <id>
    python -m agentkit.dlq stats --db state/dlq.db
    python -m agentkit.dlq discard --db state/dlq.db <id> --reason "poison payload"
    python -m agentkit.dlq replay --db state/dlq.db --dry-run
    python -m agentkit.dlq replay --db state/dlq.db --demo
    python -m agentkit.dlq replay --db state/dlq.db --crm-url http://127.0.0.1:8080 --source crm

Exit codes: 0 success, 1 a missing record or a replay failure, 2 invalid arguments.
``--demo`` replays the sample CRM and webhook letters against the in-process
mock Acme CRM. ``--dry-run`` does not call a handler and does not change rows.
``--crm-url`` sends ``source=crm`` rows to that HTTP API. The demo token is
``acme-demo-token`` (env ``ACME_CRM_TOKEN`` or ``AGENTKIT_DEMO_CRM_TOKEN``)
and only works against the mock.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from agentkit.connectors.base import ConnectorError
from agentkit.connectors.crm import CRMConnector
from agentkit.connectors.rest import RetryPolicy
from agentkit.mock import AcmeCRM
from agentkit.reliability.dlq import (
    DeadLetterQueue,
    DeadLetterRecord,
    ReplayResult,
    seed_demo,
)

_DEMO_TOKEN = "acme-demo-token"


def _parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--db", required=True, type=Path, help="SQLite file (created if missing)")
    common.add_argument("--json", action="store_true", help="print JSON instead of text")

    parser = argparse.ArgumentParser(
        prog="python -m agentkit.dlq",
        description="List, inspect, discard and replay dead-lettered events.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    list_cmd = sub.add_parser("list", parents=[common], help="list dead letters, newest first")
    list_cmd.add_argument("--status", choices=["pending", "replayed", "discarded"])
    list_cmd.add_argument("--source")
    list_cmd.add_argument("--limit", type=int, default=100)

    inspect = sub.add_parser("inspect", parents=[common], help="show one dead letter")
    inspect.add_argument("record_id")

    sub.add_parser("stats", parents=[common], help="counts by status and source")

    discard = sub.add_parser("discard", parents=[common], help="mark a pending row discarded")
    discard.add_argument("record_id")
    discard.add_argument("--reason", required=True)

    replay = sub.add_parser("replay", parents=[common], help="replay pending rows")
    replay.add_argument("--source")
    replay.add_argument("--id", dest="ids", action="append", help="replay this id (repeatable)")
    replay.add_argument("--limit", type=int, default=100)
    replay.add_argument(
        "--dry-run", action="store_true", help="show what would run; change nothing"
    )
    replay.add_argument("--demo", action="store_true",
                        help="seed sample letters and replay them on the in-process mock CRM")
    replay.add_argument("--crm-url", help="replay crm rows against this HTTP base URL")
    return parser


def _open(path: Path) -> DeadLetterQueue:
    try:
        return DeadLetterQueue(path)
    except sqlite3.OperationalError as err:
        print(f"dlq: cannot open {path}: {err}", file=sys.stderr)
        raise SystemExit(2) from err


def _emit(payload: Any, as_json: bool, text: str) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print(text)


def _short(text: str, limit: int = 80) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 3] + "..."


def _format_list(records: list[DeadLetterRecord]) -> str:
    if not records:
        return "no dead letters"
    lines = []
    for rec in records:
        lines.append(
            f"{rec.id}  {rec.status:<9}  {rec.source:<8}  {rec.operation:<16}  "
            f"attempts={rec.attempts}  {rec.error_type}: {_short(rec.error_message)}"
        )
    return "\n".join(lines)


def _format_record(rec: DeadLetterRecord) -> str:
    payload = json.dumps(rec.payload, indent=2, ensure_ascii=False)
    lines = [
        f"id: {rec.id}",
        f"source: {rec.source}",
        f"operation: {rec.operation}",
        f"status: {rec.status}",
        f"attempts: {rec.attempts}",
        f"error: {rec.error_type}: {rec.error_message}",
        f"request_id: {rec.request_id or '-'}",
        f"idempotency_key: {rec.idempotency_key or '-'}",
        f"created_at: {rec.created_at}",
        f"last_attempt_at: {rec.last_attempt_at}",
        f"replayed_at: {rec.replayed_at or '-'}",
        f"discard_reason: {rec.discard_reason or '-'}",
        "payload:",
        payload,
    ]
    return "\n".join(lines)


def _format_stats(stats: dict[str, Any]) -> str:
    by_status = ", ".join(f"{name} {count}" for name, count in stats["by_status"].items())
    sources = stats["by_source"]
    by_source = ", ".join(f"{name} {count}" for name, count in sources.items()) or "-"
    return f"total: {stats['total']}\nby status: {by_status}\nby source: {by_source}"


def _format_replay(result: ReplayResult) -> str:
    if result.dry_run:
        lines = [f"dry run: {len(result.inspected)} pending record(s) would be replayed"]
        for rec in result.inspected:
            lines.append(
                f"  {rec.id}  {rec.source}  {rec.operation}  "
                f"attempts={rec.attempts}  {rec.error_type}: {_short(rec.error_message)}"
            )
    else:
        lines = [
            (
                f"replayed {len(result.succeeded)}, failed {len(result.failed)}, "
                f"skipped {len(result.skipped)}"
            )
        ]
        lines += [f"  ok    {rid}" for rid in result.succeeded]
        lines += [
            f"  FAIL  {item.id}  {item.error_type}: {_short(item.error_message)}"
            for item in result.failed
        ]
    lines += [f"  skip  {item.id}  {item.reason}" for item in result.skipped]
    return "\n".join(lines)


def _cmd_list(args: argparse.Namespace) -> int:
    with _open(args.db) as queue:
        try:
            records = queue.list(status=args.status, source=args.source, limit=args.limit)
        except ValueError as err:
            print(f"list: {err}", file=sys.stderr)
            return 2
    _emit({"records": [rec.to_dict() for rec in records]}, args.json, _format_list(records))
    return 0


def _cmd_inspect(args: argparse.Namespace) -> int:
    with _open(args.db) as queue:
        rec = queue.get(args.record_id)
    if rec is None:
        print(f"inspect: no dead letter {args.record_id}", file=sys.stderr)
        return 1
    _emit(rec.to_dict(), args.json, _format_record(rec))
    return 0


def _cmd_stats(args: argparse.Namespace) -> int:
    with _open(args.db) as queue:
        stats = queue.stats()
    _emit(stats, args.json, _format_stats(stats))
    return 0


def _cmd_discard(args: argparse.Namespace) -> int:
    with _open(args.db) as queue:
        try:
            rec = queue.discard(args.record_id, reason=args.reason)
        except KeyError:
            print(f"discard: no dead letter {args.record_id}", file=sys.stderr)
            return 1
        except ValueError as err:
            print(f"discard: {err}", file=sys.stderr)
            return 2 if str(err).startswith("reason ") else 1
    text = f"discarded {rec.id}: {rec.discard_reason}"
    _emit(rec.to_dict(), args.json, text)
    return 0


def replay_record(record: DeadLetterRecord, crm: CRMConnector | None) -> None:
    """Replay one sample or CRM row. Poison pills and mapping rejects raise."""
    if record.payload.get("poison") or record.source == "mapping":
        raise ConnectorError(
            f"poison pill in {record.source} {record.operation}: not replayable"
        )
    if record.source == "webhook":
        if not (record.payload.get("id") or record.payload.get("event_id")):
            raise ValueError("webhook payload is missing an id")
        return
    if record.source != "crm":
        raise ValueError(f"no replay handler for source {record.source!r}")
    if crm is None:
        raise ValueError("crm replay needs a connector")
    records = record.payload.get("records")
    if not isinstance(records, list):
        raise TypeError("crm payload needs a records list")
    upsert = record.payload.get("upsert_on")
    if upsert is not None and not isinstance(upsert, str):
        raise TypeError("upsert_on must be a string")
    resource = str(record.payload.get("resource") or "contacts")
    crm.write(resource, records, upsert_on=upsert)


def _using_env(name: str, default: str) -> tuple[str, bool]:
    """Return ``(value, borrowed)``. ``borrowed`` means this process set it just now."""
    current = os.environ.get(name)
    if current:
        return current, False
    os.environ[name] = default
    return default, True


def _release_env(name: str, borrowed: bool) -> None:
    if borrowed:
        os.environ.pop(name, None)


def _open_demo_crm() -> CRMConnector:
    name = "AGENTKIT_DLQ_DEMO_TOKEN"
    token, borrowed = _using_env(name, _DEMO_TOKEN)
    try:
        api = AcmeCRM(token=token)
        return CRMConnector(
            "https://acme.demo",
            token_env=name,
            transport=httpx.MockTransport(api.handle),
            retry=RetryPolicy(max_attempts=1, base_delay=0, jitter=0),
            sleep=lambda _seconds: None,
        )
    finally:
        _release_env(name, borrowed)


def _open_http_crm(url: str) -> CRMConnector:
    if os.environ.get("ACME_CRM_TOKEN"):
        env_name, borrowed = "ACME_CRM_TOKEN", False
    elif os.environ.get("AGENTKIT_DEMO_CRM_TOKEN"):
        env_name, borrowed = "AGENTKIT_DEMO_CRM_TOKEN", False
    else:
        env_name = "ACME_CRM_TOKEN"
        _using_env(env_name, _DEMO_TOKEN)
        borrowed = True
    try:
        return CRMConnector(
            url,
            token_env=env_name,
            retry=RetryPolicy(max_attempts=2, base_delay=0.05, jitter=0),
            timeout=5,
        )
    finally:
        _release_env(env_name, borrowed)


def _cmd_replay(args: argparse.Namespace) -> int:
    if args.demo and args.crm_url:
        print("replay: use either --demo or --crm-url, not both", file=sys.stderr)
        return 2
    if not args.demo and not args.crm_url and not args.dry_run:
        print("replay: pass --dry-run, --demo, or --crm-url", file=sys.stderr)
        return 2
    queue = _open(args.db)
    crm: CRMConnector | None = None
    try:
        if args.demo:
            seed_demo(queue)
        handler: Callable[[DeadLetterRecord], Any] | None = None
        if not args.dry_run:
            crm = _open_demo_crm() if args.demo else _open_http_crm(args.crm_url)

            def handler(record: DeadLetterRecord, _crm: CRMConnector = crm) -> None:
                replay_record(record, _crm)
        try:
            result = queue.replay(
                handler,
                ids=args.ids,
                source=args.source,
                limit=args.limit,
                dry_run=args.dry_run,
            )
        except KeyError as err:
            missing = err.args[0] if err.args else err
            print(f"replay: unknown id {missing}", file=sys.stderr)
            return 1
        except ValueError as err:
            print(f"replay: {err}", file=sys.stderr)
            return 2
    finally:
        if crm is not None:
            crm.close()
        queue.close()
    _emit(result.to_dict(), args.json, _format_replay(result))
    return 0 if result.ok else 1


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    commands = {
        "list": _cmd_list,
        "inspect": _cmd_inspect,
        "stats": _cmd_stats,
        "discard": _cmd_discard,
        "replay": _cmd_replay,
    }
    return commands[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
