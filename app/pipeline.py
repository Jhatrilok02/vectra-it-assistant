"""End-to-end orchestration for answer(question).

input guardrail -> hybrid retrieval -> evidence validation (deterministic abstain)
-> grounded generation -> output guardrail (retry once, else abstain) -> audit

`answer()` returns only the public contract. `answer_with_trace()` also returns the
internal trace (scores, reasons, timings) used by evaluation and logs. The trace never
contains the raw question.
"""
from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass, field

import openai
from sqlalchemy import Engine
from sqlalchemy.exc import DBAPIError

from app.config import Settings, get_settings
from app.database.connection import get_session_factory
from app.database.repositories import write_audit
from app.generation.answer_generator import AnswerGenerator, GenerationError, OpenAIAnswerGenerator
from app.guardrails.input_guardrail import InputRejected, guard_input
from app.guardrails.output_guardrail import check_output
from app.retrieval.embeddings import Embedder, OpenAIEmbedder
from app.retrieval.evidence_validator import validate_evidence
from app.observability import OPENAI_ERRORS, record_answer, set_circuit_state
from app.resilience import CircuitBreaker, CircuitOpen, Deadline, DeadlineExceeded
from app.retrieval.hybrid_search import hybrid_retrieve
from app.security.authentication import current_requester
from app.schemas.response import AnswerResponse

log = logging.getLogger(__name__)

REFUSAL_MESSAGE = (
    "I can't help with that request. I can only answer IT questions from the approved "
    "knowledge base. Please raise an IT support ticket if you need assistance."
)
UNAVAILABLE_MESSAGE = (
    "The IT assistant is temporarily unavailable. Please raise an IT support ticket, "
    "or try again in a few minutes."
)
TIMEOUT_MESSAGE = (
    "This is taking longer than expected. Please try again, or raise an IT support ticket."
)


@dataclass
class Trace:
    request_id: str
    masked_question: str = ""
    pii_types: list[str] = field(default_factory=list)
    injection_flags: list[str] = field(default_factory=list)
    retrieved: list[dict] = field(default_factory=list)       # ranked candidates (pre-validation)
    evidence: list[dict] = field(default_factory=list)        # what the LLM saw
    dropped: list[str] = field(default_factory=list)
    top_similarity: float | None = None
    abstain_reason: str | None = None
    validation_problems: list[str] = field(default_factory=list)
    attempts: int = 0
    timings_ms: dict[str, float] = field(default_factory=dict)


