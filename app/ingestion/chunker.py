"""Heading-aware Markdown chunking.

- Split at `##` headings; text before the first `##` is the "Overview" chunk.
- Articles without `##` headings (KB-003, KB-004, KB-006) stay whole: they are short.
- Markdown tables are atomic blocks and are never split (KB-003 SLA table, KB-007
  error-code table). An oversized section is packed block-by-block, so a table can
  only ever move as a whole.
- Every chunk is prefixed with "[doc_id] title > section" so the embedding and the
  LLM both see the article context, and carries full document metadata.
- `defined_terms`: identifiers defined in a table's first column (P1..P4, ZT-401 ...).
  Retrieval uses them to pull in the defining chunk when evidence mentions a term
  (e.g. KB-005 says "raise it as P1" -> KB-003 defines P1 and the ext. 4357 rule).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from app.ingestion.metadata import DocumentMetadata

_H2 = re.compile(r"^##\s+(.*)$")
_H1 = re.compile(r"^#\s+(.*)$")
_TERM = re.compile(r"^[A-Z]{1,4}-?\d{1,4}$")
_DOC_REF = re.compile(r"\bKB-\d{3}\b")
_TERM_IN_TEXT = re.compile(r"\b(?:[A-Z]{1,4}-\d{1,4}|P[1-4])\b")


@dataclass
class Chunk:
    chunk_id: str
    doc_id: str
    chunk_index: int
    heading: str
    content: str
    metadata: dict = field(default_factory=dict)


def _split_sections(body: str) -> list[tuple[str, list[str]]]:
    sections: list[tuple[str, list[str]]] = [("Overview", [])]
    for line in body.splitlines():
        if _H1.match(line) and not line.startswith("##"):
            continue  # H1 duplicates the title, which is in the chunk header
        m = _H2.match(line)
        if m:
            sections.append((m.group(1).strip(), []))
        else:
            sections[-1][1].append(line)
    return [(h, lines) for h, lines in sections if "\n".join(lines).strip()]


def _blocks(lines: list[str]) -> list[str]:
    """Group lines into atomic blocks: a whole table, or a paragraph/list run."""
    blocks: list[list[str]] = []
    cur: list[str] = []
    in_table = False
    for line in lines:
        is_table = line.lstrip().startswith("|")
        if not line.strip():
            if cur and not in_table:
                blocks.append(cur)
                cur = []
            continue
        if is_table != in_table and cur:
            blocks.append(cur)
            cur = []
        in_table = is_table
        cur.append(line)
    if cur:
        blocks.append(cur)
    return ["\n".join(b) for b in blocks]


def _table_terms(text: str) -> list[str]:
    terms = []
    for line in text.splitlines():
        if line.lstrip().startswith("|"):
            cells = [c.strip().strip("*") for c in line.strip().strip("|").split("|")]
            if cells and _TERM.match(cells[0]):
                terms.append(cells[0])
    return terms


def _pack(blocks: list[str], max_chars: int, overlap_chars: int) -> list[str]:
    parts: list[str] = []
    cur = ""
    for b in blocks:
        if cur and len(cur) + len(b) + 2 > max_chars:
            parts.append(cur)
            tail = cur[-overlap_chars:] if overlap_chars and not cur.lstrip().startswith("|") else ""
            cur = (tail + "\n\n" if tail else "") + b
        else:
            cur = f"{cur}\n\n{b}" if cur else b
    if cur:
        parts.append(cur)
    return parts


def chunk_document(
    meta: DocumentMetadata, body: str, content_hash: str, max_chars: int = 1800, overlap_chars: int = 0
) -> list[Chunk]:
    base_meta = {
        "doc_id": meta.doc_id,
        "title": meta.title,
        "status": meta.status,
        "effective_date": meta.effective_date.isoformat() if meta.effective_date else None,
        "owner": meta.owner,
        "content_hash": content_hash,
    }
    chunks: list[Chunk] = []
    for heading, lines in _split_sections(body):
        for part in _pack(_blocks(lines), max_chars, overlap_chars):
            idx = len(chunks)
            header = f"[{meta.doc_id}] {meta.title} > {heading}"
            content = f"{header}\n\n{part.strip()}"
            md = dict(base_meta)
            md["defined_terms"] = _table_terms(part)
            md["terms_used"] = sorted(t for t in set(_TERM_IN_TEXT.findall(part)) if not _DOC_REF.match(t))
            md["references"] = sorted(set(_DOC_REF.findall(part)) - {meta.doc_id})
            md["has_table"] = any(l.lstrip().startswith("|") for l in part.splitlines())
            chunks.append(
                Chunk(
                    chunk_id=f"{meta.doc_id}-{content_hash[:10]}-{idx:02d}",
                    doc_id=meta.doc_id,
                    chunk_index=idx,
                    heading=heading,
                    content=content,
                    metadata=md,
                )
            )
    return chunks
