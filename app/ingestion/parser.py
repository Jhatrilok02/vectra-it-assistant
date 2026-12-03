"""Markdown + front-matter parser.

The KB front matter is a flat `key: value` block between `---` lines. A tiny explicit
parser avoids a YAML dependency and, importantly, never evaluates anything.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

_FRONT_MATTER = re.compile(r"\A---\s*\n(?P<fm>.*?)\n---\s*\n(?P<body>.*)\Z", re.DOTALL)
_KV = re.compile(r"^(?P<key>[A-Za-z_][A-Za-z0-9_]*)\s*:\s*(?P<value>.*?)\s*$")


class ParseError(ValueError):
    pass


@dataclass(frozen=True)
class ParsedDocument:
    source_filename: str
    front_matter: dict[str, str]
    body: str
    content_hash: str  # sha256 of the full normalised file (metadata + body)


def parse_markdown(text: str, source_filename: str) -> ParsedDocument:
    normalised = text.replace("\r\n", "\n").replace("\r", "\n").lstrip("﻿")
    m = _FRONT_MATTER.match(normalised)
    if not m:
        raise ParseError(f"{source_filename}: missing or malformed front matter block")
    fm: dict[str, str] = {}
    for line_no, line in enumerate(m.group("fm").splitlines(), start=2):
        if not line.strip():
            continue
        kv = _KV.match(line)
        if not kv:
            raise ParseError(f"{source_filename}:{line_no}: unparseable front matter line")
        fm[kv.group("key").lower()] = kv.group("value").strip().strip('"').strip("'")
    body = m.group("body").strip()
    if not body:
        raise ParseError(f"{source_filename}: empty body")
    digest = hashlib.sha256(normalised.encode("utf-8")).hexdigest()
    return ParsedDocument(source_filename, fm, body, digest)


def parse_file(path: Path) -> ParsedDocument:
    return parse_markdown(path.read_text(encoding="utf-8"), path.name)
