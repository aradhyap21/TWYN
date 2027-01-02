"""The storage interface every backend implements.

Two backends exist:

* ``MemoryStore`` (``app.db.memory``): dictionaries in one process. Default for tests and
  local demos, and for any run without ``TWYN_DATABASE_URL``.
* ``SqlStore`` (``app.db.sql``): Postgres in production (SQLite works for tests), with the
  schema managed by Alembic. Several API replicas can share it.

Rules both backends keep:

* The audit log is append-only. There is no update or delete for audit entries, and the
  Postgres schema refuses ``UPDATE`` and ``DELETE`` on that table with a trigger. Each entry
  holds the hash of the one before it. Agent-BOM records work the same way.
* ``acquire_lock`` is atomic: two callers can never both hold the same key.
* ``mark_paged`` is atomic: it returns True to exactly one caller per decision.
"""

from __future__ import annotations

import threading
from abc import ABC, abstractmethod
from contextlib import contextmanager
from typing import Callable, Iterator, Optional

from app.core.chain import digest, without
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


class AuditWriteError(RuntimeError):
    """The audit entry could not be written. Callers that need audit-first must stop."""


def link_entry(entry: AuditEntry, prev: str) -> None:
    """Chain ``entry`` to the one with hash ``prev``."""
    entry.prev_hash = prev
    try:
        doc = entry.model_dump(by_alias=True, mode="json")
        entry.entry_hash = digest(without(doc, "entryHash"))
    except ValueError as e:  # NaN, or text that is not valid Unicode
        raise AuditWriteError(f"Audit entry {entry.id} can't be hashed: {e}") from e


def _page(items: list, page: int, page_size: int) -> tuple[list, int]:
    start = (page - 1) * page_size
    return items[start : start + page_size], len(items)


