"""SQL store: Postgres in production, SQLite in tests. Schema lives in Alembic migrations.

Each entity is one row: the columns the API filters or sorts on, plus the full model as
JSON in ``doc``. That keeps the shared Pydantic models the single source of truth while
still letting Postgres index what matters.
"""

from __future__ import annotations

import time
from contextlib import contextmanager
from typing import Any, Callable, Iterator, Optional, TypeVar

import sqlalchemy as sa
from pydantic import BaseModel
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from app.core.chain import GENESIS, digest
from app.db.base import AuditWriteError, BaseStore, link_entry
from app.models.agent_bom import AgentBom
from app.models.audit import AuditEntry
from app.models.auth import User
from app.models.decision import Decision
from app.models.dry_run import DryRunResult
from app.models.incident import Incident
from app.models.policy import Policy, PolicyVersion
from app.models.promotion import Promotion
from app.models.proposal import FixProposal
from app.models.twin import TwinFidelitySnapshot

M = TypeVar("M", bound=BaseModel)
APPEND_TRIES = 10

Doc = sa.JSON().with_variant(JSONB(), "postgresql")
metadata = sa.MetaData()

incidents = sa.Table(
    "incidents",
    metadata,
    sa.Column("id", sa.String(64), primary_key=True),
    sa.Column("created_at", sa.String(40), nullable=False, index=True),
    sa.Column("status", sa.String(32), nullable=False, index=True),
    sa.Column("severity", sa.String(4), nullable=False),
    sa.Column("service", sa.String(128), nullable=False),
    sa.Column("cluster", sa.String(128), nullable=False, index=True),
    sa.Column("doc", Doc, nullable=False),
)
proposals = sa.Table(
    "proposals",
    metadata,
    sa.Column("id", sa.String(64), primary_key=True),
    sa.Column("incident_id", sa.String(64), nullable=False, index=True),
    sa.Column("created_at", sa.String(40), nullable=False),
    sa.Column("doc", Doc, nullable=False),
)
dry_runs = sa.Table(
    "dry_runs",
    metadata,
    sa.Column("id", sa.String(64), primary_key=True),
    sa.Column("proposal_id", sa.String(64), nullable=False, index=True),
    sa.Column("started_at", sa.String(40), nullable=False),
    sa.Column("doc", Doc, nullable=False),
)
decisions = sa.Table(
    "decisions",
    metadata,
    sa.Column("id", sa.String(64), primary_key=True),
    sa.Column("proposal_id", sa.String(64), nullable=False, index=True),
    sa.Column("verdict", sa.String(32), nullable=False, index=True),
    sa.Column("decided_at", sa.String(40), nullable=False, index=True),
    sa.Column("doc", Doc, nullable=False),
)
promotions = sa.Table(
    "promotions",
    metadata,
    sa.Column("id", sa.String(64), primary_key=True),
    sa.Column("decision_id", sa.String(64), nullable=False, index=True),
    sa.Column("applied_at", sa.String(40), nullable=False),
    sa.Column("status", sa.String(32), nullable=False),
    sa.Column("doc", Doc, nullable=False),
)
audit_entries = sa.Table(
    "audit_entries",
    metadata,
    sa.Column(
        "seq",
        sa.BigInteger().with_variant(sa.Integer, "sqlite"),
        primary_key=True,
        autoincrement=True,
    ),
    # "" is the global chain. On Postgres the table is hash-partitioned by tenant (0006).
    sa.Column("tenant", sa.String(128), nullable=False, server_default=""),
    sa.Column("id", sa.String(64), nullable=False),
    sa.Column("entity_type", sa.String(32), nullable=False, index=True),
    sa.Column("entity_id", sa.String(128), nullable=False),
    sa.Column("timestamp", sa.String(40), nullable=False, index=True),
    sa.Column("prev_hash", sa.String(64), nullable=False),
    sa.Column("entry_hash", sa.String(64), nullable=False),
    sa.Column("doc", Doc, nullable=False),
    # Two entries of one tenant can't follow the same one.
    sa.UniqueConstraint("tenant", "prev_hash", name="uq_audit_entries_tenant_prev_hash"),
    sa.UniqueConstraint("tenant", "id", name="uq_audit_entries_tenant_id"),
)
agent_boms = sa.Table(
    "agent_boms",
    metadata,
    sa.Column(
        "seq",
        sa.BigInteger().with_variant(sa.Integer, "sqlite"),
        primary_key=True,
        autoincrement=True,
    ),
    sa.Column("id", sa.String(64), nullable=False, unique=True),
    sa.Column("decision_id", sa.String(64), nullable=False, index=True),
    sa.Column("promotion_id", sa.String(64), nullable=False),
    sa.Column("prev_hash", sa.String(64), nullable=False, unique=True),
    sa.Column("entry_hash", sa.String(64), nullable=False),
    sa.Column("doc", Doc, nullable=False),
)
tfs_snapshots = sa.Table(
    "tfs_snapshots",
    metadata,
    sa.Column(
        "seq",
        sa.BigInteger().with_variant(sa.Integer, "sqlite"),
        primary_key=True,
        autoincrement=True,
    ),
    sa.Column("timestamp", sa.String(40), nullable=False),
    sa.Column("doc", Doc, nullable=False),
)
users = sa.Table(
    "users",
    metadata,
    sa.Column("id", sa.String(64), primary_key=True),
    sa.Column("username", sa.String(128), nullable=False, unique=True),
    sa.Column("password_hash", sa.String(256), nullable=True),
    sa.Column("active", sa.Boolean, nullable=False, server_default=sa.true()),
    sa.Column("sso_subject", sa.String(512), nullable=True, unique=True),
    sa.Column("sessions_valid_after", sa.Float, nullable=False, server_default="0"),
    sa.Column("doc", Doc, nullable=False),
)
policy_versions = sa.Table(
    "policy_versions",
    metadata,
    sa.Column("version", sa.Integer, primary_key=True, autoincrement=False),
    sa.Column("changed_at", sa.String(40), nullable=False),
    sa.Column("doc", Doc, nullable=False),
)
revoked_tokens = sa.Table(
    "revoked_tokens",
    metadata,
    sa.Column("jti", sa.String(64), primary_key=True),
    sa.Column("expires_at", sa.Float, nullable=False, index=True),
)
deployment_locks = sa.Table(
    "deployment_locks",
    metadata,
    sa.Column("key", sa.String(256), primary_key=True),
    sa.Column("owner", sa.String(128), nullable=False),
    sa.Column("expires_at", sa.Float, nullable=False),
)
sla_pages = sa.Table(
    "sla_pages",
    metadata,
    sa.Column("decision_id", sa.String(64), primary_key=True),
    sa.Column("paged_at", sa.String(40), nullable=False),
)
login_failures = sa.Table(
    "login_failures",
    metadata,
    sa.Column("id", sa.BigInteger().with_variant(sa.Integer, "sqlite"), primary_key=True),
    sa.Column("username", sa.String(256), nullable=False, index=True),
    sa.Column("at", sa.Float, nullable=False),
)


