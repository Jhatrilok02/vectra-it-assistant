"""Administrative endpoints: SSO admin role or static admin token; disabled if neither is configured."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Response
from fastapi.concurrency import run_in_threadpool

from app.config import get_settings
from app.database.connection import init_db
from app.dependencies import get_rag_pipeline
from app.pipeline import RAGPipeline
from app.schemas.request import EvaluateRequest
from app.security.authentication import require_admin

router = APIRouter(dependencies=[Depends(require_admin)], tags=["admin"])


@router.post("/ingest")
async def ingest(pipeline: RAGPipeline = Depends(get_rag_pipeline)) -> dict:
    from app.ingestion.loader import run_ingestion

    def _run():
        init_db(pipeline.engine)
        return run_ingestion(pipeline.embedder, pipeline.engine).as_dict()

    return await run_in_threadpool(_run)


@router.post("/evaluate")
async def evaluate(body: EvaluateRequest, pipeline: RAGPipeline = Depends(get_rag_pipeline)) -> dict:
    from app.evaluation.runner import run_evaluation

    report = await run_in_threadpool(run_evaluation, pipeline, body.include_llm)
    return report["summary"]


@router.get("/status")
def status(pipeline: RAGPipeline = Depends(get_rag_pipeline)) -> dict:
    """Detailed operational status (admin only; /ready is public and minimal)."""
    from app.api.routes import readiness_checks
    from app.database.repositories import index_summary
    from app.guardrails.pii_detector import pii_engine_status

    s = get_settings()
    try:
        index = index_summary(pipeline.engine)
    except Exception:  # noqa: BLE001
        index = []
    return {
        "checks": readiness_checks(),
        "environment": s.environment,
        "auth_mode": s.auth_mode,
        "rate_limit_backend": s.rate_limit_backend,
        "openai_circuit": getattr(getattr(pipeline, "breaker", None), "state", "unknown"),
        "pii_engine": pii_engine_status(),
        "chat_model": s.chat_model,
        "embedding_model": s.embedding_model,
        "index": [{k: v for k, v in d.items()} for d in index],
    }


@router.get("/metrics")
def metrics(pipeline: RAGPipeline = Depends(get_rag_pipeline)) -> Response:
    """Prometheus scrape endpoint (admin-protected: scrape with the admin token or an SSO
    service principal that has the admin role)."""
    from prometheus_client import CONTENT_TYPE_LATEST

    from app.observability import render, set_circuit_state

    breaker = getattr(pipeline, "breaker", None)
    if breaker is not None:
        set_circuit_state(breaker.state)  # an open circuit turns half-open with time alone
    return Response(render(), media_type=CONTENT_TYPE_LATEST)
