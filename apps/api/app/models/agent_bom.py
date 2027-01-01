"""Agent-BOM: a signed record of one promotion. Who proposed it, on what evidence, who decided."""

from __future__ import annotations

from typing import Any, Optional

from pydantic import BaseModel, Field


class AgentBom(BaseModel):
    id: str
    decision_id: str = Field(alias="decisionId")
    promotion_id: str = Field(alias="promotionId")
    agent: dict[str, Any]
    model: Optional[str]  # None: no language model was involved
    tool_permissions: list[str] = Field(alias="toolPermissions")
    change: dict[str, Any]
    twin_evidence: Optional[dict[str, Any]] = Field(alias="twinEvidence")  # the dry-run, if any
    tfs: dict[str, float]
    decision: dict[str, Any]
    audit_head: str = Field(alias="auditHead")  # hash of this promotion's first audit entry
    prev_record_hash: str = Field(alias="prevRecordHash")
    issued_at: str = Field(alias="issuedAt")
    signature: str = ""  # Ed25519, hex, over the canonical JSON of everything above

    model_config = {"populate_by_name": True}
