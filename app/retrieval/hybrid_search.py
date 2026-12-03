"""Retrieval orchestrator: vector + keyword -> RRF -> rerank.

Reciprocal Rank Fusion: score(chunk) = sum over lists of 1 / (k + rank). It needs no
score normalisation between cosine similarity and ts_rank (which are not comparable),
and k=60 is the standard value from Cormack et al. (2009); it is configurable.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from app.config import Settings
from app.retrieval.embeddings import Embedder
from app.retrieval.keyword_search import keyword_search
from app.retrieval.reranker import IdentifierBoostReranker, NoopReranker
from app.retrieval.vector_store import Candidate, vector_search


@dataclass
class RetrievalResult:
    candidates: list[Candidate]
    query_vec: list[float]
    timings_ms: dict[str, float] = field(default_factory=dict)


def reciprocal_rank_fusion(lists: list[list[Candidate]], k: int) -> list[Candidate]:
    fused: dict[str, Candidate] = {}
    for lst in lists:
        for rank, c in enumerate(lst, start=1):
            if c.chunk_id not in fused:
                fused[c.chunk_id] = c
            else:  # dedupe: merge rank info from the other list
                f = fused[c.chunk_id]
                f.vector_rank = f.vector_rank or c.vector_rank
                f.keyword_rank = f.keyword_rank or c.keyword_rank
                f.keyword_score = f.keyword_score if f.keyword_score is not None else c.keyword_score
            fused[c.chunk_id].rrf_score += 1.0 / (k + rank)
    return sorted(fused.values(), key=lambda c: c.rrf_score, reverse=True)


def hybrid_retrieve(
    session: Session, question: str, embedder: Embedder | None, s: Settings, query_vec: list[float] | None = None
) -> RetrievalResult:
    """Pass `query_vec` when the caller already embedded the question (under its own deadline)."""
    t0 = time.perf_counter()
    qvec = query_vec if query_vec is not None else embedder.embed_query(question)
    t1 = time.perf_counter()
    vec = vector_search(session, qvec, s.vector_top_k, s.approved_statuses)
    kw = keyword_search(session, question, qvec, s.keyword_top_k, s.approved_statuses)
    fused = reciprocal_rank_fusion([vec, kw], s.rrf_k)
    reranker = IdentifierBoostReranker(s.rrf_k) if s.rerank_enabled else NoopReranker()
    ranked = reranker.rerank(question, fused)
    t2 = time.perf_counter()
    return RetrievalResult(
        candidates=ranked,
        query_vec=qvec,
        timings_ms={"retrieval": (t2 - t1) * 1000, **({} if query_vec is not None else {"embedding": (t1 - t0) * 1000})},
    )
