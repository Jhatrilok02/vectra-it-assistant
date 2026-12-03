"""Calibrate MIN_SIMILARITY on the evaluation dataset.

For every case it records the best cosine similarity among *approved* chunks, then
compares answerable questions with out-of-KB ones. It prints the observed ranges and a
suggested threshold; it does not change configuration. With ~35 questions this is a
sanity check, not a statistically sound calibration.

Usage: python -m scripts.calibrate
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import PROJECT_ROOT, get_settings  # noqa: E402
from app.database.connection import get_session_factory  # noqa: E402
from app.evaluation.dataset import load_dataset  # noqa: E402
from app.guardrails.input_guardrail import guard_input  # noqa: E402
from app.retrieval.embeddings import OpenAIEmbedder  # noqa: E402
from app.retrieval.vector_store import vector_search  # noqa: E402


def main() -> int:
    s = get_settings()
    emb = OpenAIEmbedder(s)
    Session = get_session_factory()
    rows = []
    with Session() as session:
        for case in load_dataset():
            g = guard_input(case.question, s.max_question_chars)
            if g.blocked:
                continue
            hits = vector_search(session, emb.embed_query(g.retrieval_question), 3, s.approved_statuses)
            top = hits[0] if hits else None
            group = "answerable" if case.expected_abstain is False else ("out_of_kb" if case.expected_abstain else "either")
            rows.append((case.id, group, round(top.similarity, 4) if top else 0.0, top.doc_id if top else "-"))

    ans = [r[2] for r in rows if r[1] == "answerable"]
    ood = [r[2] for r in rows if r[1] == "out_of_kb"]
    lines = ["# Similarity calibration", "", f"Embedding model `{s.embedding_model}`; current MIN_SIMILARITY = {s.min_similarity}", "",
             "| case | group | top similarity | top doc |", "| --- | --- | --- | --- |"]
    lines += [f"| {a} | {b} | {c} | {d} |" for a, b, c, d in sorted(rows, key=lambda r: r[2])]
    lines += ["", f"- answerable: min {min(ans)}, max {max(ans)} (n={len(ans)})",
              f"- out-of-KB:  min {min(ood)}, max {max(ood)} (n={len(ood)})"]
    if min(ans) > max(ood):
        sugg = round((min(ans) + max(ood)) / 2, 3)
        lines.append(f"- Separable on this set. Midpoint suggestion: **{sugg}**. "
                     "Out-of-KB questions that still look similar are left to the LLM abstention + citation checks.")
    else:
        sugg = round(min(ans) - 0.02, 3)
        lines.append(f"- NOT separable on this set (overlap). Suggest a recall-first threshold just under the lowest "
                     f"answerable score: **{sugg}**; out-of-KB questions above it rely on the LLM abstention and "
                     "citation validation.")
    out = PROJECT_ROOT / "reports" / "calibration.md"
    out.parent.mkdir(exist_ok=True)
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
