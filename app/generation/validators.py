"""Citation and grounding validation (LLM citations are never trusted blindly).

A citation is valid only if
1. the doc_id is one of the retrieved, approved evidence articles (which implies it
   exists and is current), and
2. its supporting_quote really occurs in that article's retrieved text (normalised
   exact match, or a near-verbatim fuzzy match to tolerate whitespace/punctuation).

Specific facts in the answer (URLs/domains, extensions, error codes, KB ids) must
appear somewhere in the evidence text, which blocks invented or stale details such as
the retired vpn.vectralogistics.example address.

Numbers: every number in the answer must occur in the evidence, and a number bound
to a unit ("20 minutes", "8 hours", "14 characters") must occur with the same unit.
A valid citation quote therefore cannot carry a wrong figure ("unlocks after 20 minutes").

Sentence support: every answer sentence must draw most of its content words from the
evidence (or the question). Lexical, not semantic: it catches added steps or advice the
KB does not contain, not subtle contradictions built from KB words.
"""
from __future__ import annotations

import re
import unicodedata
from difflib import SequenceMatcher

from app.generation.answer_generator import LLMAnswer
from app.retrieval.vector_store import Candidate

_SPECIFICS = [
    re.compile(r"https?://[^\s)\]>,]+", re.IGNORECASE),
    re.compile(r"\b(?:[a-z0-9-]+\.)+(?:example|com|net|org|in|io|local)\b", re.IGNORECASE),
    re.compile(r"\bext(?:ension)?\.?\s*\d{3,5}\b", re.IGNORECASE),
    re.compile(r"\b[A-Z]{2,4}-\d{2,5}\b"),
    re.compile(r"\b0x[0-9A-Fa-f]{4,}\b"),
]


