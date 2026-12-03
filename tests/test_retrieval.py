"""Retrieval + lifecycle tests against a real Postgres/pgvector (vectra_test database).

Uses the HashEmbedder test double, so vector similarity here is lexical. The point is to
verify SQL filtering, keyword search, fusion and the document lifecycle, not embedding quality.
"""
from sqlalchemy import func, select

from app.database.models import Document, DocumentChunk, DocumentVersion
from app.ingestion.loader import run_ingestion
from app.retrieval.evidence_validator import validate_evidence
from app.retrieval.hybrid_search import hybrid_retrieve, reciprocal_rank_fusion
from app.retrieval.keyword_search import build_query_text, keyword_search
from app.retrieval.reranker import IdentifierBoostReranker, extract_identifiers
from app.retrieval.vector_store import Candidate, vector_search


def _active_chunks(session, doc_id):
    return session.scalar(
        select(func.count()).select_from(DocumentChunk).join(Document)
        .where(Document.doc_id == doc_id, DocumentChunk.is_active.is_(True))
    )


def test_ingestion_manifest(ingested):
    m = ingested
    assert len(m.discovered) == 9
    assert sorted(m.accepted) == ["KB-001", "KB-003", "KB-004", "KB-005", "KB-006", "KB-007", "KB-008"]
    assert set(m.excluded) == {"KB-002", "KB-099"}
    assert not m.parse_failures and not m.embedding_failures
    assert m.chunk_counts["KB-007"] == 3 and m.chunk_counts["KB-003"] == 1


def test_excluded_documents_are_recorded_but_have_no_chunks(ingested, engine):
    from sqlalchemy.orm import Session

    with Session(engine) as s:
        kb2 = s.scalar(select(Document).where(Document.doc_id == "KB-002"))
        assert kb2 is not None and kb2.is_indexed is False and "deprecated" in kb2.exclusion_reason
        assert _active_chunks(s, "KB-002") == 0 and _active_chunks(s, "KB-099") == 0


def test_ingestion_is_idempotent(ingested, engine, embedder, kb_copy, settings):
    from sqlalchemy.orm import Session

    with Session(engine) as s:
        before = s.scalar(select(func.count()).select_from(DocumentChunk))
    m2 = run_ingestion(embedder, engine, kb_dir=kb_copy, settings=settings)
    with Session(engine) as s:
        after = s.scalar(select(func.count()).select_from(DocumentChunk))
    assert before == after
    assert sorted(m2.unchanged) == sorted(m2.accepted) and not m2.reindexed


def test_vector_and_keyword_search_never_return_excluded_docs(ingested, engine, embedder, settings):
    from sqlalchemy.orm import Session

    q = "SecureLink VPN server address vpn.vectralogistics.example port 10443 Linux antivirus Defender community tips"
    with Session(engine) as s:
        v = vector_search(s, embedder.embed_query(q), 50, settings.approved_statuses)
        k = keyword_search(s, q, embedder.embed_query(q), 50, settings.approved_statuses)
    docs = {c.doc_id for c in v + k}
    assert docs and not docs & {"KB-002", "KB-099"}
    assert all("vpn.vectralogistics.example" not in c.content for c in v + k)


def test_keyword_search_finds_exact_error_codes(ingested, engine, embedder, settings):
    from sqlalchemy.orm import Session

    with Session(engine) as s:
        hits = keyword_search(s, "ZenTunnel shows ZT-401", embedder.embed_query("x"), 5, settings.approved_statuses)
        assert hits[0].doc_id == "KB-007" and "ZT-401" in hits[0].content
        hits = keyword_search(s, "error 0x80070005", embedder.embed_query("x"), 5, settings.approved_statuses)
        # ts_rank alone favours KB-007's repeated "errors"; the exact code must still be found...
        assert "KB-008" in [h.doc_id for h in hits]
        # ...and the identifier-boost reranker must put it first after fusion.
        ranked = hybrid_retrieve(s, "error 0x80070005", embedder, settings).candidates
        assert ranked[0].doc_id == "KB-008" and ranked[0].identifier_hits == ["0x80070005"]


def test_keyword_query_is_sanitised():
    assert build_query_text("'; DROP TABLE documents; -- !:* & |") == "drop or table or documents"
    assert build_query_text("!!!") == ""


def test_rrf_merges_and_dedupes():
    def c(cid, **kw):
        return Candidate(cid, "KB-001", "t", "current", None, "x", {}, 0.5, **kw)

    fused = reciprocal_rank_fusion([[c("a", vector_rank=1), c("b", vector_rank=2)], [c("b", keyword_rank=1)]], k=60)
    assert [x.chunk_id for x in fused] == ["b", "a"]
    assert fused[0].vector_rank == 2 and fused[0].keyword_rank == 1
    assert abs(fused[0].rrf_score - (1 / 62 + 1 / 61)) < 1e-9


def test_identifier_reranker_boosts_exact_match():
    assert extract_identifiers("ZenTunnel shows ZT-401 on P2 ext. 4357") == ["ZT-401", "P2", "ext. 4357"]
    a = Candidate("a", "KB-007", "t", "current", None, "ZT-401 token expired", {}, 0.3, rrf_score=0.01)
    b = Candidate("b", "KB-001", "t", "current", None, "unrelated", {}, 0.5, rrf_score=0.02)
    ranked = IdentifierBoostReranker(60).rerank("ZT-401 error", [b, a])
    assert ranked[0].chunk_id == "a" and ranked[0].identifier_hits == ["ZT-401"]


