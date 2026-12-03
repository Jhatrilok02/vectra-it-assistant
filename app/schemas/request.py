from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from app.config import get_settings


class AskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question: str = Field(min_length=1, max_length=get_settings().max_question_chars)


class EvaluateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    include_llm: bool = True
