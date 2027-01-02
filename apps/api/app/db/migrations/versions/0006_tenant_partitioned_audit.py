"""Partition the audit log by tenant: one hash chain per cluster, and on Postgres one table
partition per hash bucket of tenants.

Before this, every audit write in every replica queued on one lock, to extend the one chain.
Now each cluster's entries form a chain of their own (``tenant`` = the cluster, ``""`` = the
global chain of users and policy), so writers for different clusters never wait on each other,
and a cluster's entries are read from one partition.

Existing entries keep their hashes: they become the start of the global chain, exactly as they
were written. Agent-BOMs and anchors that point at them stay valid.

Revision ID: 0006
Revises: 0005
"""

import sqlalchemy as sa
from alembic import op

from app.core.chain import GENESIS, digest
from app.db.migrations import triggers

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

PARTITIONS = 8
COLUMNS = "seq, tenant, id, entity_type, entity_id, timestamp, prev_hash, entry_hash, doc"


def _postgres() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def partition_names() -> list[str]:
    return [f"audit_entries_p{i}" for i in range(PARTITIONS)]


def upgrade() -> None:
    if not _postgres():
        # SQLite (tests and local trials): a column and per-tenant uniqueness, no partitions.
        op.add_column(
            "audit_entries",
            sa.Column("tenant", sa.String(128), nullable=False, server_default=""),
        )
        op.drop_index("uq_audit_entries_prev_hash", "audit_entries")
        op.create_index(
            "uq_audit_entries_tenant_prev_hash",
            "audit_entries",
            ["tenant", "prev_hash"],
            unique=True,
        )
        op.create_index(
            "uq_audit_entries_tenant_id", "audit_entries", ["tenant", "id"], unique=True
        )
        return

    # 1. The new, partitioned table, beside the old one.
    op.execute(
        """
        CREATE TABLE audit_entries_partitioned (
            seq BIGINT NOT NULL,
            tenant VARCHAR(128) NOT NULL DEFAULT '',
            id VARCHAR(64) NOT NULL,
            entity_type VARCHAR(32) NOT NULL,
            entity_id VARCHAR(128) NOT NULL,
            timestamp VARCHAR(40) NOT NULL,
            prev_hash VARCHAR(64) NOT NULL,
            entry_hash VARCHAR(64) NOT NULL,
            doc JSONB NOT NULL
        ) PARTITION BY HASH (tenant)
        """
    )
    for i, name in enumerate(partition_names()):
        op.execute(
            f"CREATE TABLE {name}_new PARTITION OF audit_entries_partitioned "
            f"FOR VALUES WITH (MODULUS {PARTITIONS}, REMAINDER {i})"
        )

    # 2. Every existing entry, unchanged, into the global chain. Nothing may write meanwhile.
    op.execute("LOCK TABLE audit_entries IN EXCLUSIVE MODE")
    op.execute(
        f"INSERT INTO audit_entries_partitioned ({COLUMNS}) "
        f"SELECT seq, '', id, entity_type, entity_id, timestamp, prev_hash, entry_hash, doc "
        f"FROM audit_entries ORDER BY seq"
    )

    # 3. Keep the sequence (seq keeps growing across the switch), drop the old table.
    op.execute("ALTER SEQUENCE audit_entries_seq_seq OWNED BY NONE")
    op.execute("DROP TABLE audit_entries")  # its triggers refuse UPDATE, DELETE, TRUNCATE; not DROP
    op.execute("ALTER TABLE audit_entries_partitioned RENAME TO audit_entries")
    for name in partition_names():
        op.execute(f"ALTER TABLE {name}_new RENAME TO {name}")
    op.execute(
        "ALTER TABLE audit_entries ALTER COLUMN seq SET DEFAULT nextval('audit_entries_seq_seq')"
    )
    op.execute("ALTER SEQUENCE audit_entries_seq_seq OWNED BY audit_entries.seq")

    # 4. Keys and indexes. Unique keys on a partitioned table must include the partition key.
    op.execute(
        "ALTER TABLE audit_entries ADD CONSTRAINT audit_entries_pkey PRIMARY KEY (tenant, seq)"
    )
    op.execute(
        "ALTER TABLE audit_entries ADD CONSTRAINT uq_audit_entries_tenant_id UNIQUE (tenant, id)"
    )
    op.execute(
        "ALTER TABLE audit_entries "
        "ADD CONSTRAINT uq_audit_entries_tenant_prev_hash UNIQUE (tenant, prev_hash)"
    )
    op.execute("CREATE INDEX ix_audit_entries_entity_type ON audit_entries (entity_type)")
    op.execute("CREATE INDEX ix_audit_entries_timestamp ON audit_entries (timestamp)")
    op.execute("CREATE INDEX ix_audit_entries_seq ON audit_entries (seq)")
    op.execute("CREATE INDEX ix_audit_entries_id ON audit_entries (id)")

    # 5. Still append-only: the row trigger is cloned to every partition; TRUNCATE is refused
    # on the parent and on each partition, since a partition can be truncated on its own.
    op.execute(triggers.POSTGRES_TRIGGER)
    op.execute(triggers.NO_TRUNCATE["audit_entries"])
    for statement in triggers.partition_no_truncate(partition_names()):
        op.execute(statement)


