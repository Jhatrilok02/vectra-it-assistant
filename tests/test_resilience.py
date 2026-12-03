"""Deadline, circuit breaker and dependency-failure behaviour (no network)."""
import httpx
import openai
import pytest

from app.generation.answer_generator import LLMAnswer
from app.pipeline import TIMEOUT_MESSAGE, UNAVAILABLE_MESSAGE, RAGPipeline
from app.resilience import CircuitBreaker, CircuitOpen, Deadline, DeadlineExceeded
from tests.conftest import ScriptedGenerator


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def _api_down():
    return openai.APIConnectionError(request=httpx.Request("POST", "https://api.openai.com/v1/embeddings"))


class FailingEmbedder:
    def __init__(self, dim):
        self.dim, self.calls = dim, 0

    def embed_query(self, text, timeout=None, max_retries=None):
        self.calls += 1
        raise _api_down()


def test_deadline():
    clock = FakeClock()
    d = Deadline(10, clock)
    assert d.require(1, "x") == 10
    clock.t += 9.5
    with pytest.raises(DeadlineExceeded):
        d.require(1, "generation")


def test_circuit_breaker_lifecycle():
    clock = FakeClock()
    cb = CircuitBreaker(failure_threshold=3, reset_after_s=30, clock=clock)
    for _ in range(2):
        cb.before_call(); cb.record_failure()
    assert cb.state == "closed"
    cb.before_call(); cb.record_failure()
    assert cb.state == "open"
    with pytest.raises(CircuitOpen):
        cb.before_call()
    clock.t += 30
    assert cb.state == "half_open"
    cb.before_call()                      # the single trial call
    with pytest.raises(CircuitOpen):
        cb.before_call()                  # no second call while the trial is in flight
    cb.record_failure()                   # trial failed -> open again
    assert cb.state == "open"
    clock.t += 30
    cb.before_call(); cb.record_success()
    assert cb.state == "closed"


def test_openai_outage_returns_ticket_fallback_not_500_and_opens_circuit(ingested, engine, settings):
    emb = FailingEmbedder(settings.embedding_dim)
    gen = ScriptedGenerator([LLMAnswer(abstained=True, answer="", citations=[])])
    s = settings.model_copy(update={"circuit_failure_threshold": 2})
    p = RAGPipeline(embedder=emb, generator=gen, engine=engine, settings=s, audit=False)
    for _ in range(2):
        resp, trace = p.answer_with_trace("How do I reset my password?")
        assert resp.abstained and resp.answer == UNAVAILABLE_MESSAGE and trace.abstain_reason == "llm_unavailable"
    assert p.breaker.state == "open" and emb.calls == 2
    resp, trace = p.answer_with_trace("How do I reset my password?")
    assert resp.answer == UNAVAILABLE_MESSAGE and emb.calls == 2  # fast-fail: OpenAI not called again
    assert not gen.calls


def test_calls_get_bounded_timeouts_and_no_retries_when_budget_is_short(ingested, engine, embedder, settings):
    gen = ScriptedGenerator([LLMAnswer(abstained=True, answer="", citations=[])])
    s = settings.model_copy(update={"request_timeout_s": 8.0, "openai_timeout_s": 20.0, "openai_max_retries": 2,
                                    "min_similarity": 0.0})
    p = RAGPipeline(embedder=embedder, generator=gen, engine=engine, settings=s, audit=False)
    p.answer_with_trace("ZenTunnel VPN gateway address")
    assert embedder.calls[-1]["timeout"] <= 8.0 and embedder.calls[-1]["max_retries"] == 0
    assert gen.calls[-1]["timeout"] <= 8.0 and gen.calls[-1]["max_retries"] == 0


def test_exhausted_budget_stops_before_calling_the_llm(ingested, engine, embedder, settings):
    gen = ScriptedGenerator([LLMAnswer(abstained=True, answer="", citations=[])])
    s = settings.model_copy(update={"request_timeout_s": 0.5, "min_stage_budget_s": 1.0})
    p = RAGPipeline(embedder=embedder, generator=gen, engine=engine, settings=s, audit=False)
    resp, trace = p.answer_with_trace("ZenTunnel VPN gateway address")
    assert resp.abstained and resp.answer == TIMEOUT_MESSAGE and trace.abstain_reason == "timeout"
    assert not gen.calls


def test_database_outage_returns_ticket_fallback(embedder, settings):
    from sqlalchemy import create_engine

    dead = create_engine("postgresql+psycopg://x:y@127.0.0.1:1/none", connect_args={"connect_timeout": 1})
    gen = ScriptedGenerator([LLMAnswer(abstained=True, answer="", citations=[])])
    p = RAGPipeline(embedder=embedder, generator=gen, engine=dead, settings=settings, audit=False)
    resp, trace = p.answer_with_trace("How do I reset my password?")
    assert resp.abstained and resp.answer == UNAVAILABLE_MESSAGE and trace.abstain_reason == "db_unavailable"


def test_audit_write_is_off_the_request_path_and_never_raises(engine, settings):
    import time as t

    from sqlalchemy import create_engine, func, select
    from sqlalchemy.orm import Session

    from app.database.models import QueryAudit
    from app.database.repositories import AuditWriter

    w = AuditWriter(maxsize=10)
    row = dict(request_id="audit-async-1", sanitized_question="q", abstained=True, latency_ms=1)
    start = t.perf_counter()
    w.submit(engine, row)
    assert t.perf_counter() - start < 0.05          # returns immediately
    assert w.flush(10)
    with Session(engine) as s:
        assert s.scalar(select(func.count()).select_from(QueryAudit).where(QueryAudit.request_id == "audit-async-1")) == 1
    dead = create_engine("postgresql+psycopg://x:y@127.0.0.1:1/none", connect_args={"connect_timeout": 1})
    w.submit(dead, dict(row, request_id="audit-async-2"))   # DB down: logged, never raised
    assert w.flush(10)


def test_audit_queue_overflow_drops_instead_of_blocking():
    from app.database.repositories import AuditWriter

    w = AuditWriter(maxsize=1)
    w._ensure_thread = lambda: None  # no consumer: the queue fills up
    w.submit(None, {"request_id": "a"})
    w.submit(None, {"request_id": "b"})
    assert w.dropped == 1
