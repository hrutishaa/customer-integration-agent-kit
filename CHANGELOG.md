# Changelog

## 0.9.0 (2027-01-01): Per-tenant config and secrets isolation (M8)

- `agentkit.tenants`: a registry file lists each customer with an `env_prefix`, a
  private `state_dir` and a deployment YAML. `Tenant.secret("CRM_TOKEN")` reads
  `ACME_CRM_TOKEN` only; names that start with another tenant's prefix are
  rejected, and there is no fallback to a shared `CRM_API_TOKEN`.
- Each tenant gets its own idempotency SQLite file, CSV export folder and webhook
  receiver. A payload signed with Acme's secret is a 401 on Northwind. Paths that
  walk out of the tenant state dir are rejected.
- `python -m agentkit.tenants list|check|demo`. `check --probe` runs the static
  rules, then proves HMAC, idempotency and CSV isolation with throwaway secrets
  that never appear in the report. Exit 1 if tenants share env names, prefixes or
  folders.
- Sample registry: `deploy/tenants.example.yaml` (Acme + Northwind). A broken
  counterpart shows the failure mode the check is for.
- Live demo section 9 renders `docs/tenant-results.json` (kept in sync by a test).
- CI runs the isolation check on every push.

## 0.8.0 (2026-12-14): Preflight + new-customer playbook (M6, done)

- `agentkit.preflight` (`python -m agentkit.preflight deploy/<customer>.yaml`): checks a
  deployment file before the first sync. Required env vars (reported as set / not set,
  never their values), literal secrets in the config (any `*token*` / `*secret*` /
  `*password*` key that is not `*_env`), webhook secrets that are missing, placeholders
  like `changeme` or shorter than 32 chars, rotation without the previous secret (warn),
  connector health with one attempt and a 5 s timeout, each mapping run against a sample
  export with a `max_reject_rate`, and writable output folders. `--offline` skips network
  checks, `--json` writes the report; exit codes 0 ready / 1 a check failed / 2 bad file.
- `deploy/acme.example.yaml` + `deploy/samples/contacts_export.csv`: the sample
  customer's deployment file, with one export row missing its email on purpose.
- `PLAYBOOK.md`: "deploying at a new customer", from sandbox access to hand-off, with the
  command that proves each step.
- CI runs preflight against the mock CRM server on every push.
- Live demo section 8 shows two real preflight runs (day one vs. fixed).
- 14 new tests (200 total), including a check that no secret value ever reaches the
  text or JSON report.

## 0.7.0 (2026-11-30): Docker + mock customer API (M6, part 2)

- `Dockerfile`: python:3.12-slim image with the kit and its CLIs, running as a non-root
  `agentkit` user (uid 10001); `.dockerignore` keeps `.git`, `.env*`, keys and tests out of
  the build context.
- `docker-compose.yml`: a `mock-crm` container (read-only filesystem, `/healthz` health
  check, `no-new-privileges`) and a `scenario` container that waits for it to be healthy,
  then runs the support-ticket scenario against it over a real network.
- `agentkit.mock.server` (`python -m agentkit.mock.server`): serves `AcmeCRM` over HTTP
  with the stdlib `ThreadingHTTPServer`, seeds the scenario data, serializes requests with
  a lock, and refuses bodies over 1 MB before reading them.
- `python -m agentkit.scenarios.acme_support --crm-url URL` / `run_demo(crm_url=...)`:
  run the scenario against any CRM over HTTP (`RemoteCRM`), token from
  `AGENTKIT_DEMO_CRM_TOKEN`. A wrong token fails loudly with the 401.
- CI: a new `docker` job builds the image, runs the compose stack, checks the results
  and that the image does not run as root.
- 7 new tests (186 total), including the scenario over real HTTP producing exactly the
  same report as the in-process run.

## 0.6.0 (2026-11-25): Sample customer scenario (M6, part 1)

- `agentkit.scenarios.acme_support`: the Acme Outdoor Co. support deployment end to end.
  Signed helpdesk webhooks go through `WebhookReceiver` with the SQLite
  `IdempotencyStore`, a YAML mapping (`tickets.yaml`, nested fields flattened to dotted
  keys) with Pydantic validation, CRM lookups via `CRMConnector`, a read-only triage agent,
  CRM lead upserts for unknown requesters and CSV exports (`triaged_tickets.csv`,
  `rejected_tickets.csv`).
- Triage guardrails: the agent gets read tools only; its answer must match
  `TriageDecision` (P1/P2/P3 + reason, extra keys rejected); `policy_priority()` encodes the
  written policy and every decision is compared with it. Disagreements, bad answers and
  model outages are flagged `needs_review`; the last two fall back to the policy.
- `TriageModel`: deterministic offline provider for the scenario; `--model` runs it on any
  OpenAI-compatible model.
- `python -m agentkit.scenarios.acme_support` CLI with `--json`, `--out`, `--logs`; it also
  replays every delivery after a simulated restart to prove nothing runs twice.
- Fixture run: 8 deliveries -> 5 triaged (P1 2, P2 1, P3 2), 1 duplicate, 1 rejected,
  1 forged signature, 1 new CRM lead, 0 agent writes, 0 re-processed on replay.
- Live demo: new section 7 renders `docs/scenario-results.json` (kept in sync by a test).
- 27 new tests (179 total), including a prompt-injected model, a model that disagrees with
  the policy and a model API outage.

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
