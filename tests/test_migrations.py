"""Alembic migrations are the schema source of truth and must match the ORM models."""
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import inspect, text

from app.database.connection import init_db
from app.database.models import Base


def _diff(engine):
    with engine.connect() as conn:
        mc = MigrationContext.configure(conn, opts={"compare_type": True})
        return compare_metadata(mc, Base.metadata)


def test_migrated_schema_matches_models(engine):
    # `engine` fixture: empty database migrated to head by init_db
    with engine.connect() as c:
        assert c.execute(text("SELECT version_num FROM alembic_version")).scalar() == "0002"
    assert _diff(engine) == []


def test_init_db_is_idempotent(engine):
    init_db(engine)
    init_db(engine)
    assert _diff(engine) == []


def test_legacy_create_all_database_is_stamped_and_upgraded_without_data_loss(engine):
    # Simulate a pre-Alembic database: create_all() schema without requester_hash.
    Base.metadata.drop_all(engine)
    with engine.begin() as c:
        c.execute(text("DROP TABLE alembic_version"))
    Base.metadata.create_all(engine)
    with engine.begin() as c:
        c.execute(text("DROP INDEX ix_query_audit_requester_hash"))
        c.execute(text("ALTER TABLE query_audit DROP COLUMN requester_hash"))
        c.execute(text("INSERT INTO ingestion_runs (status, total_documents, accepted_documents, excluded_documents,"
                       " total_chunks, manifest, errors) VALUES ('ok', 1, 1, 0, 1, '{}', '[]')"))

    init_db(engine)

    cols = {c["name"] for c in inspect(engine).get_columns("query_audit")}
    assert "requester_hash" in cols
    with engine.connect() as c:
        assert c.execute(text("SELECT count(*) FROM ingestion_runs")).scalar() == 1
        assert c.execute(text("SELECT version_num FROM alembic_version")).scalar() == "0002"
    assert _diff(engine) == []