class BaseStore(ABC):
    backend: str = "base"

    # ── Incidents ──
    @abstractmethod
    def get_incident(self, incident_id: str) -> Optional[Incident]: ...

    @abstractmethod
    def all_incidents(self) -> list[Incident]:
        """Every incident, newest first."""

    def list_incidents(
        self,
        status: Optional[str] = None,
        severity: Optional[str] = None,
        service: Optional[str] = None,
        cluster: Optional[str] = None,
        page: int = 1,
        page_size: int = 20,
        clusters: Optional[list[str]] = None,
        since=None,
        until=None,
    ) -> tuple[list[Incident], int]:
        items = [i for i in self.all_incidents() if in_window(i.created_at, since, until)]
        if status:
            items = [i for i in items if i.status.value == status]
        if severity:
            items = [i for i in items if i.severity.value == severity]
        if service:
            items = [i for i in items if i.service == service]
        if cluster:
            items = [i for i in items if i.cluster == cluster]
        if clusters is not None:
            items = [i for i in items if i.cluster in clusters]
        return _page(items, page, page_size)

    @abstractmethod
    def add_incident(self, incident: Incident) -> None: ...

    @abstractmethod
    def update_incident(self, incident: Incident) -> None: ...

    # ── Proposals ──
    @abstractmethod
    def get_proposal(self, proposal_id: str) -> Optional[FixProposal]: ...

    @abstractmethod
    def list_proposals_for_incident(self, incident_id: str) -> list[FixProposal]: ...

    @abstractmethod
    def add_proposal(self, proposal: FixProposal) -> None: ...

    # ── Dry runs ──
    @abstractmethod
    def get_dry_run(self, dry_run_id: str) -> Optional[DryRunResult]: ...

    @abstractmethod
    def get_dry_run_for_proposal(self, proposal_id: str) -> Optional[DryRunResult]:
        """The latest dry-run of a proposal."""

    @abstractmethod
    def add_dry_run(self, dry_run: DryRunResult) -> None: ...

    # ── Decisions ──
    @abstractmethod
    def get_decision(self, decision_id: str) -> Optional[Decision]: ...

    @abstractmethod
    def all_decisions(self) -> list[Decision]:
        """Every decision, newest first."""

    def list_decisions(
        self,
        verdict: Optional[str] = None,
        page: int = 1,
        page_size: int = 20,
        proposal_ids: Optional[set[str]] = None,
        since=None,
        until=None,
    ) -> tuple[list[Decision], int]:
        items = [d for d in self.all_decisions() if in_window(d.decided_at, since, until)]
        if verdict:
            items = [d for d in items if d.verdict.value == verdict]
        if proposal_ids is not None:
            items = [d for d in items if d.proposal_id in proposal_ids]
        return _page(items, page, page_size)

    @abstractmethod
    def add_decision(self, decision: Decision) -> None: ...

    @abstractmethod
    def update_decision(self, decision: Decision) -> None: ...

    # ── Promotions ──
    @abstractmethod
    def get_promotion(self, promotion_id: str) -> Optional[Promotion]: ...

    @abstractmethod
    def list_promotions(self, decision_id: Optional[str] = None) -> list[Promotion]:
        """Promotions, newest first, optionally for one decision."""

    @abstractmethod
    def add_promotion(self, promotion: Promotion) -> None: ...

    @abstractmethod
    def update_promotion(self, promotion: Promotion) -> None: ...

    # ── Audit (append-only) ──
    @abstractmethod
    def all_audit_entries(self, entity_type: Optional[str] = None) -> list[AuditEntry]:
        """Audit entries, newest first."""

    def list_audit_entries(
        self,
        entity_type: Optional[str] = None,
        page: int = 1,
        page_size: int = 50,
    ) -> tuple[list[AuditEntry], int]:
        return _page(self.all_audit_entries(entity_type), page, page_size)

    @abstractmethod
    def get_audit_entry(self, entry_id: str) -> Optional[AuditEntry]: ...

    @abstractmethod
    def add_audit_entry(self, entry: AuditEntry) -> None:
        """Append one entry to its tenant's chain and set its tenant and hashes.

        ``AuditWriteError`` if it was not stored. Backends call ``assign_tenant`` first.
        """

    @abstractmethod
    def audit_chain(self) -> list[AuditEntry]:
        """Every audit entry in the order it was written, oldest first (all tenants)."""

    @abstractmethod
    def audit_heads(self) -> dict[str, str]:
        """The newest entry hash of each tenant's chain; the global chain is ``""``."""

    def assign_tenant(self, entry: AuditEntry) -> None:
        """Put ``entry`` in the chain of the cluster it is about, or the global chain.

        An entry names its cluster directly (``after.cluster``), or through the incident,
        proposal, dry-run, decision or promotion it is about or refers to. An entry that already
        has a tenant keeps it; ``""`` asks for the global chain.
        """
        if entry.tenant is not None:
            entry.tenant = entry.tenant or None
            return
        entry.tenant = self._cluster_of(entry)

    def _cluster_of(self, entry: AuditEntry) -> Optional[str]:
        refs: list[tuple[str, object]] = [(entry.entity_type.value, entry.entity_id)]
        for doc in (entry.after, entry.before):
            if not isinstance(doc, dict):
                continue
            if isinstance(doc.get("cluster"), str) and doc["cluster"]:
                return doc["cluster"]
            for key, kind in _REFERENCE_KEYS:
                if isinstance(doc.get(key), str):
                    refs.append((kind, doc[key]))
        for kind, ref in refs:
            try:
                cluster = self._cluster_of_entity(kind, str(ref))
            except Exception:  # a lookup that fails leaves the entry global, never unwritten
                cluster = None
            if cluster:
                return cluster
        return None

    def _cluster_of_entity(self, kind: str, entity_id: str, depth: int = 0) -> Optional[str]:
        if depth > 4:
            return None
        if kind == "incident":
            incident = self.get_incident(entity_id)
            return incident.cluster if incident else None
        if kind == "proposal":
            proposal = self.get_proposal(entity_id)
            return self._cluster_of_entity("incident", proposal.incident_id) if proposal else None
        if kind == "dry_run":
            dry_run = self.get_dry_run(entity_id)
            return self._cluster_of_entity("proposal", dry_run.proposal_id) if dry_run else None
        if kind == "decision":
            decision = self.get_decision(entity_id)
            return self._cluster_of_entity("proposal", decision.proposal_id) if decision else None
        if kind == "promotion":
            promotion = self.get_promotion(entity_id)
            if not promotion:
                return None
            return self._cluster_of_entity("decision", promotion.decision_id, depth + 1)
        return None

    # ── Agent-BOM (append-only) ──
    @abstractmethod
    def append_agent_bom(self, make: Callable[[str], AgentBom]) -> AgentBom:
        """Store ``make(hash of the newest record)``. One caller at a time, so no two records
        follow the same one. ``make`` may run again and must not use the store."""

    @abstractmethod
    def agent_boms(self) -> list[AgentBom]:
        """Every record in the order it was written, oldest first."""

    # ── Users and credentials ──
    @abstractmethod
    def get_user(self, user_id: str) -> Optional[User]: ...

    @abstractmethod
    def get_user_by_username(self, username: str) -> Optional[User]: ...

    @abstractmethod
    def add_user(self, user: User, password_hash: Optional[str] = None) -> None:
        """Create or replace a user. A ``None`` hash keeps the stored one."""

    @abstractmethod
    def get_password_hash(self, user_id: str) -> Optional[str]: ...

    @abstractmethod
    def count_users(self) -> int: ...

    @abstractmethod
    def list_users(self) -> list[User]:
        """Every user, by username."""

    @abstractmethod
    def set_user_active(self, user_id: str, active: bool) -> None: ...

    @abstractmethod
    def is_user_active(self, user_id: str) -> bool:
        """False for a deactivated user. Their tokens stop working at once."""

    @abstractmethod
    def link_sso_identity(self, user_id: str, subject: str) -> None:
        """Remember which identity-provider subject (issuer + sub) signs in as this user."""

    @abstractmethod
    def get_user_by_sso_identity(self, subject: str) -> Optional[User]: ...

    @abstractmethod
    def end_user_sessions(self, user_id: str, before: float) -> None:
        """Tokens issued to this user before ``before`` (unix time) stop working."""

    @abstractmethod
    def sessions_valid_after(self, user_id: str) -> float: ...

    # ── Sessions ──
    @abstractmethod
    def revoke_token(self, jti: str, expires_at: float) -> bool:
        """Revoke a token id. True only for the caller that revoked it first."""

    @abstractmethod
    def is_token_revoked(self, jti: str) -> bool: ...

    # ── Deployment locks ──
    @abstractmethod
    def acquire_lock(self, key: str, owner: str, ttl_seconds: float) -> bool:
        """Take ``key`` for ``owner`` unless someone else holds an unexpired lock on it."""

    @abstractmethod
    def release_lock(self, key: str, owner: str) -> None:
        """Release ``key`` if ``owner`` still holds it."""

    @abstractmethod
    def get_lock_owner(self, key: str) -> Optional[str]: ...

    # ── SLA paging ──
    @abstractmethod
    def mark_paged(self, decision_id: str, paged_at: str) -> bool:
        """Record that on-call was paged for a decision. True only the first time."""

    @abstractmethod
    def page_delivered(self, decision_id: str) -> bool:
        """Whether the webhook acknowledged this delivery."""
        ...

    def unmark_paged(self, decision_id: str) -> None:
        """Remove a delivery record."""

    # ── Policy ──
    @abstractmethod
    def get_policy(self) -> Optional[Policy]: ...

    @abstractmethod
    def set_policy(self, policy: Policy, version: PolicyVersion) -> None: ...

    @abstractmethod
    def get_policy_history(self) -> list[PolicyVersion]:
        """Every policy version, oldest first."""

    # ── TFS history ──
    @abstractmethod
    def add_tfs_snapshot(self, snapshot: TwinFidelitySnapshot) -> None: ...

    @abstractmethod
    def get_tfs_history(self, limit: int = 100) -> list[TwinFidelitySnapshot]:
        """The latest ``limit`` snapshots, oldest first."""

    def get_latest_tfs(self) -> Optional[TwinFidelitySnapshot]:
        h = self.get_tfs_history(limit=1)
        return h[-1] if h else None

    # ── Sign-in throttling (shared by every replica) ──
    @abstractmethod
    def record_login_failure(self, username: str, at: float) -> None: ...

    @abstractmethod
    def count_login_failures(self, username: str, since: float) -> int: ...

    @abstractmethod
    def clear_login_failures(self, username: str) -> None: ...

    # ── Cross-replica mutual exclusion ──
    @contextmanager
    def exclusive(self, name: str) -> Iterator[None]:
        """Hold ``name`` against every other replica for the length of the block.

        Unlike ``acquire_lock`` it survives ``reset()`` and waits instead of failing. The default
        only covers this process; the SQL store holds a Postgres advisory lock.
        """
        with _local_lock(name):
            yield

    # ── Housekeeping ──
    @abstractmethod
    def counts(self) -> dict[str, int]: ...

    @abstractmethod
    def reset(self) -> None:
        """Delete everything. Only for tests and demo reseeding, never in production."""

    def ping(self) -> bool:
        return True


# Keys in an entry's ``after`` or ``before`` that point at what it is about.
_REFERENCE_KEYS = (
    ("incidentId", "incident"),
    ("proposalId", "proposal"),
    ("dryRunResultId", "dry_run"),
    ("decisionId", "decision"),
    ("promotionId", "promotion"),
)

_local_locks: dict[str, threading.Lock] = {}
_local_guard = threading.Lock()


def _local_lock(name: str) -> threading.Lock:
    with _local_guard:
        return _local_locks.setdefault(name, threading.Lock())


def in_window(value, since, until):
    from datetime import datetime, timezone

    if not (since or until):
        return True

    def utc(x):
        return x if x.tzinfo else x.replace(tzinfo=timezone.utc)

    at = utc(datetime.fromisoformat(value))
    return (since is None or utc(since) <= at) and (until is None or at <= utc(until))
