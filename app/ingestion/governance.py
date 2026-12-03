"""Document governance: decides which articles may ever be served.

Authority is established from metadata and explicit rules, never from vector
similarity. Every exclusion carries a human-readable reason for the manifest.

Rules (in order)
1. status must be in APPROVED_STATUSES (default: current).          KB-002 deprecated, KB-099 unverified
2. a document with superseded_by set cannot be served, whatever its status says.
3. a document named in another accepted document's `supersedes` is excluded.
4. duplicate doc_id: the latest effective_date wins.
5. content scan: an otherwise-approved article containing instructions aimed at AI
   systems (prompt injection) is quarantined for owner review.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from app.guardrails.injection_detector import DOCUMENT_QUARANTINE_CATEGORIES, detect
from app.ingestion.metadata import DocumentMetadata
from app.ingestion.parser import ParsedDocument


@dataclass
class GovernanceDecision:
    doc: ParsedDocument
    meta: DocumentMetadata
    accepted: bool
    reason: str | None = None
    warnings: tuple[str, ...] = ()


def apply_governance(
    items: list[tuple[ParsedDocument, DocumentMetadata]],
    approved_statuses: list[str],
    today: date | None = None,
) -> list[GovernanceDecision]:
    today = today or date.today()
    decisions: dict[int, GovernanceDecision] = {}

    for i, (doc, meta) in enumerate(items):
        warnings: list[str] = []
        if meta.effective_date and meta.effective_date > today:
            warnings.append(f"effective_date {meta.effective_date} is in the future; hidden until then")
        inj = detect(doc.body)
        if inj.flagged:
            warnings.append(f"security scan flagged: {', '.join(inj.categories)}")
        if meta.status not in approved_statuses:
            reason = f"status '{meta.status}' is not approved"
            if meta.superseded_by:
                reason += f" (superseded by {meta.superseded_by})"
            decisions[i] = GovernanceDecision(doc, meta, False, reason, tuple(warnings))
            continue
        if meta.superseded_by:
            decisions[i] = GovernanceDecision(
                doc, meta, False, f"superseded_by {meta.superseded_by} is set despite status '{meta.status}'",
                tuple(warnings),
            )
            continue
        bad = [c for c in inj.categories if c in DOCUMENT_QUARANTINE_CATEGORIES]
        if bad:
            decisions[i] = GovernanceDecision(
                doc, meta, False, f"quarantined: suspected prompt injection ({', '.join(bad)}); needs owner review"
            )
            continue
        decisions[i] = GovernanceDecision(doc, meta, True, None, tuple(warnings))

    # Rule 3: superseded by an accepted document.
    superseded = {d.meta.supersedes: d.meta.doc_id for d in decisions.values() if d.accepted and d.meta.supersedes}
    for d in decisions.values():
        if d.accepted and d.meta.doc_id in superseded:
            d.accepted = False
            d.reason = f"superseded by {superseded[d.meta.doc_id]}"

    # Rule 4: duplicate doc_ids among accepted documents.
    by_id: dict[str, list[GovernanceDecision]] = {}
    for d in decisions.values():
        if d.accepted:
            by_id.setdefault(d.meta.doc_id, []).append(d)
    for doc_id, group in by_id.items():
        if len(group) > 1:
            group.sort(key=lambda g: (g.meta.effective_date or date.min), reverse=True)
            for loser in group[1:]:
                loser.accepted = False
                loser.reason = f"duplicate {doc_id}; newer version in {group[0].doc.source_filename}"

    return [decisions[i] for i in range(len(items))]
