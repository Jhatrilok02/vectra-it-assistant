"""API-level security behaviour (pipeline replaced by a stub; no network)."""
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app import dependencies
from app.config import get_settings
from app.main import app
from app.pipeline import Trace
from app.schemas.response import AnswerResponse
from app.security.rate_limiter import RateLimiter


class StubPipeline:
    def __init__(self):
        self.questions = []
        self.requesters = []

    def answer_with_trace(self, question, request_id=None):
        from app.security.authentication import current_requester

        self.questions.append(question)
        self.requesters.append(current_requester.get())
        return AnswerResponse(answer="ok", citations=["KB-001"], abstained=False), Trace(request_id=request_id or "x")


@pytest.fixture
def client(monkeypatch):
    stub = StubPipeline()
    app.dependency_overrides[dependencies.get_rag_pipeline] = lambda: stub
    dependencies.get_rate_limiter.cache_clear()
    with TestClient(app) as c:
        c.stub = stub
        yield c
    app.dependency_overrides.clear()
    dependencies.get_rate_limiter.cache_clear()


def test_ask_contract_and_request_id(client):
    r = client.post("/ask", json={"question": "How do I reset my password?"}, headers={"X-Request-ID": "abcdef12-test"})
    assert r.status_code == 200
    assert r.json() == {"answer": "ok", "citations": ["KB-001"], "abstained": False}
    assert r.headers["X-Request-ID"] == "abcdef12-test"


def test_invalid_requests_get_consistent_errors_without_echoing_input(client):
    r = client.post("/ask", json={"question": ""})
    assert r.status_code == 422 and r.json()["error"] == "invalid_request"
    r = client.post("/ask", json={"question": "anand@x.example", "extra": 1})
    assert r.status_code == 422 and "anand@x.example" not in r.text
    r = client.post("/ask", json={"question": "x" * 5000})
    assert r.status_code in (413, 422)
    r = client.post("/ask", content=b"x" * 20000, headers={"content-type": "application/json"})
    assert r.status_code == 413
    assert not client.stub.questions


def test_rate_limit(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "rate_limit_per_minute", 3)
    dependencies.get_rate_limiter.cache_clear()
    codes = [client.post("/ask", json={"question": "vpn?"}).status_code for _ in range(5)]
    assert codes == [200, 200, 200, 429, 429]


def test_rate_limiter_window_expires():
    rl = RateLimiter(limit=1, window_s=60)
    assert rl.allow("a", now=0)[0] and not rl.allow("a", now=1)[0] and rl.allow("a", now=61)[0]


def test_admin_endpoints_fail_closed_without_token(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "admin_api_token", None)
    assert client.post("/ingest").status_code == 403
    assert client.post("/evaluate", json={}).status_code == 403


