"""The model picks a remedy. Only trusted code supplies the target and parameters."""

import os
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Action = Literal["restart_pod", "rollback_deployment", "scale", "patch_config"]
NAME = r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$"


class Target(BaseModel):
    model_config = ConfigDict(frozen=True)
    service: str = Field(pattern=NAME, max_length=63)
    namespace: str = Field(pattern=NAME, max_length=63)
    cluster: str = Field(min_length=1, max_length=128)


def action_payload(target: Target, action: Action, replicas: int) -> dict:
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
        case _:
            raise ValueError("Unsupported remedy")
    return payload


def twinnable(
    target: Target, action: Action, payload: dict, replicas: int, external_effect: bool
) -> bool:
    if payload != action_payload(target, action, replicas):
        raise ValueError("Tool returned an unexpected target or parameters")
    # A restart can replay queued external work. Unknown workloads default to review.
    return reviewed(target.service) and not external_effect


def reviewed(service: str) -> bool:
    approved = os.getenv("TWYN_AGENT_TWINNABLE_SERVICES", "").split(",")
    sensitive = re.search(r"pay|bill|charge|email|mail|notif|sms|webhook|refund", service)
    return service in approved and not sensitive
