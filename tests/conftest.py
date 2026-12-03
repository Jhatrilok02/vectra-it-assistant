"""Shared fixtures.

Test doubles (never used by the application):
- HashEmbedder: deterministic bag-of-words hashing embedder, so DB/retrieval tests run
  without network access. Similarities are lexical, not semantic.
- ScriptedGenerator: returns pre-set LLMAnswer objects and records calls.
"""
from __future__ import annotations

import hashlib
import math
import os
import re
import shutil
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text

from app.config import PROJECT_ROOT, Settings, get_settings
from app.generation.answer_generator import LLMAnswer


class HashEmbedder:
    model = "test-hash"

    def __init__(self, dim: int):
        self.dim = dim
        self.calls: list[dict] = []

    def _vec(self, text: str) -> list[float]:
        v = [0.0] * self.dim
        for tok in re.findall(r"[a-z0-9]+(?:-[a-z0-9]+)*", text.lower()):
            h = int(hashlib.md5(tok.encode()).hexdigest(), 16)
            v[h % self.dim] += 1.0
        n = math.sqrt(sum(x * x for x in v)) or 1.0
        return [x / n for x in v]

    def embed_documents(self, texts):
        return [self._vec(t) for t in texts]

    def embed_query(self, text, timeout=None, max_retries=None):
        self.calls.append({"timeout": timeout, "max_retries": max_retries})
        return self._vec(text)


class ScriptedGenerator:
    def __init__(self, answers: list[LLMAnswer]):
        self.answers = list(answers)
        self.calls: list[dict] = []

    def generate(self, question, evidence, feedback=None, timeout=None, max_retries=None):
        self.calls.append({"question": question, "evidence": [c.doc_id for c in evidence], "feedback": feedback,
                           "timeout": timeout, "max_retries": max_retries})
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]


@pytest.fixture(scope="session")
def settings() -> Settings:
    return get_settings()


@pytest.fixture(scope="session")
def test_db_url(settings) -> str:
    return os.environ.get("TEST_DATABASE_URL") or settings.database_url.rsplit("/", 1)[0] + "/vectra_test"


@pytest.fixture
def engine(test_db_url):
    from app.database.connection import init_db
    from app.database.models import Base

    eng = create_engine(test_db_url, pool_pre_ping=True)
    try:
        with eng.connect() as c:
            c.execute(text("SELECT 1"))
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"test database not reachable: {type(exc).__name__}")
    with eng.begin() as c:
        c.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
    Base.metadata.drop_all(eng)
    with eng.begin() as c:
        c.execute(text("DROP TABLE IF EXISTS alembic_version"))
    init_db(eng)
    yield eng
    eng.dispose()


@pytest.fixture
def embedder(settings):
    return HashEmbedder(settings.embedding_dim)


@pytest.fixture
def kb_copy(tmp_path) -> Path:
    dst = tmp_path / "kb"
    shutil.copytree(PROJECT_ROOT / "data" / "kb", dst)
    return dst


@pytest.fixture
def ingested(engine, embedder, kb_copy, settings):
    from app.ingestion.loader import run_ingestion

    manifest = run_ingestion(embedder, engine, kb_dir=kb_copy, settings=settings)
    return manifest


def has_openai_key() -> bool:
    s = get_settings()
    return bool(s.openai_api_key and s.openai_api_key.get_secret_value())
