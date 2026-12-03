"""Reranking.

No cross-encoder is available in this environment, so the default is a transparent
baseline: RRF score plus an "exact identifier" boost. Each technical identifier from the
question (ZT-401, P2, 0x80070005, a URL/domain, an extension) that appears verbatim in a
chunk counts as one extra first-place vote (1 / (k + 1)). This fixes the main weakness
of embeddings (exact codes) without a model call.

`Reranker` is a protocol so a cross-encoder or LLM reranker can replace it later.
"""
from __future__ import annotations

import re
from typing import Protocol

from app.retrieval.vector_store import Candidate

_IDENTIFIERS = [
    re.compile(r"\b[A-Z]{1,4}-\d{2,5}\b"),                      # ZT-401
    re.compile(r"\b0x[0-9A-Fa-f]{4,}\b"),                        # 0x80070005
    re.compile(r"\bP[1-4]\b"),                                   # P2
    re.compile(r"\b(?:[a-z0-9-]+\.)+example\b|\bhttps?://\S+"),  # domains/URLs
    re.compile(r"\bext\.?\s*\d{3,5}\b", re.IGNORECASE),          # ext. 4357
]


def extract_identifiers(text: str) -> list[str]:
    found: list[str] = []
    for pat in _IDENTIFIERS:
        for m in pat.findall(text):
            if m not in found:
                found.append(m)
    return found


class Reranker(Protocol):
    def rerank(self, question: str, candidates: list[Candidate]) -> list[Candidate]: ...


class IdentifierBoostReranker:
    def __init__(self, rrf_k: int):
        self.boost = 1.0 / (rrf_k + 1)

    def rerank(self, question: str, candidates: list[Candidate]) -> list[Candidate]:
        idents = extract_identifiers(question)
        for c in candidates:
            lower = c.content.lower()
            c.identifier_hits = [i for i in idents if i.lower() in lower]
            c.final_score = c.rrf_score + self.boost * len(c.identifier_hits)
        return sorted(candidates, key=lambda c: c.final_score, reverse=True)


class NoopReranker:
    def rerank(self, question: str, candidates: list[Candidate]) -> list[Candidate]:
        for c in candidates:
            c.final_score = c.rrf_score
        return sorted(candidates, key=lambda c: c.final_score, reverse=True)
