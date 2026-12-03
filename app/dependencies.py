from __future__ import annotations

from functools import lru_cache

from fastapi import Depends, HTTPException, Request

from app.config import get_settings
from app.pipeline import RAGPipeline, get_pipeline
from app.security.authentication import Principal, client_ip, get_principal
from app.security.rate_limiter import RateLimiter, RedisRateLimiter


def get_rag_pipeline() -> RAGPipeline:
    try:
        return get_pipeline()
    except RuntimeError as exc:  # e.g. missing API key
        raise HTTPException(503, "Assistant is not configured.") from exc


@lru_cache
def get_rate_limiter() -> RateLimiter | RedisRateLimiter:
    s = get_settings()
    if s.rate_limit_backend == "redis":
        if not s.redis_url:
            raise RuntimeError("RATE_LIMIT_BACKEND=redis needs REDIS_URL")
        return RedisRateLimiter(s.redis_url, s.rate_limit_per_minute)
    return RateLimiter(s.rate_limit_per_minute)


def rate_limit_key(request: Request, principal: Principal) -> str:
    """Per employee when signed in; otherwise per client IP (proxy-aware)."""
    if principal.method == "oidc":
        return f"emp:{principal.subject}"
    return f"ip:{client_ip(request, get_settings().trusted_proxies)}"


def rate_limit(request: Request, principal: Principal = Depends(get_principal)) -> Principal:
    allowed, retry_after = get_rate_limiter().allow(rate_limit_key(request, principal))
    if not allowed:
        raise HTTPException(429, "Too many requests. Please wait a moment.", headers={"Retry-After": str(int(retry_after) + 1)})
    return principal
