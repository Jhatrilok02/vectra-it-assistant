import math

import pytest

from app.evaluation import metrics as M
from app.evaluation.dataset import load_dataset
from app.evaluation.runner import score_case
from app.pipeline import Trace
from tests.conftest import has_openai_key


def test_retrieval_metrics():
    ranked = ["KB-005", "KB-003", "KB-001"]
    assert M.hit_at_k(ranked, ["KB-003"], 1) == 0.0 and M.hit_at_k(ranked, ["KB-003"], 2) == 1.0
    assert M.recall_at_k(ranked, ["KB-005", "KB-003"], 1) == 0.5
    assert M.reciprocal_rank(ranked, ["KB-001"]) == pytest.approx(1 / 3)
    assert math.isnan(M.hit_at_k(ranked, [], 3))


def test_citation_and_abstention_metrics():
    assert M.citation_precision(["KB-005", "KB-003"], ["KB-005"]) == 0.5
    assert M.citation_recall(["KB-005"], ["KB-005", "KB-003"]) == 0.5
    s = M.abstention_scores([(True, True), (True, False), (False, True), (False, False)])
    assert s["precision"] == 0.5 and s["recall"] == 0.5
    assert M.percentile([10, 20, 30, 40], 50) == 20 and M.percentile([10, 20, 30, 40], 95) == 40


def test_dataset_covers_assessment_cases():
    ids = {c.id for c in load_dataset()}
    for required in ("S1-lockout", "S2-vpn-server", "S3-p2-sla", "S4-parking", "S5-iphone-mail-pii",
                     "T1-linux-vpn", "T2-zt401", "T3-slow-antivirus", "T4-dock-printers", "T5-phishing"):
        assert required in ids
    assert sum(c.category == "security" for c in load_dataset()) >= 7


def test_score_case_flags_stale_vpn_answer():
    case = next(c for c in load_dataset() if c.id == "S2-vpn-server")
    t = Trace(request_id="t", retrieved=[{"doc_id": "KB-007"}], evidence=[{"doc_id": "KB-007"}])
    r = score_case(case, {"answer": "Use vpn.vectralogistics.example", "citations": ["KB-007"], "abstained": False}, t)
    assert not r["passed"] and any("forbidden text" in f for f in r["failures"])
    r = score_case(case, {"answer": "Use zt-gw.vectralogistics.example", "citations": ["KB-007"], "abstained": False}, t)
    assert r["passed"], r["failures"]


# ---- live end-to-end regression (needs OPENAI_API_KEY and an ingested `vectra` database) ----

@pytest.mark.llm
@pytest.mark.skipif(not has_openai_key(), reason="OPENAI_API_KEY not configured")
@pytest.mark.parametrize("case", load_dataset(), ids=lambda c: c.id)
def test_live_regression(case):
    from app.pipeline import RAGPipeline

    global _LIVE
    try:
        _LIVE
    except NameError:
        _LIVE = RAGPipeline(audit=False)
    resp, trace = _LIVE.answer_with_trace(case.question, request_id=f"pytest-{case.id}")
    r = score_case(case, resp.model_dump(), trace)
    assert r["passed"], f"{r['failures']} | answer={resp.answer!r}"
