# Roadmap

Each milestone ships with tests. Checked items are on `main`.

## M1: Connectors
- [x] `Connector` base interface (read / write / health_check / context manager)
- [x] `RestConnector`: httpx, timeouts, env-var auth, exponential backoff on 429/5xx, `Retry-After`, idempotency keys for POST
- [x] `CSVConnector`: read with filters, append-safe writes, path-traversal guard
- [x] `WebhookReceiver`: HMAC signature verification over the raw body, replay protection
- [x] `SQLConnector` (SQLite / Postgres via SQLAlchemy): schema allowlist, bound params, keyset batches, transactional writes, upsert, read-only mode
- [x] `CRMConnector` with cursor pagination, incremental sync and idempotent upserts, plus an in-process mock "Acme CRM" API

## M2: Schema mapping
- [x] Declarative YAML field mappings (rename, cast, default, compute)
- [x] Pydantic validation and per-record error reports
- [x] Mapping dry-run / diff mode

## M3: Agent
- [x] Expose connectors as LLM tools (JSON schema auto-generated)
- [x] Tool-calling loop with pluggable model provider (OpenAI-compatible / local)
- [x] Guardrails: read-only mode, write confirmation, max tool calls

## M4: Reliability
- [x] Idempotency store (SQLite) for dedup of webhook/agent writes
- [x] Structured JSON logging with request IDs
- [x] Circuit breaker per connector

## M5: Evals
- [x] Golden task set for the sample scenario
- [x] Metrics: tool-call accuracy, mapping accuracy, task success
- [x] Eval run in CI with a mock model

## M6: Ship it
- [x] Sample customer scenario demo (support tickets + CRM + CSV export): `python -m agentkit.scenarios.acme_support`
- [x] Dockerfile + docker-compose with a mock customer API: `docker compose up --build`
- [x] Docs: "deploying at a new customer" playbook ([PLAYBOOK.md](PLAYBOOK.md)) + `python -m agentkit.preflight` deployment checks

## M7b: Source schema drift
- [x] `python -m agentkit.drift`: compare a CSV/JSON export with the mapping's source fields; report new fields, missing required fields, type changes, null-rate jumps
- [x] Exit 1 on breaking drift (CI / cron); `--baseline` for week-over-week compares; optional `drift: true` on a preflight mapping
- [x] Live demo section 9 runs the same checks in the browser on a changed sample export