def _doc(m: BaseModel) -> dict[str, Any]:
    return m.model_dump(by_alias=True, mode="json")


class SqlStore(BaseStore):
    backend = "sql"

    def __init__(self, url: str, **engine_kwargs: Any) -> None:
        if url.startswith("postgresql://"):
            url = "postgresql+psycopg://" + url[len("postgresql://") :]
        if url.startswith("sqlite") and ":memory:" in url:
            from sqlalchemy.pool import StaticPool

            engine_kwargs.setdefault("poolclass", StaticPool)
            engine_kwargs.setdefault("connect_args", {"check_same_thread": False})
        else:
            engine_kwargs.setdefault("pool_pre_ping", True)
        self.url = url
        self.engine = sa.create_engine(url, future=True, **engine_kwargs)

    # ── helpers ──
    def _one(self, model: type[M], table: sa.Table, **where: Any) -> Optional[M]:
        q = sa.select(table.c.doc)
        for k, v in where.items():
            q = q.where(table.c[k] == v)
        with self.engine.connect() as c:
            row = c.execute(q.limit(1)).first()
        return model.model_validate(row[0]) if row else None

    def _many(self, model: type[M], q: sa.Select) -> list[M]:
        with self.engine.connect() as c:
            return [model.model_validate(r[0]) for r in c.execute(q)]

    def _upsert(self, table: sa.Table, key: str, values: dict[str, Any]) -> None:
        with self.engine.begin() as c:
            updated = c.execute(
                table.update().where(table.c[key] == values[key]).values(**values)
            ).rowcount
            if not updated:
                c.execute(table.insert().values(**values))

    # ── Incidents ──
    def get_incident(self, incident_id: str) -> Optional[Incident]:
        return self._one(Incident, incidents, id=incident_id)

    def all_incidents(self) -> list[Incident]:
        return self._many(
            Incident, sa.select(incidents.c.doc).order_by(incidents.c.created_at.desc())
        )

    def add_incident(self, incident: Incident) -> None:
        self._upsert(
            incidents,
            "id",
            {
                "id": incident.id,
                "created_at": incident.created_at,
                "status": incident.status.value,
                "severity": incident.severity.value,
                "service": incident.service,
                "cluster": incident.cluster,
                "doc": _doc(incident),
            },
        )

    update_incident = add_incident

    # ── Proposals ──
    def get_proposal(self, proposal_id: str) -> Optional[FixProposal]:
        return self._one(FixProposal, proposals, id=proposal_id)

    def list_proposals_for_incident(self, incident_id: str) -> list[FixProposal]:
        return self._many(
            FixProposal,
            sa.select(proposals.c.doc)
            .where(proposals.c.incident_id == incident_id)
            .order_by(proposals.c.created_at),
        )

    def add_proposal(self, proposal: FixProposal) -> None:
        self._upsert(
            proposals,
            "id",
            {
                "id": proposal.id,
                "incident_id": proposal.incident_id,
                "created_at": proposal.created_at,
                "doc": _doc(proposal),
            },
        )

    # ── Dry runs ──
    def get_dry_run(self, dry_run_id: str) -> Optional[DryRunResult]:
        return self._one(DryRunResult, dry_runs, id=dry_run_id)

    def get_dry_run_for_proposal(self, proposal_id: str) -> Optional[DryRunResult]:
        r = self._many(
            DryRunResult,
            sa.select(dry_runs.c.doc)
            .where(dry_runs.c.proposal_id == proposal_id)
            .order_by(dry_runs.c.started_at.desc())
            .limit(1),
        )
        return r[0] if r else None

    def add_dry_run(self, dry_run: DryRunResult) -> None:
        self._upsert(
            dry_runs,
            "id",
            {
                "id": dry_run.id,
                "proposal_id": dry_run.proposal_id,
                "started_at": dry_run.started_at,
                "doc": _doc(dry_run),
            },
        )

    # ── Decisions ──
    def get_decision(self, decision_id: str) -> Optional[Decision]:
        return self._one(Decision, decisions, id=decision_id)

    def all_decisions(self) -> list[Decision]:
        return self._many(
            Decision, sa.select(decisions.c.doc).order_by(decisions.c.decided_at.desc())
        )

    def add_decision(self, decision: Decision) -> None:
        self._upsert(
            decisions,
            "id",
            {
                "id": decision.id,
                "proposal_id": decision.proposal_id,
                "verdict": decision.verdict.value,
                "decided_at": decision.decided_at,
                "doc": _doc(decision),
            },
        )

    update_decision = add_decision

    # ── Promotions ──
    def get_promotion(self, promotion_id: str) -> Optional[Promotion]:
        return self._one(Promotion, promotions, id=promotion_id)

    def list_promotions(self, decision_id: Optional[str] = None) -> list[Promotion]:
        q = sa.select(promotions.c.doc).order_by(promotions.c.applied_at.desc())
        if decision_id is not None:
            q = q.where(promotions.c.decision_id == decision_id)
        return self._many(Promotion, q)

    def add_promotion(self, promotion: Promotion) -> None:
        self._upsert(
            promotions,
            "id",
            {
                "id": promotion.id,
                "decision_id": promotion.decision_id,
                "applied_at": promotion.applied_at,
                "status": promotion.status.value,
                "doc": _doc(promotion),
            },
        )

    update_promotion = add_promotion

    # ── Audit (append-only: insert and select only) ──
    def all_audit_entries(self, entity_type: Optional[str] = None) -> list[AuditEntry]:
        q = sa.select(audit_entries.c.doc).order_by(
            audit_entries.c.timestamp.desc(), audit_entries.c.seq.desc()
        )
        if entity_type:
            q = q.where(audit_entries.c.entity_type == entity_type)
        return self._many(AuditEntry, q)

    def list_audit_entries(self, entity_type=None, page: int = 1, page_size: int = 50):
        base = sa.select(audit_entries.c.doc)
        count = sa.select(sa.func.count()).select_from(audit_entries)
        if entity_type:
            base = base.where(audit_entries.c.entity_type == entity_type)
            count = count.where(audit_entries.c.entity_type == entity_type)
        q = base.order_by(audit_entries.c.timestamp.desc(), audit_entries.c.seq.desc())
        q = q.offset((page - 1) * page_size).limit(page_size)
        with self.engine.connect() as c:
            total = c.execute(count).scalar_one()
        return self._many(AuditEntry, q), total

    def get_audit_entry(self, entry_id: str) -> Optional[AuditEntry]:
        return self._one(AuditEntry, audit_entries, id=entry_id)

    def _append(
        self, table: sa.Table, row: Callable[[str], dict[str, Any]], tenant: Optional[str] = None
    ) -> None:
        """Insert ``row(hash of the newest row)``, one writer at a time per chain.

        ``tenant`` names the chain in a partitioned table (the audit log); writers for
        different tenants take different locks and never wait for each other.
        """
        lock = table.name if tenant is None else f"{table.name}:{tenant}"
        for attempt in range(APPEND_TRIES):
            try:
                with self.engine.begin() as c:
                    if self.engine.dialect.name == "postgresql":
                        # Held until commit, so the next writer sees this row as the newest.
                        lock_sql = sa.text("SELECT pg_advisory_xact_lock(hashtext(:t))")
                        c.execute(lock_sql, {"t": lock})
                    newest = sa.select(table.c.entry_hash).order_by(table.c.seq.desc()).limit(1)
                    if tenant is not None:
                        newest = newest.where(table.c.tenant == tenant)
                    c.execute(table.insert().values(**row(c.scalar(newest) or GENESIS)))
                return
            except IntegrityError:
                # SQLite has no such lock: if someone else got in first, follow them instead.
                if attempt == APPEND_TRIES - 1:
                    raise

    def add_audit_entry(self, entry: AuditEntry) -> None:
        self.assign_tenant(entry)

        def row(prev: str) -> dict[str, Any]:
            link_entry(entry, prev)
            return {
                "tenant": entry.tenant or "",
                "id": entry.id,
                "entity_type": entry.entity_type.value,
                "entity_id": entry.entity_id,
                "timestamp": entry.timestamp,
                "prev_hash": entry.prev_hash,
                "entry_hash": entry.entry_hash,
                "doc": _doc(entry),
            }

        # The table keeps ids unique per tenant; keep them unique across all of them
        if self.get_audit_entry(entry.id):
            raise AuditWriteError(f"Audit entry {entry.id} already exists")
        try:
            self._append(audit_entries, row, tenant=entry.tenant or "")
        except SQLAlchemyError as e:
            raise AuditWriteError(f"Could not write audit entry {entry.id}: {e}") from e

    def audit_heads(self) -> dict[str, str]:
        # The newest row of each tenant: seq only grows, so the largest seq is the head.
        newest = (
            sa.select(audit_entries.c.tenant, sa.func.max(audit_entries.c.seq).label("seq"))
            .group_by(audit_entries.c.tenant)
            .subquery()
        )
        q = sa.select(audit_entries.c.tenant, audit_entries.c.entry_hash).join(
            newest,
            (audit_entries.c.tenant == newest.c.tenant) & (audit_entries.c.seq == newest.c.seq),
        )
        with self.engine.connect() as c:
            return {t: h for t, h in c.execute(q)}

    def audit_chain(self) -> list[AuditEntry]:
        return self._many(AuditEntry, sa.select(audit_entries.c.doc).order_by(audit_entries.c.seq))

    # ── Agent-BOM (append-only) ──
    def append_agent_bom(self, make: Callable[[str], AgentBom]) -> AgentBom:
        made: list[AgentBom] = []

        def row(prev: str) -> dict[str, Any]:
            bom = make(prev)
            made.append(bom)
            return {
                "id": bom.id,
                "decision_id": bom.decision_id,
                "promotion_id": bom.promotion_id,
                "prev_hash": prev,
                "entry_hash": digest(_doc(bom)),
                "doc": _doc(bom),
            }

        self._append(agent_boms, row)
        return made[-1]

    def agent_boms(self) -> list[AgentBom]:
        return self._many(AgentBom, sa.select(agent_boms.c.doc).order_by(agent_boms.c.seq))

    # ── Users ──
    def get_user(self, user_id: str) -> Optional[User]:
        return self._one(User, users, id=user_id)

    def get_user_by_username(self, username: str) -> Optional[User]:
        return self._one(User, users, username=username)

    def add_user(self, user: User, password_hash: Optional[str] = None) -> None:
        values: dict[str, Any] = {"id": user.id, "username": user.username, "doc": _doc(user)}
        if password_hash is not None:
            values["password_hash"] = password_hash
        self._upsert(users, "id", values)

    def get_password_hash(self, user_id: str) -> Optional[str]:
        with self.engine.connect() as c:
            row = c.execute(sa.select(users.c.password_hash).where(users.c.id == user_id)).first()
        return row[0] if row else None

    def count_users(self) -> int:
        with self.engine.connect() as c:
            return c.execute(sa.select(sa.func.count()).select_from(users)).scalar_one()

    def list_users(self) -> list[User]:
        return self._many(User, sa.select(users.c.doc).order_by(users.c.username))

    def set_user_active(self, user_id: str, active: bool) -> None:
        with self.engine.begin() as c:
            c.execute(users.update().where(users.c.id == user_id).values(active=active))

    def is_user_active(self, user_id: str) -> bool:
        with self.engine.connect() as c:
            row = c.execute(sa.select(users.c.active).where(users.c.id == user_id)).first()
        return bool(row and row[0])

    def link_sso_identity(self, user_id: str, subject: str) -> None:
        with self.engine.begin() as c:
            c.execute(users.update().where(users.c.id == user_id).values(sso_subject=subject))

    def get_user_by_sso_identity(self, subject: str) -> Optional[User]:
        return self._one(User, users, sso_subject=subject)

    def end_user_sessions(self, user_id: str, before: float) -> None:
        with self.engine.begin() as c:
            c.execute(
                users.update().where(users.c.id == user_id).values(sessions_valid_after=before)
            )

    def sessions_valid_after(self, user_id: str) -> float:
        with self.engine.connect() as c:
            row = c.execute(
                sa.select(users.c.sessions_valid_after).where(users.c.id == user_id)
            ).first()
        return float(row[0]) if row else 0.0

    # ── Sessions ──
    def revoke_token(self, jti: str, expires_at: float) -> bool:
        with self.engine.begin() as c:
            c.execute(revoked_tokens.delete().where(revoked_tokens.c.expires_at < time.time()))
            try:
                with c.begin_nested():
                    c.execute(revoked_tokens.insert().values(jti=jti, expires_at=expires_at))
                return True
            except IntegrityError:
                return False

    def is_token_revoked(self, jti: str) -> bool:
        with self.engine.connect() as c:
            return (
                c.execute(
                    sa.select(revoked_tokens.c.jti).where(revoked_tokens.c.jti == jti)
                ).first()
                is not None
            )

    # ── Sign-in throttling ──
    def record_login_failure(self, username: str, at: float) -> None:
        with self.engine.begin() as c:
            c.execute(login_failures.insert().values(username=username, at=at))

    def count_login_failures(self, username: str, since: float) -> int:
        with self.engine.begin() as c:
            c.execute(
                login_failures.delete().where(
                    (login_failures.c.username == username) & (login_failures.c.at < since)
                )
            )
            return c.execute(
                sa.select(sa.func.count())
                .select_from(login_failures)
                .where(login_failures.c.username == username)
            ).scalar_one()

    def clear_login_failures(self, username: str) -> None:
        with self.engine.begin() as c:
            c.execute(login_failures.delete().where(login_failures.c.username == username))

    # ── Cross-replica mutual exclusion ──
    @contextmanager
    def exclusive(self, name: str) -> Iterator[None]:
        if self.engine.dialect.name != "postgresql":
            with super().exclusive(name):
                yield
            return
        # A session-level advisory lock on its own connection: it is not part of any
        # transaction, so the block can commit (and even reset the store) while holding it.
        with self.engine.connect() as c:
            c.execute(sa.text("SELECT pg_advisory_lock(hashtext(:n))"), {"n": "twyn:" + name})
            c.commit()
            try:
                yield
            finally:
                c.execute(sa.text("SELECT pg_advisory_unlock(hashtext(:n))"), {"n": "twyn:" + name})
                c.commit()

    # ── Locks ──
    def acquire_lock(self, key: str, owner: str, ttl_seconds: float) -> bool:
        now = time.time()
        with self.engine.begin() as c:
            # Drop an expired lock, or refresh our own, then try to insert.
            c.execute(
                deployment_locks.delete().where(
                    (deployment_locks.c.key == key)
                    & ((deployment_locks.c.expires_at < now) | (deployment_locks.c.owner == owner))
                )
            )
            try:
                with c.begin_nested():
                    c.execute(
                        deployment_locks.insert().values(
                            key=key, owner=owner, expires_at=now + ttl_seconds
                        )
                    )
                return True
            except IntegrityError:
                return False

    def release_lock(self, key: str, owner: str) -> None:
        with self.engine.begin() as c:
            c.execute(
                deployment_locks.delete().where(
                    (deployment_locks.c.key == key) & (deployment_locks.c.owner == owner)
                )
            )

    def get_lock_owner(self, key: str) -> Optional[str]:
        with self.engine.connect() as c:
            row = c.execute(
                sa.select(deployment_locks.c.owner).where(
                    (deployment_locks.c.key == key) & (deployment_locks.c.expires_at >= time.time())
                )
            ).first()
        return row[0] if row else None

    # ── SLA paging ──
    def mark_paged(self, decision_id: str, paged_at: str) -> bool:
        try:
            with self.engine.begin() as c:
                c.execute(sla_pages.insert().values(decision_id=decision_id, paged_at=paged_at))
            return True
        except IntegrityError:
            return False

    def page_delivered(self, decision_id: str) -> bool:
        with self.engine.connect() as c:
            return (
                c.execute(
                    sa.select(sla_pages.c.decision_id).where(sla_pages.c.decision_id == decision_id)
                ).scalar_one_or_none()
                is not None
            )

    def unmark_paged(self, decision_id: str) -> None:
        with self.engine.begin() as c:
            c.execute(sla_pages.delete().where(sla_pages.c.decision_id == decision_id))

    # ── Policy ──
    def get_policy(self) -> Optional[Policy]:
        h = self._many(
            PolicyVersion,
            sa.select(policy_versions.c.doc).order_by(policy_versions.c.version.desc()).limit(1),
        )
        return h[0].policy if h else None

    def set_policy(self, policy: Policy, version: PolicyVersion) -> None:
        version = version.model_copy(update={"policy": policy})
        with self.engine.begin() as c:
            c.execute(
                policy_versions.insert().values(
                    version=version.version, changed_at=version.changed_at, doc=_doc(version)
                )
            )

    def get_policy_history(self) -> list[PolicyVersion]:
        return self._many(
            PolicyVersion, sa.select(policy_versions.c.doc).order_by(policy_versions.c.version)
        )

    # ── TFS ──
    def add_tfs_snapshot(self, snapshot: TwinFidelitySnapshot) -> None:
        with self.engine.begin() as c:
            c.execute(
                tfs_snapshots.insert().values(timestamp=snapshot.timestamp, doc=_doc(snapshot))
            )

    def get_tfs_history(self, limit: int = 100) -> list[TwinFidelitySnapshot]:
        rows = self._many(
            TwinFidelitySnapshot,
            sa.select(tfs_snapshots.c.doc).order_by(tfs_snapshots.c.seq.desc()).limit(limit),
        )
        return list(reversed(rows))

    # ── Housekeeping ──
    def counts(self) -> dict[str, int]:
        out = {}
        with self.engine.connect() as c:
            for t in (
                incidents,
                proposals,
                dry_runs,
                decisions,
                promotions,
                audit_entries,
                tfs_snapshots,
                users,
            ):
                out[t.name] = c.execute(sa.select(sa.func.count()).select_from(t)).scalar_one()
        return out

    def reset(self) -> None:
        # Only the tables' owner can switch their triggers off, and the application refuses to
        # call reset() when TWYN_ENV=production.
        names = [t.name for t in reversed(metadata.sorted_tables)]
        with self.engine.begin() as c:
            if self.engine.dialect.name == "postgresql":
                partitions = c.execute(
                    sa.text(
                        "SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid "
                        "WHERE i.inhparent = 'audit_entries'::regclass"
                    )
                ).scalars()
                guarded = ("audit_entries", "agent_boms", *partitions)
                for t in guarded:
                    c.execute(sa.text(f"ALTER TABLE {t} DISABLE TRIGGER {t}_no_truncate"))
                c.execute(sa.text(f"TRUNCATE {', '.join(names)} RESTART IDENTITY"))
                for t in guarded:
                    c.execute(sa.text(f"ALTER TABLE {t} ENABLE TRIGGER {t}_no_truncate"))
            else:
                c.execute(sa.text("DROP TRIGGER IF EXISTS audit_entries_no_delete"))
                c.execute(sa.text("DROP TRIGGER IF EXISTS agent_boms_no_delete"))
                for n in names:
                    c.execute(sa.text(f"DELETE FROM {n}"))
                from app.db.migrations.triggers import SQLITE_NO_DELETE, append_only

                c.execute(sa.text(SQLITE_NO_DELETE))
                for statement in append_only("agent_boms", "sqlite"):
                    c.execute(sa.text(statement))

    def ping(self) -> bool:
        try:
            with self.engine.connect() as c:
                c.execute(sa.text("SELECT 1"))
            return True
        except SQLAlchemyError:
            return False
