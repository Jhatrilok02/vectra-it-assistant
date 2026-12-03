"""Run the evaluation suite against the live pipeline.

Usage: python scripts/evaluate.py [--retrieval-only] [--dataset holdout] [--repeat N]
  --dataset NAME   data/eval/NAME.json (default: dataset)
  --repeat N       run each case N times; a case passes only if all N runs pass
Writes reports/<eval_report|eval_retrieval_only|eval_NAME>.{md,json}.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import PROJECT_ROOT  # noqa: E402
from app.evaluation.runner import run_evaluation  # noqa: E402
from app.logging_config import configure_logging  # noqa: E402
from app.pipeline import RAGPipeline  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--retrieval-only", action="store_true")
    ap.add_argument("--dataset", default="dataset")
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--name", default=None, help="report file stem")
    a = ap.parse_args()
    configure_logging("WARNING")
    path = PROJECT_ROOT / "data" / "eval" / f"{a.dataset}.json"
    name = a.name or (None if a.dataset == "dataset" else f"eval_{a.dataset}")
    report = run_evaluation(RAGPipeline(audit=False), include_llm=not a.retrieval_only,
                            dataset_path=path, name=name, repeat=a.repeat)
    print(json.dumps(report["summary"], indent=2))
    for r in report["results"]:
        status = "PASS" if r["passed"] else ("FLAKY" if r["flaky"] else "FAIL")
        print(f"{status:5} {r['id']:26} {r['runs_passed']}/{r['runs']} abstained={r.get('abstained')!s:5} "
              f"cites={r.get('citations', '-')} {'; '.join(r['failures'])}")
    return 0 if report["summary"]["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