class RAGPipeline:
    def __init__(
        self,
        embedder: Embedder | None = None,
        generator: AnswerGenerator | None = None,
        engine: Engine | None = None,
        settings: Settings | None = None,
        audit: bool = True,
        breaker: CircuitBreaker | None = None,
    ):
        self.s = settings or get_settings()
        self.embedder = embedder or OpenAIEmbedder(self.s)
        self.generator = generator or OpenAIAnswerGenerator(self.s)
        self.engine = engine
        self.Session = get_session_factory(engine)
        self.audit = audit
        self.breaker = breaker or CircuitBreaker(self.s.circuit_failure_threshold, self.s.circuit_reset_s)

    def _abstain(self, trace: Trace, reason: str, message: str | None = None) -> AnswerResponse:
        trace.abstain_reason = reason
        return AnswerResponse(answer=message or self.s.abstain_message, citations=[], abstained=True)

    def answer_with_trace(self, question: object, request_id: str | None = None) -> tuple[AnswerResponse, Trace]:
        t0 = time.perf_counter()
        trace = Trace(request_id=request_id or uuid.uuid4().hex)
        deadline = Deadline(self.s.request_timeout_s)
        try:
            resp = self._run(question, trace, deadline)
        except InputRejected as exc:
            trace.masked_question = "<rejected>"
            resp = self._abstain(trace, f"input_{exc.reason}", f"{exc} {self.s.abstain_message}")
        except GenerationError as exc:
            log.error("generation_error", extra={"request_id": trace.request_id, "error": str(exc)[:200]})
            resp = self._abstain(trace, "generation_error")
        except DeadlineExceeded:
            resp = self._abstain(trace, "timeout", TIMEOUT_MESSAGE)
        except CircuitOpen:
            resp = self._abstain(trace, "llm_unavailable", UNAVAILABLE_MESSAGE)
        except openai.APIError as exc:
            log.error("openai_error", extra={"request_id": trace.request_id, "exc_type": type(exc).__name__})
            resp = self._abstain(trace, "llm_unavailable", UNAVAILABLE_MESSAGE)
        except DBAPIError as exc:
            log.error("database_error", extra={"request_id": trace.request_id, "exc_type": type(exc).__name__})
            resp = self._abstain(trace, "db_unavailable", UNAVAILABLE_MESSAGE)
        trace.timings_ms["total"] = round((time.perf_counter() - t0) * 1000, 1)

        log.info(
            "answer",
            extra={
                "request_id": trace.request_id,
                "abstained": resp.abstained,
                "abstain_reason": trace.abstain_reason,
                "citations": resp.citations,
                "retrieved_doc_ids": [r["doc_id"] for r in trace.retrieved],
                "top_similarity": trace.top_similarity,
                "pii_types": trace.pii_types,
                "injection_flags": trace.injection_flags,
                "timings_ms": trace.timings_ms,
            },
        )
        record_answer(trace)
        if self.audit:
            write_audit(
                self.engine,
                request_id=trace.request_id,
                sanitized_question=trace.masked_question[:2000],
                pii_types=trace.pii_types,
                injection_flags=trace.injection_flags,
                retrieved_doc_ids=sorted({r["doc_id"] for r in trace.retrieved}),
                citation_ids=resp.citations,
                abstained=resp.abstained,
                abstain_reason=trace.abstain_reason,
                top_similarity=trace.top_similarity,
                latency_ms=int(trace.timings_ms["total"]),
                requester_hash=current_requester.get(),
            )
        return resp, trace

    def _openai_call(self, fn, deadline: Deadline, stage: str):
        """Runs one OpenAI call inside the remaining budget and through the circuit breaker.

        Per-call timeout = min(configured timeout, time left). SDK retries are only allowed
        when the remaining budget can cover every attempt at the configured timeout.
        """
        left = deadline.require(self.s.min_stage_budget_s, stage)
        try:
            self.breaker.before_call()
        except CircuitOpen:
            OPENAI_ERRORS.labels(stage, "circuit_open").inc()
            raise
        timeout = min(self.s.openai_timeout_s, left)
        retries = self.s.openai_max_retries if left >= self.s.openai_timeout_s * (self.s.openai_max_retries + 1) else 0
        try:
            result = fn(timeout=timeout, max_retries=retries)
        except openai.APIError as exc:
            self.breaker.record_failure()
            OPENAI_ERRORS.labels(stage, type(exc).__name__).inc()
            raise
        except Exception:
            self.breaker.record_success()  # the API answered; the problem is elsewhere
            raise
        else:
            self.breaker.record_success()
        finally:
            set_circuit_state(self.breaker.state)
        return result

    def _run(self, question: object, trace: Trace, deadline: Deadline) -> AnswerResponse:
        g = guard_input(question, self.s.max_question_chars)
        trace.masked_question, trace.pii_types, trace.injection_flags = g.masked_question, g.pii_types, g.injection_flags
        if g.blocked:
            return self._abstain(trace, "blocked_injection", REFUSAL_MESSAGE)

        t_emb = time.perf_counter()
        qvec = self._openai_call(
            lambda **kw: self.embedder.embed_query(g.retrieval_question, **kw), deadline, "embedding"
        )
        trace.timings_ms["embedding"] = round((time.perf_counter() - t_emb) * 1000, 1)

        with self.Session() as session:
            rr = hybrid_retrieve(session, g.retrieval_question, None, self.s, query_vec=qvec)
            trace.timings_ms.update({k: round(v, 1) for k, v in rr.timings_ms.items()})
            trace.retrieved = [
                {"chunk_id": c.chunk_id, "doc_id": c.doc_id, "similarity": round(c.similarity, 4),
                 "vector_rank": c.vector_rank, "keyword_rank": c.keyword_rank,
                 "score": round(c.final_score, 5), "identifier_hits": c.identifier_hits}
                for c in rr.candidates
            ]
            decision = validate_evidence(session, rr.candidates, rr.query_vec, self.s)
        trace.top_similarity = round(decision.top_similarity, 4) if decision.top_similarity is not None else None
        trace.dropped = decision.dropped
        if not decision.sufficient:
            return self._abstain(trace, decision.reason or "insufficient_evidence")
        trace.evidence = [
            {"chunk_id": c.chunk_id, "doc_id": c.doc_id, "heading": c.heading, "via_expansion": c.via_expansion}
            for c in decision.evidence
        ]

        feedback = None
        t_gen = time.perf_counter()
        try:
            for attempt in (1, 2):
                trace.attempts = attempt
                llm = self._openai_call(
                    lambda **kw: self.generator.generate(g.retrieval_question, decision.evidence, feedback, **kw),
                    deadline, "generation",
                )
                check = check_output(llm, decision.evidence, g.retrieval_question, self.s.sentence_min_support)
                if check.ok:
                    return AnswerResponse(answer=check.answer, citations=check.citations, abstained=False)
                trace.validation_problems.extend(check.problems)
                if check.hard_fail or check.reason == "llm_abstained":
                    return self._abstain(trace, check.reason or "output_rejected")
                feedback = "; ".join(check.problems)
            return self._abstain(trace, "citation_validation_failed")
        finally:
            trace.timings_ms["generation"] = round((time.perf_counter() - t_gen) * 1000, 1)


_default: RAGPipeline | None = None


def get_pipeline() -> RAGPipeline:
    global _default
    if _default is None:
        _default = RAGPipeline()
    return _default


def answer(question: str) -> dict:
    """Public entry point required by the assessment."""
    resp, _ = get_pipeline().answer_with_trace(question)
    return resp.model_dump()
