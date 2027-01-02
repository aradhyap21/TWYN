"""The model picks a remedy. Only trusted code supplies the target and parameters."""

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Action = Literal["restart_pod", "rollback_deployment", "scale", "patch_config", "custom_script"]
NAME = r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$"


class Target(BaseModel):
    model_config = ConfigDict(frozen=True)
    service: str = Field(pattern=NAME, max_length=63)
    namespace: str = Field(pattern=NAME, max_length=63)
    cluster: str = Field(min_length=1, max_length=128)


class Runbook(BaseModel):
    """A script a person has reviewed, named in a trusted file. The model never writes one."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    id: str = Field(pattern=NAME, max_length=63)
    summary: str = Field(min_length=3, max_length=200)
    services: tuple[str, ...] = Field(min_length=1)
    causes: tuple[str, ...] = Field(min_length=1)
    script: str = Field(min_length=1, max_length=65536)

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.script.encode()).hexdigest()


def runbooks() -> dict[str, Runbook]:
    """Reviewed runbooks from ``TWYN_AGENT_RUNBOOKS``, a JSON list. Missing or unreadable: none."""
    path = os.getenv("TWYN_AGENT_RUNBOOKS")
    if not path:
        return {}
    try:
        items = json.loads(Path(path).expanduser().read_text())
        books = [Runbook.model_validate(item) for item in items]
    except (OSError, ValueError, TypeError):
        return {}
    return {book.id: book for book in books}


def runbook_for(target: Target, cause: str) -> Runbook | None:
    """The single reviewed runbook for this service and cause. Two or more is ambiguous."""
    found = [b for b in runbooks().values() if target.service in b.services and cause in b.causes]
    return found[0] if len(found) == 1 else None


def action_payload(target: Target, action: Action, replicas: int, cause: str | None = None) -> dict:
    payload = {"deployment": target.service, "namespace": target.namespace}
    match action:
        case "scale":
            if type(replicas) is not int or not 1 <= replicas < 10:
                raise ValueError("Cannot safely increase replicas")
            payload["targetReplicas"] = replicas + 1
        case "patch_config":
            payload.update(configMap=f"{target.service}-config", data={"LOG_LEVEL": "info"})
        case "restart_pod" | "rollback_deployment":
            pass  # No image override. Rollback selects the previous revision.
        case "custom_script":
            book = runbook_for(target, cause or "")
            if not book:
                raise ValueError("No reviewed runbook for this service and cause")
            # A reviewer approves this exact script. A changed file no longer matches.
            payload.update(runbook=book.id, summary=book.summary, sha256=book.sha256)
        case _:
            raise ValueError("Unsupported remedy")
    return payload


def twinnable(
    target: Target,
    action: Action,
    payload: dict,
    replicas: int,
    external_effect: bool,
    cause: str | None = None,
) -> bool:
    if payload != action_payload(target, action, replicas, cause):
        raise ValueError("Tool returned an unexpected target or parameters")
    if action == "custom_script":
        return False  # A script's effects cannot be replayed in the twin. A person decides.
    # A restart can replay queued external work. Unknown workloads default to review.
    return reviewed(target.service) and not external_effect


def reviewed(service: str) -> bool:
    approved = os.getenv("TWYN_AGENT_TWINNABLE_SERVICES", "").split(",")
    sensitive = re.search(r"pay|bill|charge|email|mail|notif|sms|webhook|refund", service)
    return service in approved and not sensitive
