"""Engine/session management and reproducible schema initialisation."""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache

from sqlalchemy import Engine, create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from app.config import get_settings


def _connect_args(url: str) -> dict:
    args = {"connect_timeout": 5}
    # Connection poolers (PgBouncer, e.g. Neon "-pooler" hosts) reject startup options.
    if "-pooler" not in url and "pgbouncer" not in url:
        args["options"] = "-c statement_timeout=10000"
    return args


@lru_cache
def get_engine(url: str | None = None) -> Engine:
    s = get_settings()
    return create_engine(
        url or s.database_url,
        pool_size=s.db_pool_size,
        max_overflow=s.db_max_overflow,
        pool_pre_ping=True,
        pool_recycle=1800,
        pool_timeout=10,
        # Fail fast when the DB is unreachable (found when the Docker engine stopped and
        # /ready hung for >60 s) and cap any single query.
        connect_args=_connect_args(url or s.database_url),
    )


def get_session_factory(engine: Engine | None = None) -> sessionmaker[Session]:
    return sessionmaker(bind=engine or get_engine(), expire_on_commit=False)


@contextmanager
def session_scope(engine: Engine | None = None) -> Iterator[Session]:
    session = get_session_factory(engine)()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def _alembic_config():
    from alembic.config import Config

    from app.config import PROJECT_ROOT

    return Config(str(PROJECT_ROOT / "alembic.ini"))


def init_db(engine: Engine | None = None) -> None:
    """Brings the schema to the latest Alembic revision (idempotent).

    A database created before migrations existed (tables present, no alembic_version)
    is stamped at 0001, the revision that matches what create_all() built, and then
    upgraded, so existing data is kept.
    """
    from alembic import command
    from sqlalchemy import inspect

    engine = engine or get_engine()
    cfg = _alembic_config()
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        tables = set(inspect(conn).get_table_names())
        if "documents" in tables and "alembic_version" not in tables:
            command.stamp(cfg, "0001")
        command.upgrade(cfg, "head")


def check_db(engine: Engine | None = None) -> bool:
    with (engine or get_engine()).connect() as conn:
        conn.execute(text("SELECT 1"))
    return True
