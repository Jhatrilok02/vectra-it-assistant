"""Hosted-demo support: CORS for the Vercel frontend, public article list, hosted DB URLs."""
import subprocess
import sys

from fastapi.testclient import TestClient

from app.config import PROJECT_ROOT, Settings
from app.database.connection import _connect_args


def test_hosted_postgres_urls_get_the_psycopg_driver():
    for raw in ("postgres://u:p@h/db?sslmode=require", "postgresql://u:p@h/db?sslmode=require"):
        assert Settings(database_url=raw).database_url == "postgresql+psycopg://u:p@h/db?sslmode=require"
    assert Settings(database_url="postgresql+psycopg://u:p@h/db").database_url == "postgresql+psycopg://u:p@h/db"


def test_pooler_hosts_skip_startup_options():
    assert "options" not in _connect_args("postgresql+psycopg://u:p@ep-x-pooler.neon.tech/db")
    assert "statement_timeout" in _connect_args("postgresql+psycopg://u:p@ep-x.neon.tech/db")["options"]


def test_articles_lists_governance_outcome_without_content(ingested, engine, monkeypatch):
    from app.api import routes
    from app.database import repositories
    from app.main import app

    real = repositories.index_summary
    monkeypatch.setattr(repositories, "index_summary", lambda engine_=None: real(engine))
    with TestClient(app) as c:
        rows = {r["doc_id"]: r for r in c.get("/articles").json()}
    assert rows["KB-007"]["served"] and rows["KB-007"]["title"]
    assert not rows["KB-002"]["served"] and rows["KB-002"]["exclusion_reason"]
    assert not rows["KB-099"]["served"]
    assert all(set(r) == {"doc_id", "title", "status", "served", "exclusion_reason"} for r in rows.values())
    assert routes  # imported for the route registration


_CORS_SCRIPT = r'''
from fastapi.testclient import TestClient
from app.main import app
c = TestClient(app)
ok = "https://vectra-demo.vercel.app"
pre = c.options("/ask", headers={"Origin": ok, "Access-Control-Request-Method": "POST",
                                 "Access-Control-Request-Headers": "content-type"})
assert pre.status_code == 200 and pre.headers["access-control-allow-origin"] == ok, pre.headers
bad = c.options("/ask", headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "POST"})
assert "access-control-allow-origin" not in bad.headers
big = c.post("/ask", content=b"x" * 20000, headers={"Origin": ok, "content-type": "application/json"})
assert big.status_code == 413 and big.headers["access-control-allow-origin"] == ok
assert "x-request-id" in big.headers["access-control-expose-headers"].lower()
print("CORS_OK")
'''


def test_cors_allows_only_configured_origin_and_covers_error_responses():
    # Middleware is configured at import time, so run with the setting in a fresh process.
    import os

    env = {**os.environ, "ALLOWED_ORIGINS": '["https://vectra-demo.vercel.app"]', "PII_NER_ENABLED": "false"}
    r = subprocess.run([sys.executable, "-c", _CORS_SCRIPT], env=env, capture_output=True, text=True,
                       cwd=str(PROJECT_ROOT), timeout=120)
    assert r.returncode == 0 and "CORS_OK" in r.stdout, r.stderr[-2000:]
