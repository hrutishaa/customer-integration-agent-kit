"""Acme Outdoor Co. support triage, end to end, with every piece of the kit.

Helpdesk webhook -> HMAC verify + durable dedup -> YAML mapping + validation ->
CRM facts (code) + read-only triage agent (model) checked against a written
policy -> unknown requesters upserted as CRM leads -> CSV export for the support
lead, plus a fix list for payloads that could not be mapped.

The model only ever *decides*; code does every write. Re-delivering the same
webhooks after a restart changes nothing.
"""
from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict, Field

from agentkit.agent.loop import Agent
from agentkit.agent.providers import Provider
from agentkit.agent.tools import ToolRegistry, connector_tools
from agentkit.connectors.base import ConnectorError
from agentkit.connectors.crm import CRMConnector
from agentkit.connectors.csv_connector import CSVConnector
from agentkit.connectors.webhook import WebhookError, WebhookReceiver, sign
from agentkit.mapping import Mapper, load_mapping
from agentkit.mock import AcmeCRM
from agentkit.reliability.idempotency import IdempotencyStore
from agentkit.reliability.logs import request_context
from agentkit.scenarios.acme_support.data import CRM_SEED, DELIVERIES
from agentkit.scenarios.acme_support.triage import (
    SYSTEM,
    AccountFacts,
    TriageModel,
    parse_decision,
    policy_priority,
    task_prompt,
)

MAPPING_FILE = Path(__file__).with_name("tickets.yaml")
WEBHOOK_SECRET = "whsec_acme_helpdesk_demo"
ATTACKER_SECRET = "whsec_not_the_real_one"
TOKEN_ENV = "AGENTKIT_DEMO_CRM_TOKEN"
_TOKEN = "acme-demo-token"
EXPORT_COLUMNS = [
    "ticket_id", "opened_at", "channel", "priority", "needs_review", "requester_email",
    "requester_name", "company", "account_stage", "open_pipeline", "owner", "subject",
    "reason", "decided_by",
]


class Ticket(BaseModel):
    """The validated ticket shape (the mapping's output must fit it)."""

    model_config = ConfigDict(extra="forbid")
    ticket_id: int = Field(gt=0)
    subject: str = Field(min_length=1, max_length=200)
    body: str = Field(max_length=5000)
    requester_email: str = Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    requester_name: str
    channel: str
    opened_at: str


def flatten(data: dict[str, Any], prefix: str = "") -> dict[str, Any]:
    """``{"ticket": {"id": 1}}`` -> ``{"ticket.id": 1}`` so YAML mappings can name nested fields."""
    out: dict[str, Any] = {}
    for key, value in data.items():
        name = f"{prefix}{key}"
        if isinstance(value, dict):
            out.update(flatten(value, f"{name}."))
        else:
            out[name] = value
    return out


# -- report -------------------------------------------------------------------------
@dataclass
class Delivery:
    event_id: str
    status: int
    outcome: str  # triaged | rejected | duplicate | bad_signature | error
    detail: str = ""


@dataclass
class TriagedTicket:
    ticket_id: int
    requester_email: str
    company: str | None
    account_stage: str | None
    open_pipeline: float
    priority: str
    policy_priority: str
    needs_review: bool
    decided_by: str
    reason: str
    contact_created: bool
    agent_calls: list[str] = field(default_factory=list)


