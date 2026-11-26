"""Sample customer scenario: Acme Outdoor Co. support tickets -> CRM -> CSV export.

    python -m agentkit.scenarios.acme_support            # offline, no key
    python -m agentkit.scenarios.acme_support --model gpt-4o-mini
"""
from agentkit.scenarios.acme_support.pipeline import (
    Delivery,
    DemoReport,
    SupportPipeline,
    Ticket,
    TriagedTicket,
    flatten,
    run_demo,
    signed,
)
from agentkit.scenarios.acme_support.triage import (
    AccountFacts,
    TriageDecision,
    TriageModel,
    parse_decision,
    policy_priority,
)

__all__ = [
    "AccountFacts",
    "Delivery",
    "DemoReport",
    "SupportPipeline",
    "Ticket",
    "TriageDecision",
    "TriageModel",
    "TriagedTicket",
    "flatten",
    "parse_decision",
    "policy_priority",
    "run_demo",
    "signed",
]
