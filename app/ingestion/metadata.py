"""Metadata extraction and validation for KB articles."""
from __future__ import annotations

import re
from datetime import date

from pydantic import BaseModel, ValidationError, field_validator

from app.ingestion.parser import ParsedDocument

_NULLISH = {"", "none", "null", "n/a", "-"}


class MetadataError(ValueError):
    pass


class DocumentMetadata(BaseModel):
    doc_id: str
    title: str
    status: str
    effective_date: date | None = None
    owner: str | None = None
    superseded_by: str | None = None
    supersedes: str | None = None
    version: int | None = None

    @field_validator("doc_id", "superseded_by", "supersedes", mode="before")
    @classmethod
    def _doc_ref(cls, v):
        if v is None or str(v).strip().lower() in _NULLISH:
            return None
        v = str(v).strip().upper()
        if not re.fullmatch(r"KB-\d{3}", v):
            raise ValueError(f"invalid KB reference {v!r}")
        return v

    @field_validator("status", mode="before")
    @classmethod
    def _status(cls, v):
        return str(v).strip().lower()

    @field_validator("owner", mode="before")
    @classmethod
    def _owner(cls, v):
        if v is None or str(v).strip().lower() in _NULLISH:
            return None
        return str(v).strip()


def extract_metadata(doc: ParsedDocument) -> DocumentMetadata:
    fm = doc.front_matter
    missing = [k for k in ("doc_id", "title", "status") if not fm.get(k)]
    if missing:
        raise MetadataError(f"{doc.source_filename}: missing required metadata {missing}")
    try:
        return DocumentMetadata(**{k: v for k, v in fm.items() if k in DocumentMetadata.model_fields})
    except ValidationError as exc:
        raise MetadataError(f"{doc.source_filename}: {exc.errors()[0]['msg']}") from exc