def test_definition_expansion_adds_priority_table(ingested, engine, embedder, settings):
    from sqlalchemy.orm import Session

    q = "All label printers at the dock stopped at once, dispatch blocked"
    with Session(engine) as s:
        rr = hybrid_retrieve(s, q, embedder, settings)
        decision = validate_evidence(s, rr.candidates, rr.query_vec, settings.model_copy(update={"min_similarity": 0.0}))
    docs = [c.doc_id for c in decision.evidence]
    assert "KB-005" in docs and "KB-003" in docs
    assert any(c.via_expansion == "P1" for c in decision.evidence)


def test_evidence_gate_abstains_on_low_relevance(ingested, engine, embedder, settings):
    from sqlalchemy.orm import Session

    with Session(engine) as s:
        rr = hybrid_retrieve(s, "cafeteria lunch menu", embedder, settings)
        d = validate_evidence(s, rr.candidates, rr.query_vec, settings.model_copy(update={"min_similarity": 0.5}))
    assert not d.sufficient and d.reason in {"low_relevance", "no_approved_evidence"}


def test_lifecycle_content_change_reindexes_and_retires_old_chunks(ingested, engine, embedder, kb_copy, settings):
    from sqlalchemy.orm import Session

    p = kb_copy / "KB-007_vpn_zentunnel.md"
    p.write_text(p.read_text(encoding="utf-8").replace("ZenTunnel Agent 3.x", "ZenTunnel Agent 4.x"), encoding="utf-8")
    m = run_ingestion(embedder, engine, kb_dir=kb_copy, settings=settings)
    assert m.reindexed == ["KB-007"]
    with Session(engine) as s:
        doc = s.scalar(select(Document).where(Document.doc_id == "KB-007"))
        assert doc.version == 2
        assert s.scalar(select(func.count()).select_from(DocumentVersion).where(DocumentVersion.document_id == doc.id)) == 2
        assert _active_chunks(s, "KB-007") == 3
        inactive = s.scalar(select(func.count()).select_from(DocumentChunk)
                            .where(DocumentChunk.document_id == doc.id, DocumentChunk.is_active.is_(False)))
        assert inactive >= 1
        hits = vector_search(s, embedder.embed_query("ZenTunnel Agent install"), 20, settings.approved_statuses)
        install = [c for c in hits if c.doc_id == "KB-007" and c.heading == "Install"]
        assert len(install) == 1 and "4.x" in install[0].content


def test_lifecycle_status_change_to_deprecated_stops_serving(ingested, engine, embedder, kb_copy, settings):
    from sqlalchemy.orm import Session

    p = kb_copy / "KB-004_email_mobile.md"
    p.write_text(p.read_text(encoding="utf-8").replace("status: current", "status: deprecated"), encoding="utf-8")
    m = run_ingestion(embedder, engine, kb_dir=kb_copy, settings=settings)
    assert "KB-004" in m.excluded and "KB-004" in m.retired
    with Session(engine) as s:
        assert _active_chunks(s, "KB-004") == 0
        hits = vector_search(s, embedder.embed_query("Outlook mobile Intune mailbox quota"), 50, settings.approved_statuses)
        assert "KB-004" not in {c.doc_id for c in hits}


def test_lifecycle_removed_file_is_retired(ingested, engine, embedder, kb_copy, settings):
    from sqlalchemy.orm import Session

    (kb_copy / "KB-008_software_requests.md").unlink()
    m = run_ingestion(embedder, engine, kb_dir=kb_copy, settings=settings)
    assert "KB-008" in m.retired
    with Session(engine) as s:
        assert _active_chunks(s, "KB-008") == 0


def test_stale_chunk_of_old_version_is_never_served(ingested, engine, embedder, settings):
    """Even if a chunk row is wrongly left active, the content_hash join hides it."""
    from sqlalchemy import update
    from sqlalchemy.orm import Session

    with Session(engine) as s:
        s.execute(update(Document).where(Document.doc_id == "KB-001").values(content_hash="0" * 64))
        s.commit()
        hits = vector_search(s, embedder.embed_query("account locked password reset"), 50, settings.approved_statuses)
        assert "KB-001" not in {c.doc_id for c in hits}


def test_effective_date_uses_business_timezone_not_utc(ingested, engine, embedder, settings):
    """At 20:00 UTC on 2 Dec it is already 3 Dec 01:30 in IST: an article effective on
    3 Dec must be served (the old SQL current_date used the DB's UTC date)."""
    from datetime import date, datetime, timezone

    from sqlalchemy import update
    from sqlalchemy.orm import Session

    from app.config import local_today

    utc_evening = datetime(2026, 12, 2, 20, 0, tzinfo=timezone.utc)
    assert local_today(settings, now=utc_evening) == date(2026, 12, 3)
    assert local_today(settings, now=datetime(2026, 12, 2, 18, 0, tzinfo=timezone.utc)) == date(2026, 12, 2)

    q = embedder.embed_query("account locked password reset")
    with Session(engine) as s:
        s.execute(update(Document).where(Document.doc_id == "KB-001").values(effective_date=date(2026, 12, 3)))
        s.commit()
        from app.retrieval import vector_store

        def served(today):
            orig = vector_store.local_today
            vector_store.local_today = lambda: today
            try:
                return "KB-001" in {c.doc_id for c in vector_search(s, q, 50, settings.approved_statuses)}
            finally:
                vector_store.local_today = orig

        assert not served(date(2026, 12, 2))  # future article stays hidden
        assert served(local_today(settings, now=utc_evening))  # visible from IST midnight
