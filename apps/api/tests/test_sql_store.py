"""The SQL store: migrations, append-only audit log, atomic locks and paging claims.

Runs on a throwaway SQLite file always, and on Postgres too when
``TWYN_TEST_DATABASE_URL`` points at one.
"""

from __future__ import annotations

import os
import threading
import uuid
from pathlib import Path

import pytest
import sqlalchemy as sa

from app.core.chain import GENESIS, digest, without
from app.db.base import AuditWriteError
from app.db.sql import SqlStore, metadata
from app.db.store import run_migrations
from app.models.agent_bom import AgentBom
from app.models.audit import AuditEntityType, AuditEntry

URLS = ["sqlite"]
if (os.getenv("TWYN_TEST_DATABASE_URL") or "").startswith("postgresql"):
    URLS.append(os.environ["TWYN_TEST_DATABASE_URL"])


@pytest.fixture(params=URLS)
def sql(request, tmp_path):
    url = f"sqlite:///{tmp_path / 'twyn.db'}" if request.param == "sqlite" else request.param
    run_migrations(url)
    s = SqlStore(url)
    s.reset()
    yield s
    s.reset()
    s.engine.dispose()


def _entry(i: str) -> AuditEntry:
    return AuditEntry(
        id=i,
        entityType=AuditEntityType.PROMOTION,
        entityId="p",
        actor="system",
        action="promotion.applied",
        timestamp="2026-01-01T00:00:00+00:00",
    )


def test_audit_rows_cannot_be_changed_or_deleted(sql):
    sql.add_audit_entry(_entry("a1"))
    with pytest.raises(sa.exc.DBAPIError):
        with sql.engine.begin() as c:
            c.execute(sa.text("UPDATE audit_entries SET action = 'tampered'"))
    with pytest.raises(sa.exc.DBAPIError):
        with sql.engine.begin() as c:
            c.execute(sa.text("DELETE FROM audit_entries"))
    assert sql.get_audit_entry("a1").action == "promotion.applied"
    with pytest.raises(AuditWriteError):
        sql.add_audit_entry(_entry("a1"))


def test_locks_are_exclusive_and_expire(sql):
    assert sql.acquire_lock("deploy:x", "a", 60)
    assert not sql.acquire_lock("deploy:x", "b", 60)
    assert sql.acquire_lock("deploy:x", "a", 60)  # the holder may refresh
    sql.release_lock("deploy:x", "b")  # not b's to release
    assert sql.get_lock_owner("deploy:x") == "a"
    sql.release_lock("deploy:x", "a")
    assert sql.acquire_lock("deploy:x", "b", -1)  # already expired
    assert sql.acquire_lock("deploy:x", "c", 60)


def test_paging_is_claimed_once(sql):
    assert sql.mark_paged("dec-1", "now")
    assert not sql.mark_paged("dec-1", "now")
    sql.unmark_paged("dec-1")
    assert sql.mark_paged("dec-1", "now")


def test_revoked_tokens(sql):
    assert not sql.is_token_revoked("j1")
    assert sql.revoke_token("j1", 4102444800) is True
    assert sql.revoke_token("j1", 4102444800) is False  # only the first caller wins
    assert sql.is_token_revoked("j1")


def test_user_accounts(sql):
    from app.db import store as store_mod
    from app.models.auth import UserRole
    from app.services import users as svc

    previous = store_mod.store.target
    store_mod.store.configure(sql)  # the service writes through the global store
    try:
        u = svc.create_user(
            "kim", "Kim", UserRole.VIEWER, ["prod-eu-1"], password="a-long-password"
        )
        assert sql.is_user_active(u.id) and [x.username for x in sql.list_users()] == ["kim"]
        sql.set_user_active(u.id, False)
        assert not sql.is_user_active(u.id)
        sql.link_sso_identity(u.id, "https://idp|abc")
        assert sql.get_user_by_sso_identity("https://idp|abc").id == u.id
        assert sql.sessions_valid_after(u.id) == 0
        sql.end_user_sessions(u.id, 1234.5)
        assert sql.sessions_valid_after(u.id) == 1234.5
    finally:
        store_mod.store.configure(previous)


def test_migrations_downgrade_cleanly(tmp_path):
    from alembic import command
    from alembic.config import Config

    url = f"sqlite:///{tmp_path / 'down.db'}"
    run_migrations(url)
    cfg = Config()
    cfg.set_main_option("script_location", "app/db/migrations")
    cfg.set_main_option("sqlalchemy.url", url)
    command.downgrade(cfg, "base")
    assert "incidents" not in sa.inspect(sa.create_engine(url)).get_table_names()


# ── The hash chain (migration 0003) ──


