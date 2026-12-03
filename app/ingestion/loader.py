"""Ingestion pipeline: discover -> parse -> metadata -> governance -> chunk -> embed -> store.

Idempotency and lifecycle
- A document is identified by doc_id; its version by the sha256 of the file.
- Unchanged hash + unchanged governance outcome  -> no-op (no re-embedding, no duplicates).
- Changed hash or status -> new version row, old chunks deactivated (kept for history),
  new chunks inserted if the document is still approved.
- A document that was indexed but is now excluded (e.g. status changed to deprecated)
  or whose file disappeared has all its chunks deactivated immediately.
- Each document is committed in its own transaction, so a failure (e.g. embedding API
  error) leaves the previous good version serving and is recorded in the manifest.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path

from sqlalchemy import Engine, select, update
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.database.connection import get_session_factory
from app.database.models import Document, DocumentChunk, DocumentVersion, IngestionRun
from app.ingestion.chunker import chunk_document
from app.ingestion.governance import GovernanceDecision, apply_governance
from app.ingestion.metadata import MetadataError, extract_metadata
from app.ingestion.parser import ParseError, parse_file
from app.retrieval.embeddings import Embedder

log = logging.getLogger(__name__)


@dataclass
class IngestionManifest:
    run_id: int | None = None
    discovered: list[str] = field(default_factory=list)
    accepted: list[str] = field(default_factory=list)
    excluded: dict[str, str] = field(default_factory=dict)
    unchanged: list[str] = field(default_factory=list)
    reindexed: list[str] = field(default_factory=list)
    retired: dict[str, str] = field(default_factory=dict)
    parse_failures: dict[str, str] = field(default_factory=dict)
    embedding_failures: dict[str, str] = field(default_factory=dict)
    warnings: dict[str, list[str]] = field(default_factory=dict)
    chunk_counts: dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return self.__dict__.copy()


def _deactivate_chunks(session: Session, document_id: int) -> int:
    res = session.execute(
        update(DocumentChunk)
        .where(DocumentChunk.document_id == document_id, DocumentChunk.is_active.is_(True))
        .values(is_active=False, deactivated_at=datetime.now(timezone.utc))
    )
    return res.rowcount or 0


def _upsert_document(session: Session, d: GovernanceDecision, run_id: int) -> tuple[Document, bool]:
    """Returns (row, changed). `changed` = content or governance outcome differs."""
    m = d.meta
    row = session.scalar(select(Document).where(Document.doc_id == m.doc_id))
    fields = dict(
        title=m.title,
        status=m.status,
        effective_date=m.effective_date,
        owner=m.owner,
        superseded_by=m.superseded_by,
        supersedes=m.supersedes,
        content_hash=d.doc.content_hash,
        source_filename=d.doc.source_filename,
        is_indexed=d.accepted,
        exclusion_reason=d.reason,
    )
    if row is None:
        row = Document(doc_id=m.doc_id, version=m.version or 1, **fields)
        session.add(row)
        session.flush()
        changed = True
    else:
        changed = (
            row.content_hash != d.doc.content_hash
            or row.status != m.status
            or row.is_indexed != d.accepted
            or row.exclusion_reason != d.reason
        )
        if changed:
            fields["version"] = m.version or (row.version + 1)
            for k, v in fields.items():
                setattr(row, k, v)
    if changed:
        session.add(
            DocumentVersion(
                document_id=row.id,
                version=row.version,
                content_hash=row.content_hash,
                status=row.status,
                is_indexed=row.is_indexed,
                exclusion_reason=row.exclusion_reason,
                ingestion_run_id=run_id,
            )
        )
    return row, changed


def run_ingestion(
    embedder: Embedder,
    engine: Engine | None = None,
    kb_dir: Path | None = None,
    settings: Settings | None = None,
    today: date | None = None,
) -> IngestionManifest:
    s = settings or get_settings()
    kb_dir = Path(kb_dir or s.kb_dir)
    Session_ = get_session_factory(engine)
    manifest = IngestionManifest()

    with Session_() as session:
        run = IngestionRun(status="running")
        session.add(run)
        session.commit()
        manifest.run_id = run.id

    # 1. discover + parse + metadata
    parsed = []
    for path in sorted(kb_dir.glob("*.md")):
        manifest.discovered.append(path.name)
        try:
            doc = parse_file(path)
            parsed.append((doc, extract_metadata(doc)))
        except (ParseError, MetadataError, UnicodeDecodeError) as exc:
            manifest.parse_failures[path.name] = str(exc)
            log.warning("parse_failure", extra={"file": path.name, "error": str(exc)})

    # 2. governance
    decisions = apply_governance(parsed, s.approved_statuses, today=today)
    seen_doc_ids = set()
    total_chunks = 0

    # 3. per-document transaction
    for d in decisions:
        doc_id = d.meta.doc_id
        seen_doc_ids.add(doc_id)
        if d.warnings:
            manifest.warnings[doc_id] = list(d.warnings)
        try:
            with Session_.begin() as session:
                row, changed = _upsert_document(session, d, manifest.run_id)
                if not d.accepted:
                    manifest.excluded[doc_id] = d.reason or "excluded"
                    n = _deactivate_chunks(session, row.id)
                    if n:
                        manifest.retired[doc_id] = f"{n} chunk(s) deactivated: {d.reason}"
                    continue
                active = session.scalars(
                    select(DocumentChunk).where(
                        DocumentChunk.document_id == row.id, DocumentChunk.is_active.is_(True)
                    )
                ).all()
                if not changed and active:
                    manifest.unchanged.append(doc_id)
                    manifest.accepted.append(doc_id)
                    manifest.chunk_counts[doc_id] = len(active)
                    total_chunks += len(active)
                    continue

                chunks = chunk_document(
                    d.meta, d.doc.body, d.doc.content_hash, s.chunk_max_chars, s.chunk_overlap_chars
                )
                # Reuse embeddings of identical chunk ids (same article version) if present.
                existing = {
                    c.chunk_id: c
                    for c in session.scalars(
                        select(DocumentChunk).where(DocumentChunk.chunk_id.in_([c.chunk_id for c in chunks]))
                    )
                }
                to_embed = [c for c in chunks if c.chunk_id not in existing]
                vectors = embedder.embed_documents([c.content for c in to_embed]) if to_embed else []

                _deactivate_chunks(session, row.id)
                for c in chunks:
                    if c.chunk_id in existing:
                        existing[c.chunk_id].is_active = True
                        existing[c.chunk_id].deactivated_at = None
                for c, vec in zip(to_embed, vectors):
                    session.add(
                        DocumentChunk(
                            chunk_id=c.chunk_id,
                            document_id=row.id,
                            content_hash=d.doc.content_hash,
                            chunk_index=c.chunk_index,
                            heading=c.heading,
                            content=c.content,
                            embedding=vec,
                            is_active=True,
                            metadata_=c.metadata,
                        )
                    )
                manifest.accepted.append(doc_id)
                manifest.reindexed.append(doc_id)
                manifest.chunk_counts[doc_id] = len(chunks)
                total_chunks += len(chunks)
        except Exception as exc:  # recorded, never silently ignored
            manifest.embedding_failures[doc_id] = f"{type(exc).__name__}: {exc}"
            log.error("document_ingestion_failed", extra={"doc_id": doc_id, "error": str(exc)})

    # 4. documents whose source file disappeared -> retire
    with Session_.begin() as session:
        for row in session.scalars(select(Document).where(Document.is_indexed.is_(True))):
            if row.doc_id not in seen_doc_ids:
                row.is_indexed = False
                row.exclusion_reason = "source file removed from knowledge base"
                n = _deactivate_chunks(session, row.id)
                manifest.retired[row.doc_id] = f"{n} chunk(s) deactivated: source removed"

    with Session_.begin() as session:
        run = session.get(IngestionRun, manifest.run_id)
        run.completed_at = datetime.now(timezone.utc)
        failed = bool(manifest.parse_failures or manifest.embedding_failures)
        run.status = "completed_with_errors" if failed else "completed"
        run.total_documents = len(manifest.discovered)
        run.accepted_documents = len(manifest.accepted)
        run.excluded_documents = len(manifest.excluded)
        run.total_chunks = total_chunks
        run.manifest = manifest.as_dict()
        run.errors = [
            *(f"parse {k}: {v}" for k, v in manifest.parse_failures.items()),
            *(f"embed {k}: {v}" for k, v in manifest.embedding_failures.items()),
        ]
    return manifest
