"""Employee-facing endpoints."""
from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool

from app.config import get_settings
from app.database.connection import check_db
from app.dependencies import get_rag_pipeline, rate_limit
from app.pipeline import RAGPipeline
from app.schemas.request import AskRequest
from app.schemas.response import AnswerResponse
from app.security.authentication import Principal, current_requester, get_principal, requester_hash

router = APIRouter()
log = logging.getLogger(__name__)


@router.post("/ask", response_model=AnswerResponse, dependencies=[Depends(rate_limit)])
async def ask(
    body: AskRequest,
    request: Request,
    pipeline: RAGPipeline = Depends(get_rag_pipeline),
    principal: Principal = Depends(get_principal),  # cached: same object rate_limit used
) -> AnswerResponse:
    s = get_settings()
    current_requester.set(requester_hash(principal, s))
    try:
        resp, _trace = await asyncio.wait_for(
            run_in_threadpool(pipeline.answer_with_trace, body.question, request.state.request_id),
            # Safety net only: the pipeline enforces request_timeout_s itself and stops.
            timeout=s.request_timeout_s + 5,
        )
    except TimeoutError as exc:
        raise HTTPException(504, "The assistant took too long to respond. Please try again or raise a ticket.") from exc
    return resp


@router.get("/articles")
def articles() -> list[dict]:
    """Public list of KB articles and their governance outcome (titles for citation chips;
    shows reviewers which articles were excluded and why). No article content."""
    from app.database.repositories import index_summary

    try:
        rows = index_summary()
    except Exception:  # noqa: BLE001
        raise HTTPException(503, detail={"status": "not_ready"}) from None
    return [
        {"doc_id": r["doc_id"], "title": r["title"], "status": r["status"], "served": bool(r["is_indexed"] and r["active_chunks"]),
         "exclusion_reason": r["exclusion_reason"]}
        for r in rows
    ]


@router.get("/health")
def health() -> dict:
    return {"status": "ok"}


def readiness_checks() -> dict:
    s = get_settings()
    checks = {"openai_api_key_configured": bool(s.openai_api_key and s.openai_api_key.get_secret_value())}
    try:
        checks["database"] = check_db()
        from app.database.repositories import index_summary

        checks["indexed_documents"] = sum(1 for d in index_summary() if d["is_indexed"] and d["active_chunks"])
    except Exception:  # noqa: BLE001 - never leak connection details
        checks["database"] = False
        checks["indexed_documents"] = 0
    checks["ready"] = checks["openai_api_key_configured"] and checks["database"] and checks["indexed_documents"] > 0
    return checks


@router.get("/ready")
def ready() -> dict:
    """Public and deliberately uninformative: details are on the admin-only /status."""
    checks = readiness_checks()
    if not checks["ready"]:
        log.warning("not_ready", extra={"checks": checks})
        raise HTTPException(503, detail={"status": "not_ready"})
    return {"status": "ready"}
