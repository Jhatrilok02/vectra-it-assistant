from __future__ import annotations

import re

from pydantic import BaseModel, Field, field_validator


class AnswerResponse(BaseModel):
    """The public contract of answer(question). Do not add fields here."""

    answer: str
    citations: list[str] = Field(default_factory=list)
    abstained: bool

    @field_validator("citations")
    @classmethod
    def _doc_ids(cls, v: list[str]) -> list[str]:
        for d in v:
            if not re.fullmatch(r"KB-\d{3}", d):
                raise ValueError(f"invalid citation id {d!r}")
        return v


class ErrorResponse(BaseModel):
    error: str
    message: str
    request_id: str | None = None