def _bom(prev: str, n: int = 0) -> AgentBom:
    return AgentBom(
        id=f"bom-{n}-{uuid.uuid4().hex[:6]}",
        decisionId="d",
        promotionId="p",
        agent={},
        model=None,
        toolPermissions=[],
        change={"n": 1e16},
        twinEvidence=None,
        tfs={"score": 1.0},
        decision={},
        auditHead="h",
        prevRecordHash=prev,
        issuedAt="now",
        signature="00",
    )


def _docs(items) -> list[dict]:
    return [i.model_dump(by_alias=True, mode="json") for i in items]


def _assert_chained(sql):
    prev = GENESIS
    for e in _docs(sql.audit_chain()):
        assert e["prevHash"] == prev
        prev = e["entryHash"]
        assert digest(without(e, "entryHash")) == prev, "what was hashed is what is stored"
    prev = GENESIS
    for b in _docs(sql.agent_boms()):
        assert b["prevRecordHash"] == prev
        prev = digest(b)


def test_agent_boms_cannot_be_changed_or_deleted(sql):
    sql.append_agent_bom(_bom)
    for statement in ("UPDATE agent_boms SET decision_id = 'other'", "DELETE FROM agent_boms"):
        with pytest.raises(sa.exc.DBAPIError, match="append-only"):
            with sql.engine.begin() as c:
                c.execute(sa.text(statement))
    assert len(sql.agent_boms()) == 1


def test_numbers_hash_the_same_after_a_round_trip(sql):
    e = _entry("a1")
    e.after = {"big": 1e16, "huge": 1e23, "zero": -0.0, "tiny": 1e-7, "one": 1.0, "é": "ü"}
    sql.add_audit_entry(e)
    sql.append_agent_bom(_bom), sql.append_agent_bom(_bom)
    _assert_chained(sql)


def test_replicas_writing_at_once_share_one_chain(sql):
    replicas = [SqlStore(sql.url) for _ in range(4)]
    errors = []

    def work(n, s):
        try:
            for i in range(8):
                s.add_audit_entry(_entry(f"a-{n}-{i}"))
                s.append_agent_bom(lambda prev: _bom(prev, n))
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=work, args=a) for a in enumerate(replicas)]
    [t.start() for t in threads], [t.join() for t in threads]
    [s.engine.dispose() for s in replicas]
    assert errors == []
    assert len(sql.audit_chain()) == len(sql.agent_boms()) == 32
    _assert_chained(sql)


def _migrate(sql, to: str, step: str) -> None:
    from alembic import command
    from alembic.config import Config

    from app.db import store as store_module

    cfg = Config()
    cfg.set_main_option("script_location", str(Path(store_module.__file__).parent / "migrations"))
    cfg.set_main_option("sqlalchemy.url", sql.engine.url.render_as_string(hide_password=False))
    getattr(command, step)(cfg, to)


def test_upgrading_chains_the_entries_already_there_and_keeps_them_protected(sql):
    for n in range(3):
        sql.add_audit_entry(_entry(f"a{n}"))
    _migrate(sql, "0002", "downgrade")
    with sql.engine.begin() as c:
        rows = c.execute(sa.text("SELECT * FROM audit_entries ORDER BY seq")).mappings().all()
        assert len(rows) == 3 and "prev_hash" not in rows[0]
        assert "prevHash" not in str(rows[0]["doc"])
    _migrate(sql, "head", "upgrade")
    assert [e.id for e in sql.audit_chain()] == ["a0", "a1", "a2"]
    _assert_chained(sql)
    for statement in ("UPDATE audit_entries SET entity_id = 'x'", "DELETE FROM audit_entries"):
        with pytest.raises(sa.exc.DBAPIError, match="append-only"):
            with sql.engine.begin() as c:
                c.execute(sa.text(statement))
    sql.add_audit_entry(_entry("a3"))
    _assert_chained(sql)


def test_the_tables_match_the_migrations(sql):
    for t in metadata.sorted_tables:
        assert {c["name"] for c in sa.inspect(sql.engine).get_columns(t.name)} == set(
            t.columns.keys()
        )


@pytest.mark.parametrize("table", ["audit_entries", "agent_boms"])
def test_the_history_cannot_be_truncated(sql, table):
    if sql.engine.dialect.name != "postgresql":
        pytest.skip("SQLite has no TRUNCATE")
    sql.add_audit_entry(_entry("a1"))
    with pytest.raises(sa.exc.DBAPIError, match="append-only: TRUNCATE"):
        with sql.engine.begin() as c:
            c.execute(sa.text(f"TRUNCATE {table}"))
    assert sql.get_audit_entry("a1")


# ── Tenant partitions (migration 0006) ──


def _tenant_entry(i: str, tenant: str) -> AuditEntry:
    e = _entry(i)
    e.tenant = tenant
    return e


