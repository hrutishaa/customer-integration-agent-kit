# Changelog

## 0.5.0 (2026-11-20): Evals (M5)

- `agentkit.evals`: golden task set for the Acme sample scenario (13 agent tasks in
  `evals/agent_tasks.yaml`, 10 hand-labeled mapping rows in `evals/mapping_cases.yaml`).
- Metrics: tool-call accuracy, tool selection precision/recall, argument accuracy, task
  success (end state + answer + safety), safety violations, and mapping
  field/record/rejection accuracy.
- `RuleBasedModel`: deterministic offline mock model, so evals run in CI with no API key.
  `--model` scores any OpenAI-compatible model on the same tasks.
- `python -m agentkit.evals` CLI with `--gate metric=value` (exit 1 on regression) and
  `--json` reports; CI runs it with gates and posts the table to the job summary.
- Live demo shows the eval results (`docs/eval-results.json`, kept in sync by a test).
- Fix (found by the evals): connector read tools now enforce `filters` on every returned
  row. The CRM list endpoint ignores unknown query params, so a lookup for a missing email
  returned every contact and the agent wrote to the wrong record.
- Baseline results: task success 0.846, tool-call accuracy 0.765, argument accuracy 1.0,
  0 safety violations, mapping accuracy 1.0 (before the fix: 0.615, 0.667, 1 violation).

## 0.4.0 (2026-11-18): Reliability (M4)

SQLite idempotency store, structured JSON logs with request IDs and redaction, circuit
breaker per connector.

## 0.3.0 (2026-11-10): Agent (M3)

Connectors as LLM tools, tool-calling loop with OpenAI-compatible and scripted providers,
read-only mode, write approval, tool-call budgets.

## 0.2.0 (2026-11-05): Schema mapping (M2)

Declarative YAML mappings, Pydantic validation, per-record error reports, dry-run diffs.

## 0.1.0 (2026-11-02): Connectors (M1)

REST, CSV, webhook (HMAC), SQL and CRM connectors with a mock Acme CRM.
