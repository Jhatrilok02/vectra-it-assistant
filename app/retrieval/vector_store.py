"""pgvector similarity search plus the shared "servable chunk" filter.

`servable_filter()` is used by *every* retrieval path (vector, keyword, definition
expansion) so the governance rules cannot drift between them:
  chunk active  AND document indexed  AND status approved  AND not superseded
  AND effective_date <= today  AND chunk belongs to the document's current version
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from app.config import local_today
from app.database.models import Document, DocumentChunk


@dataclass
class Candidate:
    chunk_id: str
    doc_id: str
    title: str
    status: str
    heading: str | None
    content: str
    metadata: dict
    similarity: float  # cosine similarity to the query (always computed)
    vector_rank: int | None = None
    keyword_rank: int | None = None
    keyword_score: float | None = None
    rrf_score: float = 0.0
    final_score: float = 0.0
    identifier_hits: list[str] = field(default_factory=list)
    via_expansion: str | None = None  # term that pulled this chunk in


def servable_filter(approved_statuses: list[str], today: date | None = None):
    """`today` is the business-timezone date (IST), so an article effective "today" is
    visible from local midnight rather than from 05:30 IST when the UTC date changes."""
    today = today or local_today()
    return and_(
        DocumentChunk.is_active.is_(True),
        Document.is_indexed.is_(True),
        Document.status.in_(approved_statuses),
        Document.superseded_by.is_(None),
        or_(Document.effective_date.is_(None), Document.effective_date <= today),
        DocumentChunk.content_hash == Document.content_hash,
    )


def candidate_columns(query_vec: list[float]):
    sim = (1 - DocumentChunk.embedding.cosine_distance(query_vec)).label("similarity")
    return (
        DocumentChunk.chunk_id,
        Document.doc_id,
        Document.title,
        Document.status,
        DocumentChunk.heading,
        DocumentChunk.content,
        DocumentChunk.metadata_,
        sim,
    )


def row_to_candidate(r) -> Candidate:
    return Candidate(
        chunk_id=r.chunk_id,
        doc_id=r.doc_id,
        title=r.title,
        status=r.status,
        heading=r.heading,
        content=r.content,
        metadata=r.metadata_ or {},
        similarity=float(r.similarity),
    )


def vector_search(session: Session, query_vec: list[float], limit: int, approved: list[str]) -> list[Candidate]:
    stmt = (
        select(*candidate_columns(query_vec))
        .join(Document, Document.id == DocumentChunk.document_id)
        .where(servable_filter(approved))
        .order_by(DocumentChunk.embedding.cosine_distance(query_vec))
        .limit(limit)
    )
    out = []
    for rank, r in enumerate(session.execute(stmt), start=1):
        c = row_to_candidate(r)
        c.vector_rank = rank
        out.append(c)
    return out


def chunks_defining_terms(
    session: Session, terms: list[str], query_vec: list[float], approved: list[str]
) -> list[tuple[str, Candidate]]:
    """Servable chunks whose tables define any of `terms` (metadata.defined_terms)."""
    out = []
    for term in terms:
        stmt = (
            select(*candidate_columns(query_vec))
            .join(Document, Document.id == DocumentChunk.document_id)
            .where(servable_filter(approved), DocumentChunk.metadata_["defined_terms"].contains([term]))
            .limit(1)
        )
        for r in session.execute(stmt):
            out.append((term, row_to_candidate(r)))
    return out