def _chains(sql) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for e in _docs(sql.audit_chain()):
        out.setdefault(e.get("tenant", ""), []).append(e)
    return out


def _assert_each_chain_whole(sql) -> None:
    for tenant, chain in _chains(sql).items():
        prev = GENESIS
        for e in chain:
            assert e["prevHash"] == prev, f"{tenant}'s chain is broken at {e['id']}"
            prev = e["entryHash"]
            assert digest(without(e, "entryHash")) == prev


def test_each_tenant_has_a_chain_of_its_own(sql):
    sql.add_audit_entry(_tenant_entry("a1", "c1"))
    sql.add_audit_entry(_entry("g1"))  # global
    sql.add_audit_entry(_tenant_entry("a2", "c2"))
    sql.add_audit_entry(_tenant_entry("a3", "c1"))
    chains = _chains(sql)
    assert {t: [e["id"] for e in c] for t, c in chains.items()} == {
        "c1": ["a1", "a3"], "": ["g1"], "c2": ["a2"]
    }
    assert [e.id for e in sql.audit_chain()] == ["a1", "g1", "a2", "a3"], "still in written order"
    assert sql.audit_heads() == {t: c[-1]["entryHash"] for t, c in chains.items()}
    _assert_each_chain_whole(sql)
    with pytest.raises(AuditWriteError):
        sql.add_audit_entry(_tenant_entry("a1", "c2"))  # ids stay unique across tenants


def test_replicas_writing_for_many_tenants_keep_every_chain_whole(sql):
    replicas = [SqlStore(sql.url) for _ in range(4)]
    errors = []

    def work(n, s):
        try:
            for i in range(10):
                s.add_audit_entry(_tenant_entry(f"a-{n}-{i}", f"c{(n + i) % 3}"))
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=work, args=a) for a in enumerate(replicas)]
    [t.start() for t in threads], [t.join() for t in threads]
    [s.engine.dispose() for s in replicas]
    assert errors == []
    assert sum(len(c) for c in _chains(sql).values()) == 40
    _assert_each_chain_whole(sql)


def test_partitioning_keeps_the_entries_already_there_exactly(sql):
    for n in range(3):
        sql.add_audit_entry(_entry(f"old{n}"))
    _migrate(sql, "0005", "downgrade")
    before = _docs(sql.audit_chain())
    assert all("tenant" not in e for e in before)
    _migrate(sql, "head", "upgrade")
    assert _docs(sql.audit_chain()) == before, "same entries, same hashes"
    sql.add_audit_entry(_entry("new-global"))
    sql.add_audit_entry(_tenant_entry("new-c1", "c1"))
    assert sql.get_audit_entry("new-global").prev_hash == before[-1]["entryHash"]
    assert sql.get_audit_entry("new-c1").prev_hash == GENESIS
    _assert_each_chain_whole(sql)
    # Going back joins the chains into one again
    _migrate(sql, "0005", "downgrade")
    _migrate(sql, "head", "upgrade")
    assert [e["id"] for e in _docs(sql.audit_chain())][:4] == ["old0", "old1", "old2", "new-global"]
    _assert_each_chain_whole(sql)


def test_the_postgres_audit_log_is_hash_partitioned_by_tenant(sql):
    if sql.engine.dialect.name != "postgresql":
        pytest.skip("SQLite has no partitions")
    for t in ("c1", "c2", "c3"):
        sql.add_audit_entry(_tenant_entry(f"a-{t}", t))
    with sql.engine.connect() as c:
        strategy = c.execute(
            sa.text(
                "SELECT partstrat FROM pg_partitioned_table "
                "WHERE partrelid = 'audit_entries'::regclass"
            )
        ).scalar_one()
        partitions = c.execute(
            sa.text(
                "SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid "
                "WHERE i.inhparent = 'audit_entries'::regclass ORDER BY 1"
            )
        ).scalars().all()
        placed = c.execute(
            sa.text("SELECT tenant, count(DISTINCT tableoid) FROM audit_entries GROUP BY tenant")
        ).all()
        holder = c.execute(
            sa.text("SELECT tableoid::regclass::text FROM audit_entries WHERE id = 'a-c1'")
        ).scalar_one()
    assert strategy == "h" and len(partitions) == 8
    assert all(n == 1 for _, n in placed), "a tenant's entries are in one partition"
    for p in partitions[:2]:
        with pytest.raises(sa.exc.DBAPIError, match="append-only: TRUNCATE"):
            with sql.engine.begin() as c:
                c.execute(sa.text(f"TRUNCATE {p}"))
    for statement in ("UPDATE audit_entries SET entity_id = 'x'", f"DELETE FROM {holder}"):
        with pytest.raises(sa.exc.DBAPIError, match="append-only"):
            with sql.engine.begin() as c:
                c.execute(sa.text(statement))
