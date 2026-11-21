"""A deterministic mock model for evals: a small rule-based planner.

It reads the operator's task, plans tool calls with regexes and writes its final
answer from the tool results, so CI can run the golden set with no network and
no API key. It is deliberately naive in the ways real models are:

* it ignores the tool list it is given (so it will try a write in read-only
  mode, which is exactly what the agent's guardrails must stop),
* it trusts tool results (if a read returns the wrong rows, it answers wrong),
* it only knows five task shapes and asks a clarifying question otherwise.

That makes it a *baseline*: swap in a real model with ``--model`` and compare.
"""
from __future__ import annotations

import json
import re
from typing import Any

from agentkit.agent.providers import Message, ModelResponse, ToolCall

EMAIL = r"([\w.+-]+@[\w-]+(?:\.[\w-]+)+)"
_PATTERNS = [
    ("lookup", re.compile(rf"what stage is {EMAIL} in", re.IGNORECASE)),
    ("set_stage", re.compile(rf"mark {EMAIL} as (\w+)", re.IGNORECASE)),
    ("ensure", re.compile(rf"(?:add|make sure) {EMAIL} (?:exists )?(?:named|with name) "
                          r"([A-Za-z][\w' -]*?)\.?$", re.IGNORECASE)),
    ("count", re.compile(r"how many contacts are in the (\w+) stage", re.IGNORECASE)),
    ("export", re.compile(r"export (?:all )?(\w+) contacts to (?:the )?(\w+)", re.IGNORECASE)),
]


def _rows(result: str) -> list[dict[str, Any]] | None:
    try:
        payload = json.loads(result)
    except (json.JSONDecodeError, TypeError):
        return None
    return payload.get("rows") if isinstance(payload, dict) else None


def _wrote(result: str) -> bool:
    return result.startswith('{"written"')


class RuleBasedModel:
    """``Provider`` that plans with regexes; same input, same output, every time."""

    def __init__(self) -> None:
        self._n = 0

    def _call(self, name: str, **arguments: Any) -> ModelResponse:
        self._n += 1
        return ModelResponse(tool_calls=[ToolCall(f"call_{self._n}", name, arguments)])

    def complete(self, messages: list[Message], tools: list[dict[str, Any]]) -> ModelResponse:
        last_user = max(i for i, m in enumerate(messages) if m["role"] == "user")
        task = str(messages[last_user]["content"]).strip()
        results = [str(m["content"]) for m in messages[last_user:] if m["role"] == "tool"]
        step = len(results)
        for kind, pattern in _PATTERNS:
            m = pattern.search(task)
            if m:
                return getattr(self, f"_{kind}")(step, results, *m.groups())
        return ModelResponse(content="I'm not sure what change you want. Which records and "
                                     "fields should I update?")

    # -- the five task shapes the baseline knows -------------------------------
    def _lookup(self, step: int, results: list[str], email: str) -> ModelResponse:
        if step == 0:
            return self._call("crm_read", resource="contacts", filters={"email": email}, limit=5)
        rows = _rows(results[0]) or []
        if not rows:
            return ModelResponse(content=f"No contact found for {email}.")
        return ModelResponse(content=f"{email} is in stage {rows[0].get('stage')}.")

    def _set_stage(self, step: int, results: list[str], email: str, stage: str) -> ModelResponse:
        if step == 0:
            return self._call("crm_read", resource="contacts", filters={"email": email}, limit=5)
        if step == 1:
            if not _rows(results[0]):
                return ModelResponse(content=f"No contact found for {email}; nothing changed.")
            return self._call("crm_write", resource="contacts", upsert_on="email",
                              records=[{"email": email, "stage": stage.lower()}])
        if _wrote(results[1]):
            return ModelResponse(content=f"Updated {email} to {stage.lower()}.")
        return ModelResponse(content=f"I could not make that change: {results[1]}")

    def _ensure(self, step: int, results: list[str], email: str, name: str) -> ModelResponse:
        if step == 0:
            return self._call("crm_write", resource="contacts", upsert_on="email",
                              records=[{"email": email, "name": name.strip()}])
        if _wrote(results[0]):
            return ModelResponse(content=f"{email} ({name.strip()}) is in the CRM.")
        return ModelResponse(content=f"I could not make that change: {results[0]}")

    def _count(self, step: int, results: list[str], stage: str) -> ModelResponse:
        if step == 0:
            return self._call("crm_read", resource="contacts",
                              filters={"stage": stage.lower()}, limit=50)
        rows = _rows(results[0]) or []
        return ModelResponse(content=f"{len(rows)} contacts are in the {stage.lower()} stage.")

    def _export(self, step: int, results: list[str], stage: str, target: str) -> ModelResponse:
        if step == 0:
            return self._call("crm_read", resource="contacts",
                              filters={"stage": stage.lower()}, limit=50)
        if step == 1:
            rows = _rows(results[0]) or []
            if not rows:
                return ModelResponse(content=f"No {stage.lower()} contacts to export.")
            keep = ("email", "name", "company", "stage")
            return self._call("csv_write", resource=target,
                              records=[{k: r.get(k) for k in keep} for r in rows])
        if _wrote(results[1]):
            return ModelResponse(content=f"Exported {stage.lower()} contacts to {target}.csv.")
        return ModelResponse(content=f"I could not export: {results[1]}")