def _relink_as_one_chain(table: str) -> None:
    """Chain every entry again, in the order written, as the single chain 0003 made.

    Entries written before 0006 keep their hashes. Later ones get new hashes, so Agent-BOMs and
    anchors that point at them no longer match: take a backup before going back past 0006.
    """
    bind = op.get_bind()
    t = sa.table(
        table,
        sa.column("seq"),
        sa.column("prev_hash"),
        sa.column("entry_hash"),
        sa.column("doc", sa.JSON),
    )
    head = GENESIS
    for seq, doc in bind.execute(sa.select(t.c.seq, t.c.doc).order_by(t.c.seq)).all():
        doc = {k: v for k, v in doc.items() if k not in ("tenant", "entryHash")}
        doc["prevHash"] = head
        entry = digest(doc)
        bind.execute(
            t.update()
            .where(t.c.seq == seq)
            .values(doc={**doc, "entryHash": entry}, prev_hash=head, entry_hash=entry)
        )
        head = entry


def downgrade() -> None:
    if not _postgres():
        op.drop_index("uq_audit_entries_tenant_id", "audit_entries")
        op.drop_index("uq_audit_entries_tenant_prev_hash", "audit_entries")
        op.execute("DROP TRIGGER audit_entries_no_update")
        _relink_as_one_chain("audit_entries")
        op.execute(triggers.SQLITE_NO_UPDATE)
        op.create_index("uq_audit_entries_prev_hash", "audit_entries", ["prev_hash"], unique=True)
        op.drop_column("audit_entries", "tenant")
        return

    op.execute(
        """
        CREATE TABLE audit_entries_single (
            seq BIGINT NOT NULL,
            id VARCHAR(64) NOT NULL,
            entity_type VARCHAR(32) NOT NULL,
            entity_id VARCHAR(128) NOT NULL,
            timestamp VARCHAR(40) NOT NULL,
            doc JSONB NOT NULL,
            prev_hash VARCHAR(64) NOT NULL,
            entry_hash VARCHAR(64) NOT NULL
        )
        """
    )
    op.execute("LOCK TABLE audit_entries IN EXCLUSIVE MODE")
    op.execute(
        "INSERT INTO audit_entries_single "
        "SELECT seq, id, entity_type, entity_id, timestamp, doc, prev_hash, entry_hash "
        "FROM audit_entries ORDER BY seq"
    )
    _relink_as_one_chain("audit_entries_single")  # no triggers on it yet
    op.execute("ALTER SEQUENCE audit_entries_seq_seq OWNED BY NONE")
    op.execute("DROP TABLE audit_entries")  # and its partitions
    op.execute("ALTER TABLE audit_entries_single RENAME TO audit_entries")
    op.execute(
        "ALTER TABLE audit_entries ALTER COLUMN seq SET DEFAULT nextval('audit_entries_seq_seq')"
    )
    op.execute("ALTER SEQUENCE audit_entries_seq_seq OWNED BY audit_entries.seq")
    op.execute("ALTER TABLE audit_entries ADD CONSTRAINT audit_entries_pkey PRIMARY KEY (seq)")
    op.execute("ALTER TABLE audit_entries ADD CONSTRAINT audit_entries_id_key UNIQUE (id)")
    op.create_index("ix_audit_entries_entity_type", "audit_entries", ["entity_type"])
    op.create_index("ix_audit_entries_timestamp", "audit_entries", ["timestamp"])
    op.create_index("uq_audit_entries_prev_hash", "audit_entries", ["prev_hash"], unique=True)
    op.execute(triggers.POSTGRES_TRIGGER)
    op.execute(triggers.NO_TRUNCATE["audit_entries"])
