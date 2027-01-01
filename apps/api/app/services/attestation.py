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
from app.models.decision import Decision
from app.models.promotion import Promotion
from app.models.proposal import FixProposal
from app.services.audit import now_iso

logger = logging.getLogger(__name__)

# What proposes fixes today is ``services/simulator.py``: a script, with no model and no tools.
# The real agent (E1) replaces these three values.
AGENT: dict[str, Any] = {"name": "twyn-simulator", "version": "1.0.0", "simulated": True}
MODEL: Optional[str] = None
TOOL_PERMISSIONS: list[str] = []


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

    def make(prev: str) -> AgentBom:
        bom = AgentBom(
            id=f"bom-{uuid.uuid4().hex[:12]}",
            decisionId=decision.id,
            promotionId=promo.id,
            agent=AGENT,
            model=MODEL,
            toolPermissions=TOOL_PERMISSIONS,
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
            "anchoredAt": now_iso(),
        }
    )
    return bom


def record_hash(bom: AgentBom) -> str:
    return digest(bom.model_dump(by_alias=True, mode="json"))
