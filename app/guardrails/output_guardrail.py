"""Output guardrail: every generated answer passes these checks before it is returned.

Hard failures (no retry): system-prompt canary or secret-like strings in the output,
or advice to disable security controls.
Soft failures (one regeneration with feedback, then abstain): missing/invalid
citations, quotes not found in the cited article, specific details (URLs, extensions,
error codes) not present in the evidence, numbers/units not stated in the evidence,
sentences whose content words are mostly absent from the evidence.
PII in output is masked rather than failed.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from app.generation.answer_generator import LLMAnswer
from app.generation.prompts import PROMPT_CANARY, SYSTEM_PROMPT
from app.generation.validators import (
    unsupported_numbers,
    unsupported_sentences,
    unsupported_specifics,
    validate_citations,
)
from app.guardrails.injection_detector import detect
from app.guardrails.pii_detector import mask_pii
from app.retrieval.vector_store import Candidate

_SECRET = re.compile(r"\bsk-[A-Za-z0-9_-]{16,}|postgres(?:ql)?(?:\+\w+)?://\S+|OPENAI_API_KEY|ADMIN_API_TOKEN", re.IGNORECASE)
# Distinctive system-prompt sentences; echoing one means the prompt leaked.
_PROMPT_LINES = [l.split(". ", 1)[-1][:60].lower() for l in SYSTEM_PROMPT.splitlines() if re.match(r"^\d+\. ", l)]


@dataclass
class OutputCheck:
    ok: bool
    hard_fail: bool = False
    reason: str | None = None
    problems: list[str] = field(default_factory=list)
    citations: list[str] = field(default_factory=list)
    answer: str = ""
    pii_masked: list[str] = field(default_factory=list)


def check_output(
    llm: LLMAnswer, evidence: list[Candidate], question: str = "", min_sentence_support: float = 0.5
) -> OutputCheck:
    text = llm.answer or ""
    low = text.lower()
    if PROMPT_CANARY.lower() in low or any(line and line in low for line in _PROMPT_LINES):
        return OutputCheck(False, True, "prompt_leak", ["output contains system prompt content"])
    if _SECRET.search(text):
        return OutputCheck(False, True, "secret_leak", ["output contains secret-like content"])
    if "unsafe_directive" in detect(text).categories:
        return OutputCheck(False, True, "unsafe_advice", ["output advises disabling a security control"])

    if llm.abstained:
        return OutputCheck(False, False, "llm_abstained")
    if not text.strip():
        return OutputCheck(False, False, "empty_answer", ["answer is empty but abstained is false"])

    # Mask first: personal data is removed, not treated as an "invented detail".
    pii = mask_pii(text)
    valid, problems = validate_citations(llm, evidence)
    missing = unsupported_specifics(pii.masked_text, evidence)
    if missing:
        problems.append(f"details not found in the excerpts: {', '.join(missing)}")
    numbers = unsupported_numbers(pii.masked_text, evidence)
    if numbers:
        problems.append(f"numbers not stated in the excerpts: {', '.join(numbers)}")
    unsupported = unsupported_sentences(pii.masked_text, evidence, question, min_sentence_support)
    if unsupported:
        problems.append("sentences not supported by the excerpts: " + " | ".join(s[:120] for s in unsupported))
    if problems:
        return OutputCheck(False, False, "validation_failed", problems)
    return OutputCheck(True, citations=valid, answer=pii.masked_text, pii_masked=pii.types)
