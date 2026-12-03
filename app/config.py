"""Environment-driven configuration.

Every tunable (models, dimensions, retrieval limits, thresholds, security limits)
comes from environment variables or `.env`. Nothing secret is hardcoded.
"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env", env_file_encoding="utf-8", extra="ignore"
    )

    # --- OpenAI -----------------------------------------------------------
    openai_api_key: SecretStr | None = None
    chat_model: str = "gpt-4o-mini"
    embedding_model: str = "text-embedding-3-small"
    embedding_dim: int = 1536
    openai_timeout_s: float = 20.0
    openai_max_retries: int = 2  # SDK retries with exponential backoff
    llm_temperature: float = 0.0
    llm_max_output_tokens: int = 600

    # --- Database ---------------------------------------------------------
    database_url: str = "postgresql+psycopg://vectra:vectra@localhost:5433/vectra"
    db_pool_size: int = 5
    db_max_overflow: int = 10

    # --- Knowledge base / ingestion ----------------------------------------
    kb_dir: Path = PROJECT_ROOT / "data" / "kb"
    approved_statuses: list[str] = ["current"]
    chunk_max_chars: int = 1800
    chunk_overlap_chars: int = 0  # articles are short; overlap only for oversized sections

    # --- Retrieval --------------------------------------------------------
    vector_top_k: int = 8
    keyword_top_k: int = 8
    rrf_k: int = 60
    rerank_enabled: bool = True
    final_top_k: int = 4
    # Calibrated on the evaluation set (see reports/calibration.md). Not "optimal".
    min_similarity: float = 0.31
    # Candidates this far below the best similarity are dropped (unless an exact identifier hit).
    relative_similarity_margin: float = 0.15
    definition_expansion: bool = True
    # Output check: share of an answer sentence's content words that must occur in the
    # evidence. Calibrated: real answers >= 0.60, invented sentences mostly <= 0.43.
    sentence_min_support: float = 0.5

    # --- Guardrails / security --------------------------------------------
    # PII: Presidio/spaCy NER for names (regex recognisers always run).
    pii_ner_enabled: bool = True
    pii_ner_model: str = "en_core_web_sm"
    pii_ner_min_score: float = 0.5
    max_question_chars: int = 1000
    max_request_bytes: int = 8192
    rate_limit_per_minute: int = 30
    # One time budget per /ask request; every OpenAI call gets at most what is left.
    request_timeout_s: float = 30.0
    min_stage_budget_s: float = 1.0
    # Circuit breaker for OpenAI: open after N consecutive failures, retry after reset.
    circuit_failure_threshold: int = 5
    circuit_reset_s: float = 30.0
    admin_api_token: SecretStr | None = None
    log_level: str = "INFO"
    # Timezone for effective_date checks (articles become effective at local midnight).
    timezone: str = "Asia/Kolkata"
    # HMAC key for pseudonymous requester ids in query_audit. Unset = requester not stored.
    # (A plain hash of a low-entropy employee id could be reversed by enumeration.)
    audit_hmac_key: SecretStr | None = None

    # --- Deployment / identity ---------------------------------------------
    environment: str = "development"  # "production" disables /docs and refuses AUTH_MODE=none
    auth_mode: str = "none"           # none | oidc
    oidc_issuer: str | None = None
    oidc_audience: str | None = None
    oidc_jwks_url: str | None = None          # e.g. https://login.microsoftonline.com/<tenant>/discovery/v2.0/keys
    oidc_public_key_pem: str | None = None    # alternative to JWKS (static key, used in tests)
    oidc_algorithms: list[str] = ["RS256"]
    employee_id_claim: str = "oid"            # falls back to "sub"
    admin_role: str = "it-kb-admin"
    # Reverse proxies whose X-Forwarded-For is trusted (IPs or CIDRs). Empty = trust none.
    trusted_proxies: list[str] = []
    rate_limit_backend: str = "memory"        # memory | redis
    redis_url: str | None = None
    # Browser origins allowed to call the API (the hosted frontend), e.g.
    # ["https://vectra-assistant.vercel.app"]. Empty = no cross-origin access.
    allowed_origins: list[str] = []
    # Run ingestion in the background at startup (hosted demo with a fresh database).
    auto_ingest: bool = False

    @field_validator("database_url")
    @classmethod
    def _psycopg_driver(cls, v: str) -> str:
        """Hosted Postgres (Neon, Render) hands out postgres:// or postgresql:// URLs;
        SQLAlchemy needs the psycopg3 driver named explicitly."""
        for prefix in ("postgres://", "postgresql://"):
            if v.startswith(prefix):
                return "postgresql+psycopg://" + v[len(prefix):]
        return v

    abstain_message: str = Field(
        default=(
            "I couldn't find this information in the approved IT knowledge base. "
            "Please raise an IT support ticket for assistance."
        )
    )


def local_today(s: Settings | None = None, now=None):
    """Today's date in the business timezone (IST by default), not the DB server's UTC date.
    `now` (an aware datetime) is injectable for tests."""
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo

    tz = ZoneInfo((s or get_settings()).timezone)
    return (now or datetime.now(timezone.utc)).astimezone(tz).date()


def production_config_errors(s: Settings) -> list[str]:
    """Settings that are acceptable locally but unsafe for the 3,000-staff deployment."""
    errors = []
    if s.auth_mode != "oidc":
        errors.append("AUTH_MODE must be 'oidc' (SSO) in production")
    if s.admin_api_token and s.admin_api_token.get_secret_value():
        errors.append("ADMIN_API_TOKEN must be unset in production; use the SSO admin role")
    if s.rate_limit_backend != "redis":
        errors.append("RATE_LIMIT_BACKEND must be 'redis' in production (shared across workers/replicas)")
    elif not s.redis_url:
        errors.append("REDIS_URL is required with RATE_LIMIT_BACKEND=redis")
    key = s.audit_hmac_key.get_secret_value() if s.audit_hmac_key else ""
    if len(key) < 32:
        errors.append("AUDIT_HMAC_KEY (>= 32 random characters) is required so audits can be attributed")
    if not (s.openai_api_key and s.openai_api_key.get_secret_value()):
        errors.append("OPENAI_API_KEY is not configured")
    return errors


@lru_cache
def get_settings() -> Settings:
    return Settings()
