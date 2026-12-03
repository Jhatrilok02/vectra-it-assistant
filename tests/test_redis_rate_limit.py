"""RedisRateLimiter against a real Redis (docker compose up -d redis; port 6380).
Skipped when Redis is not reachable. Override with TEST_REDIS_URL."""
import os
import uuid

import pytest

from app.security.rate_limiter import RedisRateLimiter

URL = os.environ.get("TEST_REDIS_URL", "redis://localhost:6380/15")


@pytest.fixture
def redis_url():
    import redis

    try:
        redis.Redis.from_url(URL, socket_connect_timeout=0.5).ping()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"redis not reachable: {type(exc).__name__}")
    return URL


def test_limit_is_shared_across_replicas(redis_url):
    prefix = f"test:{uuid.uuid4().hex}"
    a = RedisRateLimiter(redis_url, limit=3, window_s=60, prefix=prefix)
    b = RedisRateLimiter(redis_url, limit=3, window_s=60, prefix=prefix)  # a second API replica
    now = 999_980.0  # 999_960 = 60 * 16_666, so 20 s into a window
    results = [a.allow("emp:alice", now)[0], b.allow("emp:alice", now)[0], a.allow("emp:alice", now)[0],
               b.allow("emp:alice", now)[0]]
    assert results == [True, True, True, False]
    allowed, retry_after = a.allow("emp:alice", now)
    assert not allowed and retry_after == pytest.approx(40.0)
    assert b.allow("emp:bob", now)[0]                  # other employees unaffected
    assert a.allow("emp:alice", now + 60)[0]           # next window


def test_keys_expire(redis_url):
    import redis

    prefix = f"test:{uuid.uuid4().hex}"
    RedisRateLimiter(redis_url, limit=5, window_s=60, prefix=prefix).allow("emp:x", 1_000_000.0)
    ttl = redis.Redis.from_url(redis_url).ttl(f"{prefix}:emp:x:{1_000_000 // 60}")
    assert 0 < ttl <= 120


def test_unreachable_redis_falls_back_to_local_limits():
    rl = RedisRateLimiter("redis://127.0.0.1:1/0", limit=2, window_s=60)
    assert [rl.allow("k")[0] for _ in range(3)] == [True, True, False]


def test_api_enforces_limit_through_redis(redis_url, monkeypatch):
    import redis
    from fastapi.testclient import TestClient

    from app import dependencies
    from app.config import get_settings
    from app.main import app
    from app.schemas.response import AnswerResponse

    class Stub:
        def answer_with_trace(self, question, request_id=None):
            from app.pipeline import Trace

            return AnswerResponse(answer="ok", citations=["KB-001"], abstained=False), Trace(request_id="x")

    redis.Redis.from_url(redis_url).flushdb()  # db 15 is test-only
    s = get_settings()
    monkeypatch.setattr(s, "rate_limit_backend", "redis")
    monkeypatch.setattr(s, "redis_url", redis_url)
    monkeypatch.setattr(s, "rate_limit_per_minute", 2)
    dependencies.get_rate_limiter.cache_clear()
    app.dependency_overrides[dependencies.get_rag_pipeline] = lambda: Stub()
    try:
        with TestClient(app) as c:
            codes = [c.post("/ask", json={"question": "vpn?"}).status_code for _ in range(3)]
        assert codes == [200, 200, 429]
        assert any(k.startswith(b"vectra:rl:ip:") for k in redis.Redis.from_url(redis_url).keys())
    finally:
        app.dependency_overrides.clear()
        dependencies.get_rate_limiter.cache_clear()
