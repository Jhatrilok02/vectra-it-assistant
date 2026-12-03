"""Prometheus metrics. Label values come only from fixed sets (outcome, reason codes,
stage names, problem kinds): never question text, ids or user names, so the metrics can
not leak PII and cardinality stays bounded.

Multi-worker note: each uvicorn worker keeps its own counters. Run one worker per
container (scale with replicas) or set PROMETHEUS_MULTIPROC_DIR for multiprocess mode.
"""
from __future__ import annotations

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, generate_latest

REGISTRY = CollectorRegistry(auto_describe=True)

ANSWERS = Counter("vectra_answers_total", "Answers returned, by outcome", ["outcome"], registry=REGISTRY)
ABSTENTIONS = Counter("vectra_abstentions_total", "Abstentions, by reason code", ["reason"], registry=REGISTRY)
VALIDATION_PROBLEMS = Counter(
    "vectra_output_validation_problems_total", "Output-guardrail problems found in a draft answer",
    ["kind"], registry=REGISTRY,
)
STAGE_LATENCY = Histogram(
    "vectra_stage_latency_seconds", "Latency per pipeline stage", ["stage"], registry=REGISTRY,
    buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2, 4, 8, 15, 30),
)
OPENAI_ERRORS = Counter("vectra_openai_errors_total", "OpenAI call failures", ["stage", "error"], registry=REGISTRY)
CIRCUIT_STATE = Gauge("vectra_openai_circuit_state", "OpenAI circuit breaker: 0 closed, 1 half-open, 2 open",
                      registry=REGISTRY)
AUDIT_DROPPED = Gauge("vectra_audit_rows_dropped", "Audit rows dropped because the queue was full",
                      registry=REGISTRY)

_STATE = {"closed": 0, "half_open": 1, "open": 2}
_STAGES = {"embedding", "retrieval", "generation", "total"}
_PROBLEM_KINDS = {
    "details not found": "unsupported_specifics",
    "numbers not stated": "unsupported_numbers",
    "sentences not supported": "unsupported_sentences",
    "answer is empty": "empty_answer",
}


def problem_kind(problem: str) -> str:
    for prefix, kind in _PROBLEM_KINDS.items():
        if problem.startswith(prefix):
            return kind
    return "citation"  # validate_citations problems (unknown id, quote not found, ...)


def set_circuit_state(state: str) -> None:
    CIRCUIT_STATE.set(_STATE.get(state, 0))


def record_answer(trace) -> None:
    """Called once per request with the pipeline Trace."""
    if trace.abstain_reason:
        ANSWERS.labels("abstained").inc()
        ABSTENTIONS.labels(trace.abstain_reason).inc()
    else:
        ANSWERS.labels("answered").inc()
    for p in trace.validation_problems:
        VALIDATION_PROBLEMS.labels(problem_kind(p)).inc()
    for stage, ms in trace.timings_ms.items():
        if stage in _STAGES:
            STAGE_LATENCY.labels(stage).observe(ms / 1000)


def render() -> bytes:
    from app.database.repositories import _audit_writer

    AUDIT_DROPPED.set(_audit_writer.dropped)
    return generate_latest(REGISTRY)
