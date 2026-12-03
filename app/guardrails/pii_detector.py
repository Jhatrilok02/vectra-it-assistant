"""PII detection and masking.

Three layers, applied in this order:
1. Deterministic regex recognisers for structured identifiers (email, Indian mobile,
   card, Aadhaar, PAN, Vectra employee id). Ordered so more specific types win;
   technical tokens (ZT-401, 0x80070005, ext. 7333) are deliberately not matched.
2. Self-introduction heuristic ("I'm X", "my name is X").
3. Microsoft Presidio (spaCy NER) for PERSON names anywhere in the text, e.g.
   "my manager Rahul Verma". An entity made only of words that occur in the KB itself
   is never masked: NER tags product/UI terms like "Refresh" (from "Refresh profile")
   or "Intune" as people, and those must survive for retrieval to work.

If Presidio or the spaCy model cannot load, layers 1-2 still run and the failure is
logged once and reported by `pii_engine_status()`.

Known limits (measured): a lone first name at the start of a sentence ("Priya from
finance ...") is missed by en_core_web_sm and en_core_web_md alike; a person whose
name is also a KB word would not be masked.
"""
from __future__ import annotations

import logging
import re
import threading
from dataclasses import dataclass, field
from functools import lru_cache

log = logging.getLogger(__name__)

