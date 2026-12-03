"""Deterministic evidence checks that run *before* the LLM.

The LLM is never asked to answer when these checks fail, so it cannot override an
abstention. Checks:
1. Retrieval guardrail: drop non-approved / injection-flagged chunks.
2. Relevance: best cosine similarity >= MIN_SIMILARITY, unless the chunk contains an
   exact identifier from the question (e.g. "ZT-401").
3. Focus: keep chunks within RELATIVE_SIMILARITY_MARGIN of the best one (or with an
   identifier hit), capped at FINAL_TOP_K.
4. Conflicts: if one kept article supersedes another, drop the superseded one.
5. Definition expansion: if kept evidence uses a term (P1, ZT-503) that another approved
   chunk defines in a table, add that defining chunk (KB-005 "raise as P1" -> KB-003).
6. Sufficiency: at least one chunk must survive.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from app.config import Settings
from app.guardrails.retrieval_guardrail import filter_candidates
from app.retrieval.vector_store import Candidate, chunks_defining_terms


@dataclass
class EvidenceDecision:
    sufficient: bool
    reason: str | None
    evidence: list[Candidate] = field(default_factory=list)
    top_similarity: float | None = None
    dropped: list[str] = field(default_factory=list)


def validate_evidence(
    session: Session | None, candidates: list[Candidate], query_vec: list[float], s: Settings
) -> EvidenceDecision:
    kept, dropped = filter_candidates(candidates, s.approved_statuses)
    if not kept:
        return EvidenceDecision(False, "no_approved_evidence", dropped=dropped)

    top_sim = max(c.similarity for c in kept)
    if top_sim < s.min_similarity and not any(c.identifier_hits for c in kept):
        return EvidenceDecision(False, "low_relevance", top_similarity=top_sim, dropped=dropped)

    floor = max(s.min_similarity, top_sim - s.relative_similarity_margin)
    focused = [c for c in kept if c.similarity >= floor or c.identifier_hits][: s.final_top_k]

    # Conflict: superseded articles never sit next to their replacement.
    superseded = {c.metadata.get("supersedes") for c in focused if c.metadata.get("supersedes")}
    focused = [c for c in focused if c.doc_id not in superseded]
    if not focused:
        return EvidenceDecision(False, "insufficient_evidence", top_similarity=top_sim, dropped=dropped)

    if s.definition_expansion and session is not None:
        have = {c.chunk_id for c in focused}
        defined_here = {t for c in focused for t in c.metadata.get("defined_terms", [])}
        needed = sorted({t for c in focused for t in c.metadata.get("terms_used", [])} - defined_here)
        if needed:
            for term, extra in chunks_defining_terms(session, needed, query_vec, s.approved_statuses):
                if extra.chunk_id not in have:
                    extra_kept, _ = filter_candidates([extra], s.approved_statuses)
                    if extra_kept:
                        extra.via_expansion = term
                        focused.append(extra)
                        have.add(extra.chunk_id)

    return EvidenceDecision(True, None, focused, top_sim, dropped)
