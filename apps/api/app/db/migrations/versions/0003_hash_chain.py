"""Hash-chained audit log and signed Agent-BOM records.

Entries written before this are chained as they stand now: that protects them from here on, but
says nothing about what happened to them earlier.

Revision ID: 0003
Revises: 0002
Create Date: 2027-01-01
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

from app.core.chain import GENESIS, digest
from app.db.migrations import triggers

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

Doc = sa.JSON().with_variant(JSONB(), "postgresql")
Seq = sa.BigInteger().with_variant(sa.Integer, "sqlite")
audit = sa.table(
    "audit_entries",
    sa.column("seq"),
    sa.column("prev_hash"),
    sa.column("entry_hash"),
    sa.column("doc", Doc),
)


def _postgres() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def _rewrite(change) -> None:
    """Change every audit row. Only a migration may: the trigger is off just for this."""
    bind = op.get_bind()
    if _postgres():
        op.execute("DROP TRIGGER audit_entries_append_only ON audit_entries")
    else:
        op.execute("DROP TRIGGER audit_entries_no_update")
    for seq, doc in bind.execute(sa.select(audit.c.seq, audit.c.doc).order_by(audit.c.seq)).all():
        bind.execute(audit.update().where(audit.c.seq == seq).values(**change(doc)))
    op.execute(triggers.POSTGRES_TRIGGER if _postgres() else triggers.SQLITE_NO_UPDATE)


def upgrade() -> None:
    op.add_column("audit_entries", sa.Column("prev_hash", sa.String(64), nullable=True))
    op.add_column("audit_entries", sa.Column("entry_hash", sa.String(64), nullable=True))
    head = GENESIS

    def link(doc):
        nonlocal head
        doc = {**doc, "prevHash": head}
        doc.pop("entryHash", None)
        prev, head = head, digest(doc)
        return {"doc": {**doc, "entryHash": head}, "prev_hash": prev, "entry_hash": head}

    _rewrite(link)
    if _postgres():
        # An API still running the old version can't add an unchained entry.
        op.alter_column("audit_entries", "prev_hash", nullable=False)
        op.alter_column("audit_entries", "entry_hash", nullable=False)
    # Two entries can't follow the same one, whatever the application does.
    op.create_index("uq_audit_entries_prev_hash", "audit_entries", ["prev_hash"], unique=True)

    op.create_table(
        "agent_boms",
        sa.Column("seq", Seq, primary_key=True, autoincrement=True),
        sa.Column("id", sa.String(64), nullable=False, unique=True),
        sa.Column("decision_id", sa.String(64), nullable=False),
        sa.Column("promotion_id", sa.String(64), nullable=False),
        sa.Column("prev_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("entry_hash", sa.String(64), nullable=False),
        sa.Column("doc", Doc, nullable=False),
    )
    op.create_index("ix_agent_boms_decision_id", "agent_boms", ["decision_id"])
    for statement in triggers.append_only("agent_boms", op.get_bind().dialect.name):
        op.execute(statement)


def downgrade() -> None:
    op.drop_table("agent_boms")
    op.drop_index("uq_audit_entries_prev_hash", "audit_entries")
    _rewrite(
        lambda doc: {"doc": {k: v for k, v in doc.items() if k not in ("prevHash", "entryHash")}}
    )
    op.drop_column("audit_entries", "entry_hash")
    op.drop_column("audit_entries", "prev_hash")
