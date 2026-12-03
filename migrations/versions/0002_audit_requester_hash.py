"""query_audit.requester_hash: HMAC-SHA256 of the SSO employee id (pseudonymous).

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-03
"""
import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("query_audit", sa.Column("requester_hash", sa.String(64), nullable=True))
    op.create_index("ix_query_audit_requester_hash", "query_audit", ["requester_hash"])


def downgrade() -> None:
    op.drop_index("ix_query_audit_requester_hash", table_name="query_audit")
    op.drop_column("query_audit", "requester_hash")
