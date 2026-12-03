"""LLM call. The model gets no tools: it can only return JSON text.

Structured Outputs (json_schema, strict) constrains the shape; Pydantic re-validates it.
"""
from __future__ import annotations

import json
from typing import Protocol

from pydantic import BaseModel, Field, ValidationError

from app.config import Settings, get_settings
from app.generation.prompts import RESPONSE_JSON_SCHEMA, SYSTEM_PROMPT, build_user_message
from app.retrieval.vector_store import Candidate


class LLMCitation(BaseModel):
    doc_id: str = Field(max_length=16)
    supporting_quote: str = Field(max_length=1000)


class LLMAnswer(BaseModel):
    abstained: bool
    answer: str = Field(max_length=4000)
    citations: list[LLMCitation] = Field(default_factory=list, max_length=10)


class GenerationError(RuntimeError):
    pass


class AnswerGenerator(Protocol):
    def generate(
        self, question: str, evidence: list[Candidate], feedback: str | None = None,
        timeout: float | None = None, max_retries: int | None = None,
    ) -> LLMAnswer: ...


class OpenAIAnswerGenerator:
    def __init__(self, settings: Settings | None = None):
        from openai import OpenAI

        self.s = settings or get_settings()
        if not self.s.openai_api_key:
            raise RuntimeError("OPENAI_API_KEY is not configured")
        self._client = OpenAI(
            api_key=self.s.openai_api_key.get_secret_value(),
            timeout=self.s.openai_timeout_s,
            max_retries=self.s.openai_max_retries,
        )

    def generate(
        self, question: str, evidence: list[Candidate], feedback: str | None = None,
        timeout: float | None = None, max_retries: int | None = None,
    ) -> LLMAnswer:
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": build_user_message(question, evidence)},
        ]
        if feedback:
            messages.append({"role": "system", "content": f"Your previous answer was rejected by validation: {feedback} "
                             "Answer again following the rules, or abstain."})
        client = self._client
        if timeout is not None or max_retries is not None:
            client = client.with_options(
                **({"timeout": timeout} if timeout is not None else {}),
                **({"max_retries": max_retries} if max_retries is not None else {}),
            )
        resp = client.chat.completions.create(
            model=self.s.chat_model,
            messages=messages,
            temperature=self.s.llm_temperature,
            max_tokens=self.s.llm_max_output_tokens,
            response_format={"type": "json_schema", "json_schema": RESPONSE_JSON_SCHEMA},
        )
        choice = resp.choices[0]
        if getattr(choice.message, "refusal", None):
            return LLMAnswer(abstained=True, answer="", citations=[])
        try:
            return LLMAnswer.model_validate(json.loads(choice.message.content or ""))
        except (json.JSONDecodeError, ValidationError) as exc:
            raise GenerationError(f"model output failed schema validation: {exc}") from exc
