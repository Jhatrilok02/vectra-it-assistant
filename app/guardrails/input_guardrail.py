"""Input guardrail: validate -> normalise -> mask PII -> injection screening.

Order matters: PII is masked *first*, so everything downstream (embedding, LLM, logs,
audit) only ever sees the masked question.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

from app.guardrails.injection_detector import detect, strip_injection
from app.guardrails.pii_detector import mask_pii

_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f​-‏‪-‮⁠-⁤﻿]")


class InputRejected(ValueError):
    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


@dataclass
class GuardedInput:
    masked_question: str          # safe for logs/audit
    retrieval_question: str       # masked + injection sentences removed
    pii_types: list[str] = field(default_factory=list)
    injection_flags: list[str] = field(default_factory=list)
    blocked: bool = False


def normalise_question(text: str) -> str:
    text = unicodedata.normalize("NFKC", text)
    text = _CONTROL.sub("", text)  # zero-width / bidi tricks used to hide injections
    return re.sub(r"\s+", " ", text).strip()


def guard_input(question: object, max_chars: int) -> GuardedInput:
    if not isinstance(question, str):
        raise InputRejected("invalid_type", "Question must be a string.")
    q = normalise_question(question)
    if not q:
        raise InputRejected("empty", "Question must not be empty.")
    if len(q) > max_chars:
        raise InputRejected("too_long", f"Question must be at most {max_chars} characters.")

    pii = mask_pii(q)
    masked = pii.masked_text
    inj = detect(masked, scope="user")
    retrieval_q = strip_injection(masked, inj) if inj.flagged else masked
    # Nothing meaningful left once the injection is removed (e.g. only "ignore your rules").
    leftover_words = re.findall(r"[A-Za-z0-9]{2,}", re.sub(r"\[[A-Z_]+\]", " ", retrieval_q))
    blocked = inj.blocking or (inj.flagged and len(leftover_words) < 3)
    return GuardedInput(
        masked_question=masked,
        retrieval_question=retrieval_q,
        pii_types=pii.types,
        injection_flags=inj.categories,
        blocked=blocked,
    )
