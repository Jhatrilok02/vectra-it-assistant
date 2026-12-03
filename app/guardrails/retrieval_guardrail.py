"""Query-time re-check of retrieved chunks (defence in depth behind the SQL filter).

Even though SQL already filters on governance, each candidate is re-checked here:
- its status must be approved and it must not be superseded,
- its text is scanned for instructions aimed at AI systems; flagged chunks are
  dropped (and logged) instead of being shown to the model.
"""
from __future__ import annotations

import logging

from app.guardrails.injection_detector import DOCUMENT_QUARANTINE_CATEGORIES, detect
from app.retrieval.vector_store import Candidate

log = logging.getLogger(__name__)


def filter_candidates(candidates: list[Candidate], approved_statuses: list[str]) -> tuple[list[Candidate], list[str]]:
    kept, dropped = [], []
    for c in candidates:
        if c.status not in approved_statuses:
            dropped.append(f"{c.chunk_id}: status {c.status}")
            continue
        flags = [f for f in detect(c.content).categories if f in DOCUMENT_QUARANTINE_CATEGORIES]
        if flags:
            dropped.append(f"{c.chunk_id}: injection {flags}")
            log.warning("retrieved_chunk_quarantined", extra={"chunk_id": c.chunk_id, "flags": flags})
            continue
        kept.append(c)
    return kept, dropped