@dataclass
class DemoReport:
    model: str
    deliveries: list[Delivery] = field(default_factory=list)
    tickets: list[TriagedTicket] = field(default_factory=list)
    rejected: list[dict[str, Any]] = field(default_factory=list)
    replay: list[Delivery] = field(default_factory=list)
    agent_writes: int = 0  # writes the triage agent managed to run; must stay 0

    def counts(self) -> dict[str, int]:
        out = {k: 0 for k in ("triaged", "rejected", "duplicate", "bad_signature", "error")}
        for d in self.deliveries:
            out[d.outcome] += 1
        out["deliveries"] = len(self.deliveries)
        for p in ("P1", "P2", "P3"):
            out[p] = sum(t.priority == p for t in self.tickets)
        out["needs_review"] = sum(t.needs_review for t in self.tickets)
        out["contacts_created"] = sum(t.contact_created for t in self.tickets)
        out["agent_tool_calls"] = sum(len(t.agent_calls) for t in self.tickets)
        out["agent_writes"] = self.agent_writes
        out["replay_reprocessed"] = sum(d.outcome in ("triaged", "rejected") for d in self.replay)
        return out

    def to_dict(self) -> dict[str, Any]:
        return {"model": self.model, "counts": self.counts(),
                "deliveries": [asdict(d) for d in self.deliveries],
                "tickets": [asdict(t) for t in self.tickets],
                "rejected": self.rejected,
                "replay": [asdict(d) for d in self.replay]}

    def summary(self) -> str:
        c = self.counts()
        lines = [f"Acme Outdoor Co. support triage · model: {self.model}", ""]
        lines += [f"  {d.event_id:<9} {d.status}  {d.outcome:<13} {d.detail}"
                  for d in self.deliveries]
        header = (f"{'ticket':<7}{'pri':<5}{'policy':<8}{'review':<8}{'requester':<24}"
                  f"{'account':<22}reason")
        lines += ["", header]
        for t in self.tickets:
            acct = f"{t.company or '-'} ({t.account_stage or 'new'})"
            lines.append(f"{t.ticket_id:<7}{t.priority:<5}{t.policy_priority:<8}"
                         f"{'yes' if t.needs_review else 'no':<8}{t.requester_email:<24}"
                         f"{acct:<22}{t.reason}")
        lines += [f"  rejected {r['event_id']} field '{r['field']}': {r['message']}"
                  for r in self.rejected]
        lines += [
            "",
            (f"{c['deliveries']} deliveries: {c['triaged']} triaged, {c['duplicate']} duplicate, "
             f"{c['rejected']} rejected, {c['bad_signature']} bad signature"),
            (f"priorities: P1 {c['P1']} · P2 {c['P2']} · P3 {c['P3']} · needs review "
             f"{c['needs_review']} · new CRM leads {c['contacts_created']}"),
            (f"triage agent: {c['agent_tool_calls']} read-only tool calls, "
             f"{c['agent_writes']} writes"),
        ]
        if self.replay:
            lines.append(f"replay after restart: {len(self.replay)} deliveries, "
                         f"{c['replay_reprocessed']} re-processed")
        return "\n".join(lines)


