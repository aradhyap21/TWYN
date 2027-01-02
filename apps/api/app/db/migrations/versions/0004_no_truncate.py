"""Refuse TRUNCATE on the audit log and the Agent-BOMs.

Revision ID: 0004
Revises: 0003
"""

from alembic import op

from app.db.migrations import triggers

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def _postgres() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def upgrade() -> None:
    if _postgres():  # SQLite has no TRUNCATE
        for statement in triggers.NO_TRUNCATE.values():
            op.execute(statement)


def downgrade() -> None:
    if _postgres():
        for table in triggers.NO_TRUNCATE:
            op.execute(f"DROP TRIGGER {table}_no_truncate ON {table}")
