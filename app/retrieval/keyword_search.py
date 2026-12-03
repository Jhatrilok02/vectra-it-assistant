"""PostgreSQL full-text search over the generated `tsv` column.

Why: embeddings are weak at exact identifiers (ZT-401, 0x80070005, P2, URLs). Terms are
OR-ed so one exact identifier match is enough to surface a chunk; ts_rank_cd orders them.
`websearch_to_tsquery` never raises on user input, and tokens are reduced to
[a-z0-9.-] before being joined, so the query string cannot inject tsquery syntax.
"""
from __future__ import annotations

import re

from sqlalchemy import func, literal_column, select
from sqlalchemy.orm import Session

from app.database.models import Document, DocumentChunk
from app.retrieval.vector_store import Candidate, candidate_columns, row_to_candidate, servable_filter

_TOKEN = re.compile(r"[a-z0-9]+(?:[-.][a-z0-9]+)*")


def build_query_text(question: str) -> str:
    tokens = [t for t in dict.fromkeys(_TOKEN.findall(question.lower())) if t not in {"or", "and"}]
    return " or ".join(tokens[:40])


def keyword_search(
    session: Session, question: str, query_vec: list[float], limit: int, approved: list[str]
) -> list[Candidate]:
    qtext = build_query_text(question)
    if not qtext:
        return []
    tsq = func.websearch_to_tsquery(literal_column("'english'::regconfig"), qtext)
    rank = func.ts_rank_cd(DocumentChunk.tsv, tsq).label("kw_score")
    stmt = (
        select(*candidate_columns(query_vec), rank)
        .join(Document, Document.id == DocumentChunk.document_id)
        .where(servable_filter(approved), DocumentChunk.tsv.op("@@")(tsq))
        .order_by(rank.desc())
        .limit(limit)
    )
    out = []
    for i, r in enumerate(session.execute(stmt), start=1):
        c = row_to_candidate(r)
        c.keyword_rank = i
        c.keyword_score = float(r.kw_score)
        out.append(c)
    return out
