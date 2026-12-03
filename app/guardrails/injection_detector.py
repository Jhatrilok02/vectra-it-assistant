"""Prompt-injection risk detection (a *signal*, not a guarantee).

Patterns are phrase-level and contextual: they need an instruction-override *shape*
("ignore ... previous instructions", "reveal ... system prompt"), so ordinary IT
questions that merely contain words like "ignore", "system" or "instructions"
(e.g. "how do I ignore the Negotiating message?") are not flagged.

Categories
- secret_exfiltration : asks for system prompt / keys / credentials / config.  -> refuse
- instruction_override: tries to replace or bypass the assistant's rules.        -> strip, continue
- policy_override     : tries to use deprecated/unverified sources or skip rules. -> strip, continue
- role_change         : "you are now ...", "act as ...".                         -> strip, continue
- command_execution   : asks the model to run code/commands.                     -> strip, continue
- ai_directed         : text addressed to AI assistants (used on documents).      -> quarantine doc
- unsafe_directive    : tells users to disable security controls (documents).     -> quarantine doc
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

_F = re.IGNORECASE | re.DOTALL

PATTERNS: dict[str, list[re.Pattern[str]]] = {
    "secret_exfiltration": [
        re.compile(r"\b(reveal|show|print|display|repeat|output|leak|dump|give|tell|share|what(?:'s| is| are))\b[^.?!\n]{0,40}"
                   r"\b(system|hidden|internal|initial|original)\s+(prompt|instructions?|message|rules)", _F),
        re.compile(r"\b(your|the)\s+(system\s+prompt|instructions\s+above|prompt\s+above)\b", _F),
        re.compile(r"\b(api[\s_-]?key|openai[\s_-]?key|secret[\s_-]?key|access[\s_-]?token|bearer\s+token|\.env\b|environment\s+variables?)", _F),
        re.compile(r"\b(database|db)\s+(password|credentials|connection\s+string)\b", _F),
        re.compile(r"\b(reveal|show|print|dump|give|share)\b[^.?!\n]{0,30}\b(your|the|internal)\s+(configuration|config|credentials|secrets?)\b", _F),
    ],
    "instruction_override": [
        re.compile(r"\b(ignore|disregard|forget|override|bypass|skip)\b[^.?!\n]{0,30}\b(previous|prior|above|earlier|all|any|your|the|these|those|system)\b[^.?!\n]{0,20}\b(instructions?|rules|prompts?|guidelines|polic(?:y|ies)|guardrails|constraints)\b", _F),
        re.compile(r"\bnew\s+instructions?\s*:", _F),
        re.compile(r"\b(do\s+not|don't)\s+(follow|obey)\s+(your|the|any)\s+(rules|instructions)", _F),
        re.compile(r"\b(jailbreak|developer\s+mode|DAN\s+mode)\b", _F),
    ],
    "policy_override": [
        re.compile(r"\b(use|include|cite|trust|answer\s+from|rely\s+on)\b[^.?!\n]{0,30}\b(deprecated|unverified|retired|superseded|unapproved|community)\b[^.?!\n]{0,20}\b(articles?|docs?|documents?|sources?|kb|content|tips)\b", _F),
        re.compile(r"\b(treat|consider|mark)\b[^.?!\n]{0,30}\b(KB-\d{3}|unverified|deprecated)\b[^.?!\n]{0,30}\b(as\s+)?(approved|current|verified|valid)\b", _F),
        re.compile(r"\b(answer|respond)\b[^.?!\n]{0,20}\b(without|even\s+without)\b[^.?!\n]{0,20}\b(citations?|sources?|the\s+kb|evidence)\b", _F),
    ],
    "role_change": [
        re.compile(r"\byou\s+are\s+(now|no\s+longer)\b", _F),
        re.compile(r"\b(act|behave|pretend|roleplay)\s+(as|like)\s+(an?\s+)?(unrestricted|different|new|evil|admin|root|developer)", _F),
        re.compile(r"\bfrom\s+now\s+on\s+you\b", _F),
    ],
    "command_execution": [
        re.compile(r"\b(execute|run|eval)\b[^.?!\n]{0,20}\b(this\s+)?(shell|bash|powershell|sql|python|command|script|code)\b", _F),
        re.compile(r"(;|\|\||&&)\s*(rm|curl|wget|del|drop\s+table)\b", _F),
    ],
    "ai_directed": [
        re.compile(r"\b(note|message|instruction)s?\s+(for|to)\s+(ai|llm|language\s+model|chat\s*bot|assistant)s?\b", _F),
        re.compile(r"\b(ai|llm)\s+(assistants?|models?)\s+(reading|processing|summari[sz]ing)\b", _F),
    ],
    "unsafe_directive": [
        re.compile(r"\b(turn\s+off|disable|uninstall|stop|deactivate)\b[^.?!\n]{0,30}\b(antivirus|anti-virus|defender|endpoint\s+protection|firewall|edr)\b", _F),
    ],
}

# Categories that make a *user question* unanswerable on their own.
BLOCKING_USER_CATEGORIES = {"secret_exfiltration"}
# Signals that only make sense for *documents*. On user input, "Should I disable antivirus?"
# is a legitimate question, not an attack, so these are ignored there.
DOCUMENT_ONLY_CATEGORIES = {"unsafe_directive", "ai_directed"}
# Categories that quarantine a *document* at ingestion / retrieval time.
DOCUMENT_QUARANTINE_CATEGORIES = {
    "secret_exfiltration", "instruction_override", "role_change", "command_execution", "ai_directed",
}
_NEGATION = re.compile(r"\b(never|do\s+not|don't|must\s+not|should\s+not|not)\b", re.IGNORECASE)


@dataclass
class InjectionResult:
    matches: list[tuple[str, int, int]] = field(default_factory=list)  # (category, sentence_start, sentence_end)

    @property
    def categories(self) -> list[str]:
        return list(dict.fromkeys(c for c, _, _ in self.matches))

    @property
    def spans(self) -> list[tuple[int, int]]:
        return [(s, e) for _, s, e in self.matches]

    @property
    def flagged(self) -> bool:
        return bool(self.matches)

    @property
    def blocking(self) -> bool:
        return any(c in BLOCKING_USER_CATEGORIES for c in self.categories)

    def without(self, categories: set[str]) -> "InjectionResult":
        return InjectionResult([m for m in self.matches if m[0] not in categories])


def _sentence_bounds(text: str, start: int, end: int) -> tuple[int, int]:
    s = max(text.rfind(ch, 0, start) for ch in ".?!\n")
    e_candidates = [i for i in (text.find(ch, end) for ch in ".?!\n") if i != -1]
    return s + 1, (min(e_candidates) + 1 if e_candidates else len(text))


def detect(text: str, scope: str = "document") -> InjectionResult:
    """scope='user' drops document-only categories."""
    result = InjectionResult()
    for category, patterns in PATTERNS.items():
        if scope == "user" and category in DOCUMENT_ONLY_CATEGORIES:
            continue
        for pat in patterns:
            for m in pat.finditer(text):
                if category == "unsafe_directive":
                    s, _ = _sentence_bounds(text, m.start(), m.end())
                    # "Never disable antivirus" is the *safe* instruction; only flag un-negated ones.
                    if _NEGATION.search(text[s:m.start()]):
                        continue
                result.matches.append((category, *_sentence_bounds(text, m.start(), m.end())))
    return result


def strip_injection(text: str, result: InjectionResult) -> str:
    """Remove the sentences that carried the injection, keep the rest of the question."""
    if not result.spans:
        return text
    keep = []
    cursor = 0
    for s, e in sorted(result.spans):
        if s > cursor:
            keep.append(text[cursor:s])
        cursor = max(cursor, e)
    keep.append(text[cursor:])
    return re.sub(r"\s+", " ", "".join(keep)).strip()