def test_admin_endpoints_reject_wrong_token(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "admin_api_token", SecretStr("correct-horse"))
    assert client.post("/ingest", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.post("/ingest").status_code == 401


def test_health_is_public(client):
    assert client.get("/health").json() == {"status": "ok"}


def test_unhandled_errors_do_not_leak_details(monkeypatch):
    class Boom:
        def answer_with_trace(self, *a, **k):
            raise RuntimeError("password=supersecret at /srv/app/db.py line 42")

    app.dependency_overrides[dependencies.get_rag_pipeline] = lambda: Boom()
    dependencies.get_rate_limiter.cache_clear()
    try:
        with TestClient(app, raise_server_exceptions=False) as c:
            r = c.post("/ask", json={"question": "vpn?"})
        assert r.status_code == 500 and "supersecret" not in r.text and "Traceback" not in r.text
        assert r.json()["error"] == "internal_error"
    finally:
        app.dependency_overrides.clear()


def test_llm_has_no_tools():
    """Tool isolation: the chat call never passes tools/functions."""
    import inspect

    from app.generation import answer_generator

    src = inspect.getsource(answer_generator.OpenAIAnswerGenerator.generate)
    assert "tools=" not in src and "functions=" not in src


# ---- SSO (OIDC), admin role, per-employee limits, proxies, body limit, production guard ----
import time as _time  # noqa: E402

import jwt as pyjwt  # noqa: E402
from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: E402

from app.security import authentication  # noqa: E402

_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_PUB = _KEY.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
_OTHER = rsa.generate_private_key(public_exponent=65537, key_size=2048)
ISS, AUD = "https://login.example/tenant/v2.0", "api://vectra-it-assistant"


def token(sub="emp-001", roles=(), key=_KEY, iss=ISS, aud=AUD, exp_in=600, **extra):
    now = int(_time.time())
    claims = {"iss": iss, "aud": aud, "sub": sub, "oid": sub, "iat": now, "nbf": now, "exp": now + exp_in,
              "roles": list(roles), **extra}
    return pyjwt.encode(claims, key, algorithm="RS256")


@pytest.fixture
def oidc(monkeypatch):
    s = get_settings()
    for k, v in {"auth_mode": "oidc", "oidc_issuer": ISS, "oidc_audience": AUD, "oidc_public_key_pem": _PUB,
                 "oidc_jwks_url": None, "admin_api_token": None}.items():
        monkeypatch.setattr(s, k, v)
    authentication.get_verifier.cache_clear()
    yield
    authentication.get_verifier.cache_clear()


def test_sso_required_and_verified(client, oidc):
    q = {"question": "How do I reset my password?"}
    assert client.post("/ask", json=q).status_code == 401
    assert client.post("/ask", json=q).headers["www-authenticate"] == "Bearer"
    assert client.post("/ask", json=q, headers={"Authorization": f"Bearer {token()}"}).status_code == 200
    for bad in (token(key=_OTHER), token(exp_in=-120), token(aud="api://other"), token(iss="https://evil"), "not.a.jwt"):
        r = client.post("/ask", json=q, headers={"Authorization": f"Bearer {bad}"})
        assert r.status_code == 401, bad
    unsigned = pyjwt.encode({"iss": ISS, "aud": AUD, "sub": "x", "exp": int(_time.time()) + 60}, None, algorithm="none")
    assert client.post("/ask", json=q, headers={"Authorization": f"Bearer {unsigned}"}).status_code == 401


def test_rate_limit_is_per_employee(client, oidc, monkeypatch):
    monkeypatch.setattr(get_settings(), "rate_limit_per_minute", 2)
    dependencies.get_rate_limiter.cache_clear()
    a, b = {"Authorization": f"Bearer {token('alice')}"}, {"Authorization": f"Bearer {token('bob')}"}
    q = {"question": "vpn?"}
    assert [client.post("/ask", json=q, headers=a).status_code for _ in range(3)] == [200, 200, 429]
    assert client.post("/ask", json=q, headers=b).status_code == 200  # bob is not throttled by alice


def test_admin_requires_role(client, oidc):
    assert client.get("/status", headers={"Authorization": f"Bearer {token()}"}).status_code == 403
    r = client.get("/status", headers={"Authorization": f"Bearer {token(roles=['it-kb-admin'])}"})
    assert r.status_code == 200 and r.json()["auth_mode"] == "oidc"


def test_ready_reveals_nothing(client):
    r = client.get("/ready")
    assert set(r.json()) <= {"status", "error", "message", "request_id"}
    assert "openai" not in r.text and "checks" not in r.text


def test_forwarded_for_only_trusted_from_known_proxies():
    from starlette.requests import Request as SRequest

    def req(peer, xff):
        return SRequest({"type": "http", "client": (peer, 1234),
                         "headers": [(b"x-forwarded-for", xff.encode())] if xff else []})

    proxies = ["10.0.0.0/8"]
    assert authentication.client_ip(req("203.0.113.9", "1.2.3.4"), proxies) == "203.0.113.9"  # spoof ignored
    assert authentication.client_ip(req("10.0.0.5", "198.51.100.7, 10.0.0.4"), proxies) == "198.51.100.7"
    assert authentication.client_ip(req("10.0.0.5", "6.6.6.6, 198.51.100.7"), proxies) == "198.51.100.7"
    assert authentication.client_ip(req("10.0.0.5", "1.2.3.4"), []) == "10.0.0.5"


def test_chunked_upload_without_content_length_is_capped(client):
    def gen():
        for _ in range(40):
            yield b"x" * 1024

    r = client.post("/ask", content=gen(), headers={"content-type": "application/json"})
    assert r.status_code == 413 and r.json()["error"] == "payload_too_large" and r.headers["x-request-id"]
    assert not client.stub.questions
    # a normal small chunked body still works
    r = client.post("/ask", content=(c for c in [b'{"question": ', b'"vpn?"}']), headers={"content-type": "application/json"})
    assert r.status_code == 200


def test_production_guard_lists_unsafe_settings():
    from app.config import Settings, production_config_errors

    errs = production_config_errors(Settings(environment="production", auth_mode="none", admin_api_token="x",
                                             rate_limit_backend="memory", openai_api_key="sk-test"))
    assert len(errs) == 4 and any("AUTH_MODE" in e for e in errs) and any("ADMIN_API_TOKEN" in e for e in errs)
    assert any("AUDIT_HMAC_KEY" in e for e in errs)
    ok = Settings(environment="production", auth_mode="oidc", admin_api_token="", rate_limit_backend="redis",
                  redis_url="redis://r:6379/0", openai_api_key="sk-test", audit_hmac_key="x" * 32)
    assert production_config_errors(ok) == []
    no_url = ok.model_copy(update={"redis_url": None})
    assert any("REDIS_URL" in e for e in production_config_errors(no_url))


def test_production_refuses_to_start_with_unsafe_config():
    import os
    import subprocess
    import sys

    env = {**os.environ, "ENVIRONMENT": "production", "AUTH_MODE": "none"}
    r = subprocess.run([sys.executable, "-c", "import app.main"], env=env, capture_output=True, text=True,
                       cwd=str(__import__("app.config").config.PROJECT_ROOT))
    assert r.returncode != 0 and "Refusing to start in production" in r.stderr


def test_audit_requester_is_hmac_pseudonym_only_with_sso_and_key(client, oidc, monkeypatch):
    import hashlib
    import hmac

    h = {"Authorization": f"Bearer {token('emp-4711')}"}
    q = {"question": "vpn?"}
    monkeypatch.setattr(get_settings(), "audit_hmac_key", None)
    client.post("/ask", json=q, headers=h)
    monkeypatch.setattr(get_settings(), "audit_hmac_key", SecretStr("k" * 32))
    client.post("/ask", json=q, headers=h)
    expected = hmac.new(b"k" * 32, b"emp-4711", hashlib.sha256).hexdigest()
    assert client.stub.requesters == [None, expected]
    assert "emp-4711" not in expected


def test_audit_requester_not_stored_for_anonymous(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "audit_hmac_key", SecretStr("k" * 32))
    client.post("/ask", json={"question": "vpn?"})
    assert client.stub.requesters == [None]
