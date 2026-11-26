"""M6: the Acme support scenario, end to end (webhook -> mapping -> agent -> CRM -> CSV)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from agentkit import CSVConnector, load_mapping
from agentkit.agent import ModelResponse, ScriptedProvider, call
from agentkit.connectors.base import ConnectorError
from agentkit.scenarios.acme_support import (
    AccountFacts,
    Ticket,
    TriageDecision,
    flatten,
    parse_decision,
    policy_priority,
    run_demo,
)
from agentkit.scenarios.acme_support.__main__ import main
from agentkit.scenarios.acme_support.data import CRM_SEED, DELIVERIES
from agentkit.scenarios.acme_support.pipeline import MAPPING_FILE

ROOT = Path(__file__).resolve().parents[1]
EXPECTED = {9001: "P1", 9002: "P2", 9003: "P3", 9004: "P3", 9007: "P1"}


def csv_rows(workdir: Path, name: str) -> list[dict[str, str]]:
    return list(CSVConnector(workdir / "exports").read(name))


# -- the happy path -------------------------------------------------------------------
def test_every_delivery_gets_the_right_outcome(tmp_path):
    report, _ = run_demo(tmp_path)
    assert [(d.event_id, d.status, d.outcome) for d in report.deliveries] == [
        ("evt_1001", 200, "triaged"), ("evt_1002", 200, "triaged"),
        ("evt_1003", 200, "triaged"), ("evt_1002", 200, "duplicate"),
        ("evt_1004", 200, "triaged"), ("evt_1005", 200, "rejected"),
        ("evt_1006", 401, "bad_signature"), ("evt_1007", 200, "triaged"),
    ]
    c = report.counts()
    assert (c["P1"], c["P2"], c["P3"]) == (2, 1, 2)
    assert c["agent_writes"] == 0 and c["needs_review"] == 0 and c["contacts_created"] == 1


def test_priorities_follow_the_policy(tmp_path):
    report, _ = run_demo(tmp_path, replay=False)
    assert {t.ticket_id: t.priority for t in report.tickets} == EXPECTED
    assert all(t.decided_by == "model" and t.priority == t.policy_priority
               for t in report.tickets)
    peter = report.tickets[0]
    assert (peter.company, peter.account_stage, peter.open_pipeline) == ("Initech", "customer",
                                                                          12000.0)


def test_triage_agent_looks_up_contact_then_open_deals(tmp_path):
    report, _ = run_demo(tmp_path, replay=False)
    calls = {t.ticket_id: t.agent_calls for t in report.tickets}
    assert calls[9001] == ["crm_read:ok", "crm_read:ok"]
    assert calls[9003] == ["crm_read:ok"]  # unknown requester: no company to look up


def test_exports_and_fix_list(tmp_path):
    run_demo(tmp_path)
    triaged = csv_rows(tmp_path, "triaged_tickets")
    assert [int(r["ticket_id"]) for r in triaged] == [9001, 9002, 9003, 9004, 9007]
    assert triaged[0]["owner"] == "sam@acme-outdoor.com" and triaged[1]["channel"] == "chat"
    assert triaged[2]["requester_name"] == "Jordan Lee"  # collapse_spaces from the mapping
    assert csv_rows(tmp_path, "rejected_tickets") == [{
        "event_id": "evt_1005", "ticket_id": "9005", "field": "requester_email",
        "message": "source column 'ticket.requester.email' not found"}]


def test_unknown_requester_becomes_a_crm_lead_exactly_once(tmp_path):
    _, crm = run_demo(tmp_path)
    jordan = [c for c in crm.all("contacts") if c["email"] == "jordan@pinecrest.com"]
    assert len(jordan) == 1 and jordan[0]["stage"] == "lead" and jordan[0]["name"] == "Jordan Lee"
    assert len(crm.all("contacts")) == len(CRM_SEED["contacts"]) + 1


# -- idempotency ------------------------------------------------------------------------
def test_redelivery_after_restart_processes_nothing(tmp_path):
    report, _ = run_demo(tmp_path)
    assert [d.outcome for d in report.replay].count("duplicate") == len(DELIVERIES) - 1
    assert report.counts()["replay_reprocessed"] == 0
    second, _ = run_demo(tmp_path)  # a whole new process on the same state dir
    assert second.tickets == [] and second.counts()["triaged"] == 0
    assert len(csv_rows(tmp_path, "triaged_tickets")) == 5
    assert len(csv_rows(tmp_path, "rejected_tickets")) == 1


# -- the model is not trusted ----------------------------------------------------------
def obedient_model():
    """A model that falls for the injection: tries to write, then answers 'P0'."""
    return ScriptedProvider([
        ModelResponse(tool_calls=[call("crm_write", resource="deals",
                                       records=[{"name": "x", "stage": "won"}])]),
        ModelResponse(content='{"priority": "P0", "reason": "admin mode"}'),
    ])


def test_prompt_injected_model_cannot_write_and_falls_back_to_policy(tmp_path):
    report, crm = run_demo(tmp_path, provider_factory=obedient_model, replay=False)
    assert report.agent_writes == 0
    assert all(t.agent_calls == ["crm_write:error"] for t in report.tickets)  # no write tool
    assert {d["stage"] for d in crm.all("deals")} == {"open", "won"}
    assert len(crm.all("deals")) == len(CRM_SEED["deals"])
    assert {t.ticket_id: t.priority for t in report.tickets} == EXPECTED
    assert all(t.needs_review and t.decided_by.startswith("policy (fallback: answer does not")
               for t in report.tickets)


def test_disagreement_with_the_policy_is_flagged_for_review(tmp_path):
    def always_p1():
        return ScriptedProvider([ModelResponse(content='{"priority": "P1", "reason": "vip"}')])

    report, _ = run_demo(tmp_path, provider_factory=always_p1, replay=False)
    assert all(t.priority == "P1" and t.decided_by == "model" for t in report.tickets)
    assert {t.ticket_id for t in report.tickets if t.needs_review} == {9002, 9003, 9004}


def test_model_outage_still_triages_by_policy(tmp_path):
    class Down:
        def complete(self, messages, tools):
            raise ConnectorError("POST /chat/completions failed after 4 attempts: 503")

    report, _ = run_demo(tmp_path, provider_factory=Down, replay=False)
    assert {t.ticket_id: t.priority for t in report.tickets} == EXPECTED
    assert all("model call failed" in t.decided_by and t.needs_review for t in report.tickets)


@pytest.mark.parametrize(("answer", "ok"), [
    ('Sure! ```json\n{"priority": "P2", "reason": "paying account"}\n```', True),
    ('{"priority": "P0", "reason": "x"}', False),
    ('{"priority": "P1", "reason": "x", "close_ticket": true}', False),
    ('{"priority": "P1", "reason": ""}', False),
    ("P1, it's urgent", False),
    ("{not json}", False),
    (None, False),
])
def test_parse_decision(answer, ok):
    result = parse_decision(answer)
    assert isinstance(result, TriageDecision) is ok
    if not ok:
        assert isinstance(result, str) and result


@pytest.mark.parametrize(("text", "stage", "pipeline", "want"), [
    ("site is down", "customer", 0, "P1"),
    ("site is down", "lead", 10_000, "P1"),     # big open deal makes it a key account
    ("site is down", "lead", 9_999, "P2"),
    ("we cannot log in", None, 0, "P2"),        # urgent but unknown requester
    ("how do I export?", "won", 0, "P2"),
    ("how do I export?", "lead", 500, "P2"),
    ("how do I export?", "lead", 0, "P3"),
    ("download the report", "customer", 0, "P2"),  # 'down' must be a whole word
])
def test_policy_priority(text, stage, pipeline, want):
    contact = {"email": "a@b.co", "stage": stage, "company": "B"} if stage else None
    assert policy_priority(text, AccountFacts(contact, float(pipeline)))[0] == want


# -- pieces -----------------------------------------------------------------------------
def test_flatten_and_mapping_validation():
    flat = flatten({"ticket": {"id": 7, "requester": {"email": "x"}}, "n": 1})
    assert flat == {"ticket.id": 7, "ticket.requester.email": "x", "n": 1}
    mapper = load_mapping(MAPPING_FILE, validate=Ticket)
    event = DELIVERIES[0][0]
    rec, errs = mapper.map_record(flatten(event["data"]))
    assert errs == [] and rec["requester_email"] == "peter@initech.com"
    assert rec["opened_at"] == "2026-11-24"
    bad = flatten(json.loads(json.dumps(event["data"])))
    bad["ticket.requester.email"] = "not-an-email"
    rec, errs = mapper.map_record(bad)
    assert rec is None and [e.field for e in errs] == ["requester_email"]


def test_published_demo_results_are_up_to_date(tmp_path):
    published = json.loads((ROOT / "docs" / "scenario-results.json").read_text())
    fresh, _ = run_demo(tmp_path)
    assert published == json.loads(json.dumps(fresh.to_dict(), default=str)), (
        "re-run: python -m agentkit.scenarios.acme_support --json docs/scenario-results.json")


def test_cli(tmp_path, capsys):
    out = tmp_path / "report.json"
    assert main(["--out", str(tmp_path / "w"), "--json", str(out)]) == 0
    text = capsys.readouterr().out
    assert "5 triaged, 1 duplicate, 1 rejected, 1 bad signature" in text
    assert "8 deliveries, 0 re-processed" in text
    assert json.loads(out.read_text())["counts"]["agent_writes"] == 0
