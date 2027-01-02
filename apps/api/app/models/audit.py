"""Audit entry models — PRD §6."""

from __future__ import annotations

from enum import Enum
from typing import Any, Optional, Union

from pydantic import BaseModel, Field, model_serializer


class AuditEntityType(str, Enum):
    INCIDENT = "incident"
    PROPOSAL = "proposal"
    DRY_RUN = "dry_run"
    DECISION = "decision"
    PROMOTION = "promotion"
    POLICY_CHANGE = "policy_change"
    USER = "user"


class AuditActor(BaseModel):
    user_id: str = Field(alias="userId")

    model_config = {"populate_by_name": True}


class AuditEntry(BaseModel):
    id: str
    entity_type: AuditEntityType = Field(alias="entityType")
    entity_id: str = Field(alias="entityId")
    actor: Union[str, AuditActor]  # "system" or {userId}
    action: str
    before: Optional[dict[str, Any]] = None
    after: Optional[dict[str, Any]] = None
    timestamp: str
    # Set by the store when it appends the entry (app.core.chain).
    prev_hash: Optional[str] = Field(default=None, alias="prevHash")
    entry_hash: Optional[str] = Field(default=None, alias="entryHash")
    # The cluster whose chain this entry is in, set by the store. None: the global chain (users,
    # policy, and every entry written before the log was partitioned). Each tenant's entries
    # form a hash chain of their own, so writers for different clusters never wait on each other.
    tenant: Optional[str] = None

    model_config = {"populate_by_name": True}

    @model_serializer(mode="wrap")
    def _global_entries_have_no_tenant(self, handler):  # type: ignore[no-untyped-def]
        # Leaves global entries byte-for-byte as they were hashed before tenants existed.
        data = handler(self)
        if isinstance(data, dict) and data.get("tenant") is None:
            data.pop("tenant", None)
        return data
