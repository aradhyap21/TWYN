"""Triggers that make the audit log append-only at the database level."""

POSTGRES_FUNCTION = """
CREATE OR REPLACE FUNCTION twyn_audit_append_only() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'audit_entries is append-only: % is not allowed', TG_OP
        USING ERRCODE = 'insufficient_privilege';
END;
$$ LANGUAGE plpgsql;
"""
POSTGRES_TRIGGER = """
CREATE TRIGGER audit_entries_append_only
BEFORE UPDATE OR DELETE ON audit_entries
FOR EACH ROW EXECUTE FUNCTION twyn_audit_append_only();
"""

# Row triggers don't fire on TRUNCATE, so each table needs a statement trigger as well.
NO_TRUNCATE = {
    table: f"""
CREATE TRIGGER {table}_no_truncate
BEFORE TRUNCATE ON {table}
FOR EACH STATEMENT EXECUTE FUNCTION {function}();
"""
    for table, function in (
        ("audit_entries", "twyn_audit_append_only"),
        ("agent_boms", "twyn_agent_boms_append_only"),
    )
}

SQLITE_NO_UPDATE = """
CREATE TRIGGER IF NOT EXISTS audit_entries_no_update BEFORE UPDATE ON audit_entries
BEGIN SELECT RAISE(ABORT, 'audit_entries is append-only: UPDATE is not allowed'); END;
"""
SQLITE_NO_DELETE = """
CREATE TRIGGER IF NOT EXISTS audit_entries_no_delete BEFORE DELETE ON audit_entries
BEGIN SELECT RAISE(ABORT, 'audit_entries is append-only: DELETE is not allowed'); END;
"""


def append_only(table: str, dialect: str) -> list[str]:
    """The same protection for another table."""
    if dialect == "postgresql":
        return [
            f"""
CREATE OR REPLACE FUNCTION twyn_{table}_append_only() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION '{table} is append-only: % is not allowed', TG_OP
        USING ERRCODE = 'insufficient_privilege';
END;
$$ LANGUAGE plpgsql;
""",
            POSTGRES_TRIGGER.replace("audit_entries", table).replace(
                "twyn_audit_append_only", f"twyn_{table}_append_only"
            ),
        ]
    return [s.replace("audit_entries", table) for s in (SQLITE_NO_UPDATE, SQLITE_NO_DELETE)]


def partition_no_truncate(partitions: list[str]) -> list[str]:
    """TRUNCATE refused on each partition of the audit log, which can be truncated alone."""
    return [
        f"""
CREATE TRIGGER {p}_no_truncate
BEFORE TRUNCATE ON {p}
FOR EACH STATEMENT EXECUTE FUNCTION twyn_audit_append_only();
"""
        for p in partitions
    ]
