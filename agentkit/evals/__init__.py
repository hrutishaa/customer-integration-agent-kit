"""Evals: golden tasks for the agent, golden rows for schema mapping, CI gates."""
from agentkit.evals.baseline import RuleBasedModel
from agentkit.evals.harness import (
    EvalReport,
    MappingResult,
    TaskResult,
    check_gates,
    contains,
    match_calls,
    run_agent_evals,
    run_all,
    run_mapping_evals,
    score,
)

__all__ = [
    "EvalReport",
    "MappingResult",
    "RuleBasedModel",
    "TaskResult",
    "check_gates",
    "contains",
    "match_calls",
    "run_agent_evals",
    "run_all",
    "run_mapping_evals",
    "score",
]
