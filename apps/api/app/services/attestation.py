"""Signs an Agent-BOM for every promotion and anchors it where the database can't reach.

``attest`` runs inside ``promotion.promote``, after the audit entry and before production changes.
If it raises, nothing is applied. ``app.verify`` checks the result offline.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import uuid
from functools import lru_cache
from pathlib import Path
from typing import Any, Optional, Protocol

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import load_pem_private_key

from app.core.chain import canonical, digest, without
from app.core.config import settings
from app.db.store import store
from app.models.agent_bom import AgentBom
from app.models.audit import AuditEntry
from app.models.auth import User
from app.models.decision import Decision
from app.models.promotion import Promotion
from app.models.proposal import FixProposal
from app.services.audit import now_iso

logger = logging.getLogger(__name__)

# Demo fixes come from ``services/simulator.py`` and the seed data: a script, no model, no tools.
AGENT: dict[str, Any] = {"name": "twyn-simulator", "version": "1.0.0", "simulated": True}
MODEL: Optional[str] = None
TOOL_PERMISSIONS: list[str] = []

# What ``twyn_tools`` gives the agent. The fix tools only describe a change, they don't make one.
AGENT_TOOLS = [
    "custom_script",
    "patch_config",
    "query_cpu",
    "query_error_rate",
    "query_latency",
    "read_events",
    "read_logs",
    "read_pods",
    "read_rollout",
    "restart_pod",
    "rollback_deployment",
    "scale",
]


# ── Who proposed the fix ──


def _identity(agent: dict[str, Any], model: Optional[str] = None, tools: Any = ()) -> dict:
    return {"agent": agent, "model": model, "toolPermissions": list(tools)}


def describe_proposer(user: Optional[User]) -> dict[str, Any]:
    """Written into the chained ``proposal.created`` entry when a fix is submitted."""
    if user:
        return _identity({"name": "operator", "userId": user.id, "simulated": False})
    mode = os.getenv("TWYN_AGENT_MODE")
    if mode in ("ollama", "fixture"):
        from agent.graph import provenance

        agent = {"name": "twyn-agent", "version": "1.0.0", "simulated": mode == "fixture"}
        # Which prompt or rules, and which model build: what the agent really ran with.
        agent.update(provenance(mode))
        model = os.getenv("TWYN_AGENT_MODEL", "qwen3:1.7b") if mode == "ollama" else None
        return _identity(agent, model, AGENT_TOOLS)
    # It held the agent token, but runs elsewhere: we can't say which model or tools it has.
    return _identity({"name": "external-agent", "identified": False})


def proposer_of(proposal_id: str) -> dict[str, Any]:
    # ponytail: reads every proposal entry; give the store a lookup if there are thousands
    for entry in store.all_audit_entries("proposal"):
        if entry.entity_id == proposal_id and entry.action == "proposal.created":
            return (entry.after or {}).get("proposer") or _identity({"name": "unknown"})
    if os.getenv("TWYN_TWIN_BACKEND", "fake").lower() == "kube":
        return _identity({"name": "unknown"})  # the simulator never runs there
    return _identity(AGENT, MODEL, TOOL_PERMISSIONS)


# ── Signing ──


@lru_cache
def get_signer() -> Ed25519PrivateKey:
    if path := settings.ATTESTATION_KEY_FILE:
        key = load_pem_private_key(Path(path).read_bytes(), password=None)
        if not isinstance(key, Ed25519PrivateKey):
            raise ValueError(f"{path} is not an Ed25519 private key")
        return key
    logger.warning(
        "TWYN_ATTESTATION_KEY_FILE is not set: signing with a key that dies with this "
        "process, so nobody can verify these records later"
    )
    return Ed25519PrivateKey.generate()


def sign(record: dict[str, Any]) -> str:
    return get_signer().sign(canonical(without(record, "signature"))).hex()


# ── Anchoring ──


class Anchor(Protocol):
    """Somewhere outside the database that remembers how far both logs had got.

    Without it, deleting the newest records would leave a shorter but valid chain.
    """

    def publish(self, point: dict[str, str]) -> None: ...


class LocalAnchor:
    """Appends to a file, or to memory without one. Stands in for an on-chain anchor."""

    def __init__(self, path: str = "") -> None:
        self.path, self.points, self._mutex = path, [], threading.Lock()

    def publish(self, point: dict[str, str]) -> None:
        with self._mutex:
            self.points.append(point)
            if self.path:
                with open(self.path, "a") as f:
                    f.write(json.dumps(point) + "\n")
                    f.flush()
                    os.fsync(f.fileno())


@lru_cache
def get_anchor() -> Anchor:
    return LocalAnchor(settings.ANCHOR_FILE)


def reset() -> None:
    """Read the settings again (tests)."""
    get_signer.cache_clear()
    get_anchor.cache_clear()


# ── The record ──


def attest(
    promo: Promotion, decision: Decision, proposal: FixProposal, started: AuditEntry, key: str
) -> AgentBom:
    """Sign, store and anchor the Agent-BOM of a promotion that is about to be applied."""
    dry_run = store.get_dry_run(decision.dry_run_result_id)
    body = decision.model_dump(by_alias=True, mode="json")
    proposer = proposer_of(proposal.id)

    def make(prev: str) -> AgentBom:
        bom = AgentBom(
            id=f"bom-{uuid.uuid4().hex[:12]}",
            decisionId=decision.id,
            promotionId=promo.id,
            **proposer,
            change={
                "proposalId": proposal.id,
                "incidentId": proposal.incident_id,
                "deployment": key.removeprefix("deploy:"),
                "actionType": proposal.action_type.value,
                "actionPayload": proposal.action_payload,
            },
            twinEvidence=dry_run.model_dump(by_alias=True, mode="json") if dry_run else None,
            tfs={"score": decision.tfs_at_decision, "threshold": decision.threshold_at_decision},
            decision={k: body[k] for k in ("verdict", "reason", "decidedAt", "decidedBy")},
            auditHead=started.entry_hash,
            prevRecordHash=prev,
            issuedAt=now_iso(),
        )
        bom.signature = sign(bom.model_dump(by_alias=True, mode="json"))
        return bom

    bom = store.append_agent_bom(make)
    get_anchor().publish(
        {
            "auditHead": bom.audit_head,
            "recordHead": record_hash(bom),
            # The end of every tenant's audit chain, so none can be cut short unnoticed
            "auditHeads": store.audit_heads(),
            "anchoredAt": now_iso(),
        }
    )
    return bom


def record_hash(bom: AgentBom) -> str:
    return digest(bom.model_dump(by_alias=True, mode="json"))