def normalise(text: str) -> str:
    t = unicodedata.normalize("NFKC", text).lower()
    t = t.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    t = t.replace("–", "-").replace("—", "-")
    t = re.sub(r"[*_`|>#]", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def quote_supported(quote: str, evidence_text: str) -> bool:
    q, e = normalise(quote).strip(" ."), normalise(evidence_text)
    if len(q) < 8:
        return False
    if q in e:
        return True
    m = SequenceMatcher(None, q, e, autojunk=False).find_longest_match(0, len(q), 0, len(e))
    if m.size / len(q) < 0.6:
        return False
    q_tokens = re.findall(r"[a-z0-9]+", q)
    e_tokens = set(re.findall(r"[a-z0-9]+", e))
    return sum(t in e_tokens for t in q_tokens) / max(1, len(q_tokens)) >= 0.9


def _norm_specific(s: str) -> str:
    s = s.lower().rstrip(".")
    return re.sub(r"\s+", "", s.replace("extension", "ext").replace("ext.", "ext"))


def unsupported_specifics(answer: str, evidence: list[Candidate]) -> list[str]:
    ev = " ".join(c.content for c in evidence)
    ev_norm = _norm_specific(ev)
    missing = []
    for pat in _SPECIFICS:
        for m in pat.findall(answer):
            if _norm_specific(m).replace("https://", "").replace("http://", "") not in ev_norm:
                missing.append(m)
    return sorted(set(missing))


def validate_citations(llm: LLMAnswer, evidence: list[Candidate]) -> tuple[list[str], list[str]]:
    """Returns (valid_doc_ids in order, problems)."""
    by_doc: dict[str, str] = {}
    for c in evidence:
        by_doc[c.doc_id] = by_doc.get(c.doc_id, "") + "\n" + c.content
    problems, valid = [], []
    if not llm.citations:
        problems.append("answer has no citations")
    for cit in llm.citations:
        doc_id = cit.doc_id.strip().upper()
        if doc_id not in by_doc:
            problems.append(f"{doc_id} was not in the provided excerpts")
        elif not quote_supported(cit.supporting_quote, by_doc[doc_id]):
            problems.append(f"quote for {doc_id} does not appear in that article")
        elif doc_id not in valid:
            valid.append(doc_id)
    return valid, problems


# ---------------------------------------------------------------- numbers ----------
_NUMBER_WORDS = {
    "zero": "0", "one": "1", "two": "2", "three": "3", "four": "4", "five": "5", "six": "6",
    "seven": "7", "eight": "8", "nine": "9", "ten": "10", "eleven": "11", "twelve": "12",
    "thirteen": "13", "fourteen": "14", "fifteen": "15", "sixteen": "16", "twenty": "20",
    "thirty": "30", "forty": "40", "fifty": "50", "sixty": "60", "hundred": "100",
}
# unit word -> canonical unit
_UNITS = {
    "second": "second", "seconds": "second", "sec": "second", "secs": "second",
    "minute": "minute", "minutes": "minute", "min": "minute", "mins": "minute",
    "hour": "hour", "hours": "hour", "hr": "hour", "hrs": "hour",
    "day": "day", "days": "day", "week": "week", "weeks": "week", "month": "month", "months": "month",
    "gb": "gb", "mb": "gb_mb", "tb": "tb", "ghz": "ghz",
    "character": "character", "characters": "character", "chars": "character",
    "attempt": "attempt", "attempts": "attempt", "password": "password", "passwords": "password",
}
_LIST_MARKER = re.compile(r"(?m)^\s*\d+[.)]\s+")
_NUM_TOKEN = re.compile(r"\d+(?:\.\d+)?|[a-z]+")


def _numeric_tokens(text: str) -> list[str]:
    t = _LIST_MARKER.sub(" ", text.lower())
    t = t.replace("-", " ")  # "8-hour" -> "8 hour"
    toks = _NUM_TOKEN.findall(t)
    return [_NUMBER_WORDS.get(x, x) for x in toks]


def _number_facts(text: str, window: int, all_units: bool) -> tuple[set[str], set[tuple[str, str]]]:
    """(all numbers, (number, unit) pairs where a unit follows within `window` words).

    The answer binds each number to its first unit (window 3). The evidence uses a wider
    window and keeps every unit before the next number, so "5 failed sign-in attempts"
    still supports an answer saying "5 failed attempts".
    """
    toks = _numeric_tokens(text)
    numbers, pairs = set(), set()
    for i, tok in enumerate(toks):
        if tok[0].isdigit():
            numbers.add(tok)
            for nxt in toks[i + 1 : i + 1 + window]:
                if nxt[0].isdigit():
                    break
                if nxt in _UNITS:
                    pairs.add((tok, _UNITS[nxt]))
                    if not all_units:
                        break
    return numbers, pairs


def unsupported_numbers(answer: str, evidence: list[Candidate]) -> list[str]:
    ev_numbers, ev_pairs = _number_facts(" ".join(c.content for c in evidence), window=6, all_units=True)
    numbers, pairs = _number_facts(answer, window=3, all_units=False)
    bad = [n for n in sorted(numbers) if n not in ev_numbers]
    bad += [f"{n} {u}" for n, u in sorted(pairs) if (n, u) not in ev_pairs and n in ev_numbers]
    return bad


# ------------------------------------------------------------ sentence support -------
_STOP = set("""
a about above after again all also am an and any are as at be because been before being below between both but by
can could did do does doing don't down during each few for from further had has have having he her here hers him his
how i if in into is it its itself just me more most my no nor not now of off on once only or other our ours out over
own same she should so some such than that the their them then there these they this those through to too under until
up very was we were what when where which while who whom why will with would you your yours yourself
please need needs must may might also however therefore instead first next finally then still already
make sure ensure try check follow following step steps help resolve resolving issue issues problem
recommend recommended advise advised suggest suggested able use using used get getting go going
company employee employees staff it's that's here's let know one ones way ways thing things case cases
""".split())
_WORD = re.compile(r"[a-z][a-z0-9'-]{2,}")


def _stems(text: str) -> set[str]:
    return {w[:5] for w in _WORD.findall(normalise(text)) if w not in _STOP}


def _sentences(text: str) -> list[str]:
    t = _LIST_MARKER.sub("\n", text)
    parts = re.split(r"(?<=[.!?])\s+|\n+", t)
    return [p.strip() for p in parts if p.strip()]


def sentence_support(sentence: str, allowed: set[str]) -> tuple[float, int]:
    words = [w[:5] for w in _WORD.findall(normalise(sentence)) if w not in _STOP]
    if not words:
        return 1.0, 0
    return sum(w in allowed for w in words) / len(words), len(words)


def unsupported_sentences(
    answer: str, evidence: list[Candidate], question: str = "", min_support: float = 0.5, min_words: int = 4
) -> list[str]:
    allowed = _stems(" ".join(c.content for c in evidence)) | _stems(question)
    bad = []
    for s in _sentences(answer):
        score, n = sentence_support(s, allowed)
        if n >= min_words and score < min_support:
            bad.append(s)
    return bad
