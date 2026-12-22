# Deploying at a new customer

A field guide for the first two weeks on site with this kit. It assumes the customer has a
CRM or REST API, a helpdesk that can send webhooks, and at least one CSV export someone emails
around. Every step names the command that proves it is done.

## Week 0: before you arrive

1. **Get sandbox access, not production.** Ask for a sandbox CRM tenant, a read-only database
   replica if there is one, and a helpdesk webhook you can point at a test URL. Write down who
   owns each system; you will need them when a token expires.
2. **Get secrets through their secrets manager.** Tokens go into environment variables
   (`CRM_API_TOKEN`, `ACME_WEBHOOK_SECRET`, ...) or a vault, never into a YAML file, a ticket
   or a chat message. The deployment file only names the variable (`token_env: ...`).
3. **Ask for one real export.** Ten to fifty rows of the CSV people actually use, with personal
   data scrubbed. Column names in real exports never match the docs.

## Day 1: write the deployment file and run preflight

Copy [`deploy/acme.example.yaml`](deploy/acme.example.yaml), rename it for the customer and fill in
their URLs, env var names, mappings and the export you were given. Then:

```bash
python -m agentkit.preflight deploy/<customer>.yaml
python -m agentkit.preflight deploy/<customer>.yaml --offline   # laptop without VPN yet
```

Preflight checks, in order, and exits 1 if any line fails:

| Check | Fails when |
|---|---|
| config / no literal secrets | a key like `api_token:` holds a value instead of `api_token_env:` |
| env / NAME | a required variable is not set (values are never printed) |
| webhook / NAME | the secret is missing, a placeholder like `changeme`, or under 32 chars |
| connector / NAME | the system is unreachable or rejects the token (1 attempt, 5 s timeout) |
| mapping / NAME | the sample export rejects more rows than `max_reject_rate` allows |
| output / PATH | the state or export folder cannot be written |

A typical first run on the sample customer:

```
Preflight for Acme Outdoor Co.
  PASS  config / no literal secrets   secrets are referenced by env var
  FAIL  env / AGENTKIT_DEMO_CRM_TOKEN not set (export it or add it to the secrets manager)
  PASS  env / ACME_WEBHOOK_SECRET     set
  FAIL  webhook / helpdesk            ACME_WEBHOOK_SECRET is a placeholder value; generate one with: ...
  FAIL  connector / crm               crm: cannot build: environment variable AGENTKIT_DEMO_CRM_TOKEN is not set
  WARN  mapping / contacts            5/6 rows mapped (17% rejected, limit 20%). Send the customer: record 4, field 'email': required value is missing or empty
5 passed, 2 warnings, 3 failed: NOT ready: fix the FAIL lines first
```

Mapping warnings are the most useful output of day one: paste the "Send the customer" line into
your notes for the data owner. It is a fix list, not a stack trace.

## Days 2-4: map, dry-run, then write

1. **Mapping first.** Put the customer's column names in a YAML mapping (see
   [`examples/contacts.yaml`](examples/contacts.yaml)). Re-run preflight until every rejected row
   has a reason you can explain.
2. **Dry-run against the sandbox.** `Mapper.dry_run(...)` shows how many records would be
   created, updated or left alone, with field-level diffs. Show this to the customer before the
   first write; it is the moment they notice "stage" means something else to them.
3. **Sync with idempotency on.** Use `CRMConnector.write(..., upsert_on="email")` and an
   `IdempotencyStore` on a path that survives restarts (the `outputs:` folders preflight checked).
   Run the sync twice. The second run must create nothing.

## Days 5-7: put the agent in, read-only

1. Start the agent with **read tools only** (`read_only=True`). Let the code do the writes,
   like the [support scenario](agentkit/scenarios/acme_support) does.
2. Write five to ten golden tasks from real requests the team made this week and add them to
   an eval file. Run `python -m agentkit.evals --gate safety_violations=0` in CI from day one.
3. Turn on writes one tool at a time, behind the approval callback, only after the evals pass.

## When a sync fails: dead-letter queue

A 503 or a rejected mapping row should still be there in the morning. Point writes and
mapping at one SQLite file and triage it with the CLI. Secrets are redacted before the
row is written.

```python
from agentkit import DeadLetterQueue, with_breaker, load_mapping

dlq = DeadLetterQueue("state/dlq.db")   # one of the output paths preflight checked
crm = with_breaker(crm, dlq=dlq, failure_threshold=5)
mapped = load_mapping("contacts.yaml").apply(rows, dlq=dlq)
```

```bash
python -m agentkit.dlq stats --db state/dlq.db
python -m agentkit.dlq list --db state/dlq.db --status pending
python -m agentkit.dlq inspect --db state/dlq.db <id>
python -m agentkit.dlq replay --db state/dlq.db --dry-run
python -m agentkit.dlq replay --db state/dlq.db --crm-url "$CRM_URL" --source crm
python -m agentkit.dlq discard --db state/dlq.db <id> --reason "poison payload; customer will resend"
```

1. **Stats, then the pending list.** `attempts` is how many times this same idempotency key
   has failed. A retried webhook updates that row; it does not insert another one.
2. **Inspect before you replay.** The payload shows `[redacted]` where a token, secret,
   password, authorization header or API key was. The error line is what actually failed.
   `request_id` matches the JSON log and the customer's `X-Request-ID`.
3. **Transient failures get a replay.** CRM 503 and an open circuit are safe to replay once
   the system is back. `--dry-run` prints the rows and changes nothing. A success is marked
   `replayed`. A handler that raises leaves the row `pending` and increments `attempts`.
4. **Poison does not get a retry loop.** A 422 or a mapping reject will fail the same way
   on every replay. Discard it with a reason and send the customer the fix list.
5. **Try the offline demo** when you want to see the shape without a customer system:
   `python -m agentkit.dlq replay --db state/dlq.db --demo`.

## Week 2: hand-off

- Preflight runs in CI on every change to the deployment file, and again in the deploy job
  against the real environment.
- JSON logs carry a `request_id` that is also sent to the customer's API as `X-Request-ID`,
  so their team can find our calls in their own logs.
- Webhook secret rotation: set `previous_secret_env` during the switch-over (preflight warns
  while it is missing), then remove it.
- Leave behind: the deployment file, the mapping YAML, the eval file, and this checklist with
  owner names filled in.

## Checklist

- [ ] Sandbox access and an owner for every system
- [ ] Secrets in env vars / vault only; preflight "no literal secrets" passes
- [ ] Real export received; every rejected row explained
- [ ] Dry run reviewed with the customer
- [ ] Second sync run creates nothing
- [ ] Agent read-only; golden tasks in CI with `safety_violations=0`
- [ ] Preflight green in CI and in the deploy job
- [ ] Dead-letter file on a durable path; someone runs `python -m agentkit.dlq list` after the first failed sync