_RECOGNISERS: list[tuple[str, re.Pattern[str]]] = [
    ("EMAIL", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
    # Indian mobile: optional +91/91/0 prefix, 10 digits starting 6-9, optional 5-5 split.
    ("PHONE", re.compile(r"(?<![\w+])(?:\+?91[\s-]?|0)?[6-9]\d{4}[\s-]?\d{5}(?!\d)")),
    # Card before Aadhaar: a 16-digit card would otherwise be partly matched as a 12-digit Aadhaar.
    ("CARD", re.compile(r"(?<!\d)(?:\d{4}[\s-]){3}\d{4}(?!\d)")),
    # Aadhaar: 12 digits in 4-4-4 groups, first digit 2-9.
    ("AADHAAR", re.compile(r"(?<!\d)[2-9]\d{3}[\s-]?\d{4}[\s-]?\d{4}(?!\d)")),
    # Generic international phone with explicit + country code.
    ("PHONE", re.compile(r"(?<![\w])\+\d{1,3}[\s-]?\(?\d{2,4}\)?[\s-]?\d{3,4}[\s-]?\d{3,4}(?!\d)")),
    ("PAN", re.compile(r"\b[A-Z]{3}[ABCFGHLJPT][A-Z]\d{4}[A-Z]\b")),
    # Vectra employee ID format from KB-001 (VX#####).
    ("EMPLOYEE_ID", re.compile(r"\bVX\d{5}\b", re.IGNORECASE)),
]

_NAME_WORD = r"[A-Z][a-z]+(?:[-'][A-Z][a-z]+)?"
_NAME_INTRO = re.compile(
    rf"\b(?:I'm|I am|Im|my name is|this is|name:)\s+(?P<name>{_NAME_WORD}(?:\s+{_NAME_WORD}){{0,2}})",
    re.IGNORECASE,
)
# Capitalised words after "this is"/"I'm" that are not names.
_NOT_NAMES = {
    "unable", "not", "trying", "getting", "having", "locked", "outlook", "zentunnel", "securelink",
    "working", "from", "in", "at", "on", "a", "an", "the", "urgent", "new", "still", "using", "facing",
}


@dataclass
class PIIResult:
    masked_text: str
    types: list[str] = field(default_factory=list)

    @property
    def found(self) -> bool:
        return bool(self.types)


def _mask_names(text: str, types: list[str]) -> str:
    def repl(m: re.Match[str]) -> str:
        words = m.group("name").split()
        # keep only the leading run of words that look like a name
        name_words = []
        for w in words:
            if w.lower() in _NOT_NAMES or not w[0].isupper():
                break
            name_words.append(w)
        if not name_words:
            return m.group(0)
        types.append("PERSON")
        prefix = m.group(0)[: m.start("name") - m.start(0)]
        rest = " ".join(words[len(name_words):])
        return f"{prefix}[PERSON]" + (f" {rest}" if rest else "")

    # Case-sensitive on the name itself: the trigger phrase is case-insensitive
    # but the captured words must be capitalised (checked in repl).
    return _NAME_INTRO.sub(repl, text)


_PLACEHOLDER = re.compile(r"\[[A-Z_]+\]")
_ner_lock = threading.Lock()
_ner_state: dict = {"engine": None, "status": "not_loaded"}


@lru_cache
def _kb_vocabulary() -> frozenset[str]:
    """Lower-cased words of every KB article: NER hits made only of these are not people."""
    from app.config import get_settings

    words: set[str] = set()
    for path in get_settings().kb_dir.glob("*.md"):
        words |= set(re.findall(r"[a-z0-9]+", path.read_text(encoding="utf-8").lower()))
    return frozenset(words)


def _ner_engine():
    """Lazily builds the Presidio analyzer once per process; None if disabled/unavailable."""
    from app.config import get_settings

    s = get_settings()
    if not s.pii_ner_enabled:
        _ner_state["status"] = "disabled"
        return None
    if _ner_state["engine"] is not None or _ner_state["status"].startswith("unavailable"):
        return _ner_state["engine"]
    with _ner_lock:
        if _ner_state["engine"] is None and not _ner_state["status"].startswith("unavailable"):
            try:
                from presidio_analyzer import AnalyzerEngine, RecognizerRegistry
                from presidio_analyzer.nlp_engine import NlpEngineProvider
                from presidio_analyzer.predefined_recognizers import SpacyRecognizer

                nlp = NlpEngineProvider(nlp_configuration={
                    "nlp_engine_name": "spacy",
                    "models": [{"lang_code": "en", "model_name": s.pii_ner_model}],
                }).create_engine()
                # Only the NER PERSON recogniser: structured identifiers are handled by the
                # tested regexes above, and no recogniser that needs network data is loaded.
                registry = RecognizerRegistry(supported_languages=["en"])
                registry.add_recognizer(SpacyRecognizer(supported_language="en", supported_entities=["PERSON"]))
                _ner_state["engine"] = AnalyzerEngine(nlp_engine=nlp, registry=registry, supported_languages=["en"])
                _ner_state["status"] = f"presidio:{s.pii_ner_model}"
            except Exception as exc:  # noqa: BLE001 - degrade to regex, but loudly
                _ner_state["status"] = f"unavailable: {type(exc).__name__}"
                log.error("pii_ner_unavailable", extra={"error": type(exc).__name__, "model": s.pii_ner_model})
    return _ner_state["engine"]


def pii_engine_status() -> str:
    _ner_engine()
    return _ner_state["status"]


def _mask_ner_persons(text: str, types: list[str]) -> str:
    engine = _ner_engine()
    if engine is None:
        return text
    from app.config import get_settings

    vocab = _kb_vocabulary()
    results = engine.analyze(text=text, language="en", entities=["PERSON"],
                             score_threshold=get_settings().pii_ner_min_score)
    spans = []
    for r in results:
        span = text[r.start:r.end]
        if _PLACEHOLDER.search(span):
            continue
        tokens = re.findall(r"[a-z0-9]+", span.lower())
        if not tokens or all(t in vocab for t in tokens):
            continue  # product/UI vocabulary from the KB, not a person
        spans.append((r.start, r.end))
    if not spans:
        return text
    types.append("PERSON")
    for start, end in sorted(set(spans), reverse=True):
        text = text[:start] + "[PERSON]" + text[end:]
    return text


def mask_pii(text: str) -> PIIResult:
    types: list[str] = []
    masked = text
    for label, pattern in _RECOGNISERS:
        masked, n = pattern.subn(f"[{label}]", masked)
        if n:
            types.append(label)
    masked = _mask_names(masked, types)
    masked = _mask_ner_persons(masked, types)
    return PIIResult(masked_text=masked, types=sorted(set(types)))


def contains_pii(text: str) -> list[str]:
    return mask_pii(text).types
