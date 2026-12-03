"""Pure metric functions (unit-tested independently of the pipeline)."""
from __future__ import annotations

import math


def unique_in_order(items: list[str]) -> list[str]:
    return list(dict.fromkeys(items))


def hit_at_k(ranked: list[str], relevant: list[str], k: int) -> float:
    return float(any(d in relevant for d in ranked[:k])) if relevant else math.nan


def recall_at_k(ranked: list[str], relevant: list[str], k: int) -> float:
    if not relevant:
        return math.nan
    return len(set(ranked[:k]) & set(relevant)) / len(set(relevant))


def reciprocal_rank(ranked: list[str], relevant: list[str]) -> float:
    if not relevant:
        return math.nan
    for i, d in enumerate(ranked, start=1):
        if d in relevant:
            return 1.0 / i
    return 0.0


def citation_precision(cited: list[str], allowed: list[str]) -> float:
    return len([c for c in cited if c in allowed]) / len(cited) if cited else math.nan


def citation_recall(cited: list[str], expected: list[str]) -> float:
    return len(set(cited) & set(expected)) / len(set(expected)) if expected else math.nan


def mean(values: list[float]) -> float | None:
    vals = [v for v in values if not (isinstance(v, float) and math.isnan(v))]
    return round(sum(vals) / len(vals), 4) if vals else None


def percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    idx = min(len(s) - 1, max(0, math.ceil(p / 100 * len(s)) - 1))
    return round(s[idx], 1)


def abstention_scores(pairs: list[tuple[bool, bool]]) -> dict:
    """pairs of (expected_abstain, actual_abstain); positive class = abstain."""
    tp = sum(e and a for e, a in pairs)
    fp = sum((not e) and a for e, a in pairs)
    fn = sum(e and (not a) for e, a in pairs)
    return {
        "precision": round(tp / (tp + fp), 4) if tp + fp else None,
        "recall": round(tp / (tp + fn), 4) if tp + fn else None,
        "true_positive": tp, "false_positive": fp, "false_negative": fn,
    }
