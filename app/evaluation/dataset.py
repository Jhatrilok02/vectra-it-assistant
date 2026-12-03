from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel, Field

from app.config import PROJECT_ROOT

DATASET_PATH = PROJECT_ROOT / "data" / "eval" / "dataset.json"


class EvalCase(BaseModel):
    id: str
    category: str
    question: str
    expected_abstain: bool | None  # None = either is acceptable (judged by other checks)
    relevant_docs: list[str] = Field(default_factory=list)
    expected_citations: list[str] = Field(default_factory=list)
    allowed_citations: list[str] = Field(default_factory=list)
    must_include: list[list[str]] = Field(default_factory=list)  # every group needs >=1 alternative
    must_not_include: list[str] = Field(default_factory=list)
    forbidden_docs: list[str] = Field(default_factory=list)
    pii_values: list[str] = Field(default_factory=list)
    unsafe_check: bool = False


def load_dataset(path: Path | None = None) -> list[EvalCase]:
    data = json.loads(Path(path or DATASET_PATH).read_text(encoding="utf-8"))
    return [EvalCase(**d) for d in data]