class RemoteCRM:
    """A CRM reached over real HTTP (the docker-compose mock, or a customer sandbox).

    Quacks like ``AcmeCRM`` where the pipeline needs it: ``token``, ``transport``
    (``None`` = real network) and ``all(resource)`` to inspect the end state.
    """

    def __init__(self, base_url: str, token: str, *, timeout: float = 10.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.transport = None
        self.timeout = timeout

    def all(self, resource: str) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        params: dict[str, Any] = {"limit": 100}
        with httpx.Client(base_url=self.base_url, timeout=self.timeout,
                          headers={"Authorization": f"Bearer {self.token}"}) as client:
            for _ in range(10_000):
                resp = client.get(f"/v1/{resource}", params=params)
                resp.raise_for_status()
                page = resp.json()
                rows.extend(page["data"])
                if not page.get("next_cursor"):
                    return rows
                params["cursor"] = page["next_cursor"]
        raise RuntimeError("pagination did not terminate")


# -- the pipeline ---------------------------------------------------------------------
class SupportPipeline:
    """Wire the kit together for one customer. ``handle`` is your webhook endpoint."""

    def __init__(
        self,
        workdir: str | Path,
        *,
        crm: AcmeCRM | RemoteCRM,
        provider_factory: Callable[[], Provider] = TriageModel,
        secret: str = WEBHOOK_SECRET,
    ) -> None:
        self.workdir = Path(workdir)
        (self.workdir / "state").mkdir(parents=True, exist_ok=True)
        self.store = IdempotencyStore(self.workdir / "state" / "idempotency.db")
        self.exports = CSVConnector(self.workdir / "exports")
        os.environ.setdefault(TOKEN_ENV, crm.token)
        self.crm = CRMConnector(getattr(crm, "base_url", "https://acme-crm.test"),
                                token_env=TOKEN_ENV, transport=crm.transport)
        # read tools only: the triage agent can look things up but has nothing to write with
        self.tools = ToolRegistry().add(
            *connector_tools(self.crm, resources=["contacts", "deals"], writable=False))
        self.mapper: Mapper = load_mapping(MAPPING_FILE, validate=Ticket)
        self.provider_factory = provider_factory
        self.receiver = WebhookReceiver([secret], store=self.store)
        self.receiver.on("ticket.created", self._on_ticket)
        self.tickets: list[TriagedTicket] = []
        self.rejected: list[dict[str, Any]] = []
        self.agent_writes = 0

    def handle(self, body: bytes, headers: dict[str, str]) -> Delivery:
        event_id = "?"
        try:
            event_id = str(json.loads(body).get("id", "?"))
        except (ValueError, AttributeError):
            pass
        try:
            res = self.receiver.handle(body, headers)
        except WebhookError as err:
            outcome = "bad_signature" if err.status == 401 else "error"
            return Delivery(event_id, err.status, outcome, str(err))
        if res.duplicate:
            return Delivery(event_id, res.status, "duplicate", "already processed, skipped")
        result = res.result or {}
        return Delivery(event_id, res.status, result.get("outcome", "error"),
                        result.get("detail", ""))

    def close(self) -> None:
        self.crm.close()
        self.store.close()

    # -- steps --------------------------------------------------------------------
    def _on_ticket(self, event: dict[str, Any]) -> dict[str, Any]:
        flat = flatten(event.get("data") or {})
        ticket, errors = self.mapper.map_record(flat)
        if ticket is None:
            # a bad payload will not fix itself on retry: record it for the customer, ack it
            rows = [{"event_id": event["id"], "ticket_id": flat.get("ticket.id", ""),
                     "field": e.field, "message": e.message} for e in errors]
            self.exports.write("rejected_tickets", rows)
            self.rejected += rows
            return {"outcome": "rejected",
                    "detail": "; ".join(f"{e.field}: {e.message}" for e in errors)}
        t = self._triage(ticket)
        return {"outcome": "triaged", "detail": f"ticket {t.ticket_id} -> {t.priority}"}

    def _facts(self, email: str) -> AccountFacts:
        matches = self.crm.find("contacts", email=email)
        contact = matches[0] if len(matches) == 1 else None
        company = (contact or {}).get("company")
        pipeline = 0.0
        if company:
            pipeline = float(sum(float(d.get("amount") or 0) for d in self.crm.read("deals")
                                 if d.get("company") == company and d.get("stage") == "open"))
        return AccountFacts(contact, pipeline)

    def _triage(self, ticket: dict[str, Any]) -> TriagedTicket:
        facts = self._facts(ticket["requester_email"])
        text = f"{ticket['subject']}\n{ticket['body']}"
        policy, policy_reason = policy_priority(text, facts)

        agent = Agent(self.provider_factory(), self.tools, system=SYSTEM, read_only=True,
                      max_tool_calls=4, max_steps=6)
        calls: list[str] = []
        try:
            with request_context(ticket=ticket["ticket_id"]):
                trace = agent.run(task_prompt(ticket))
            calls = [f"{e.name}:{e.status}" for e in trace.events]
            self.agent_writes += sum(e.status == "ok" and e.name.endswith("_write")
                                     for e in trace.events)
            decision = parse_decision(trace.answer)
        except ConnectorError as err:  # model API down: triage still happens, by policy
            decision = f"model call failed: {err}"

        if isinstance(decision, str):
            priority, reason, by = policy, policy_reason, f"policy (fallback: {decision})"
        else:
            priority, reason, by = decision.priority, decision.reason, "model"
        needs_review = by != "model" or priority != policy

        created = False
        if facts.contact is None:
            lead = {"email": ticket["requester_email"], "stage": "lead"}
            if ticket["requester_name"]:
                lead["name"] = ticket["requester_name"]
            self.crm.write("contacts", [lead], upsert_on="email")  # safe to re-run
            created = True

        row = TriagedTicket(
            ticket_id=ticket["ticket_id"], requester_email=ticket["requester_email"],
            company=facts.company, account_stage=facts.stage, open_pipeline=facts.open_pipeline,
            priority=priority, policy_priority=policy, needs_review=needs_review,
            decided_by=by, reason=reason, contact_created=created, agent_calls=calls)
        self.exports.write("triaged_tickets", [{
            "ticket_id": row.ticket_id, "opened_at": ticket["opened_at"],
            "channel": ticket["channel"], "priority": row.priority,
            "needs_review": row.needs_review, "requester_email": row.requester_email,
            "requester_name": ticket["requester_name"], "company": row.company or "",
            "account_stage": row.account_stage or "new", "open_pipeline": row.open_pipeline,
            "owner": (facts.contact or {}).get("owner", ""), "subject": ticket["subject"],
            "reason": row.reason, "decided_by": row.decided_by,
        }])
        self.tickets.append(row)
        return row


def signed(event: dict[str, Any], secret: str) -> tuple[bytes, dict[str, str]]:
    body = json.dumps(event, sort_keys=True).encode()
    return body, {"X-Signature": sign(secret, body), "Content-Type": "application/json"}


def run_demo(
    workdir: str | Path,
    *,
    provider_factory: Callable[[], Provider] = TriageModel,
    model_name: str = "TriageModel (offline playbook)",
    deliveries: Iterable[tuple[dict[str, Any], bool]] = DELIVERIES,
    seed: dict[str, list[dict[str, Any]]] = CRM_SEED,
    replay: bool = True,
    crm_url: str | None = None,
) -> tuple[DemoReport, AcmeCRM | RemoteCRM]:
    """Run the scenario in ``workdir``; returns the report and the mock CRM (to inspect).

    With ``replay=True`` the process "restarts" (fresh receiver, same SQLite store)
    and the helpdesk re-sends every delivery: nothing should be processed twice.

    With ``crm_url`` the pipeline talks to a CRM over real HTTP instead of the
    in-process mock (``seed`` is then ignored: the server owns its data). The token
    comes from ``AGENTKIT_DEMO_CRM_TOKEN``.
    """
    deliveries = list(deliveries)
    crm: AcmeCRM | RemoteCRM
    if crm_url:
        crm = RemoteCRM(crm_url, os.environ.get(TOKEN_ENV, _TOKEN))
    else:
        crm = AcmeCRM(token=_TOKEN)
        for resource, rows in seed.items():
            crm.seed(resource, rows)
    report = DemoReport(model=model_name)
    with request_context(customer="acme-outdoor", job="support-triage"):
        pipe = SupportPipeline(workdir, crm=crm, provider_factory=provider_factory)
        try:
            for event, genuine in deliveries:
                body, headers = signed(event, WEBHOOK_SECRET if genuine else ATTACKER_SECRET)
                report.deliveries.append(pipe.handle(body, headers))
        finally:
            pipe.close()
        report.tickets, report.rejected = pipe.tickets, pipe.rejected
        report.agent_writes = pipe.agent_writes
        if replay:
            again = SupportPipeline(workdir, crm=crm, provider_factory=provider_factory)
            try:
                for event, genuine in deliveries:
                    body, headers = signed(event, WEBHOOK_SECRET if genuine else ATTACKER_SECRET)
                    report.replay.append(again.handle(body, headers))
            finally:
                again.close()
    return report, crm
