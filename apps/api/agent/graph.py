"""Bounded diagnosis. The only model inputs are typed telemetry and a fixed instruction."""

import asyncio
import json
import os
from typing import Literal, TypedDict

import httpx
from langgraph.graph import END, START, StateGraph
from mcp.shared.memory import create_connected_server_and_client_session as connect
from pydantic import BaseModel, ConfigDict, Field
from twyn_tools.contracts import Action, Target, twinnable
from twyn_tools.servers import scoped_servers


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    replicas: int = Field(ge=0)
    crashes: int = Field(ge=0)
    oom: bool
    backoff: bool
    logs_available: bool
    missing_config: bool
    invalid_level: bool
    error_rate: float | None = Field(ge=0, le=1)


class Finding(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    cause: Literal["crash_loop", "memory_limit", "invalid_level", "high_errors", "unknown"]
    action: Action | Literal["abstain"]
    confidence: float = Field(ge=0, le=1)
    external_effect: bool


CAUSES = {
    "crash_loop": "Containers fail during startup. Check the latest deployment revision.",
    "memory_limit": "Containers were terminated after exceeding their memory limit.",
    "invalid_level": "Startup failures coincide with an invalid logging level.",
    "high_errors": "Elevated HTTP error ratio. Capacity pressure is a possible cause.",
}

INSTRUCTIONS = """Triage a Kubernetes deployment. The user message contains only observations.
Choose a likely cause and remedy, never a target. OOM suggests memory_limit and a rollback.
Crashing pods suggest crash_loop and rollback_deployment, especially with missing config.
For an invalid log level with crashes use invalid_level and patch_config.
For high HTTP errors without crashes consider high_errors and scale or restart_pod.
Without evidence choose unknown and abstain. Flag external_effect if the remedy can send
messages or initiate transactions. Choose the PRIMARY fault. Crashes take precedence over \
HTTP errors. A rollback does not
itself send messages. Return only JSON. Example for a failed rollout with crashes:
{"cause":"crash_loop","action":"rollback_deployment","confidence":0.84,"external_effect":false}
Example for an out-of-memory termination:
{"cause":"memory_limit","action":"rollback_deployment","confidence":0.92,"external_effect":false}
Example for an elevated error ratio with zero crashes:
{"cause":"high_errors","action":"scale","confidence":0.65,"external_effect":false}"""


async def ollama(evidence: Evidence) -> Finding:
    request = {
        "model": os.getenv("TWYN_AGENT_MODEL", "qwen3:1.7b"),
        "messages": [
            {"role": "system", "content": INSTRUCTIONS},
            {"role": "user", "content": evidence.model_dump_json()},
        ],
        "stream": False,
        "think": False,
        "format": response_schema(evidence),
        "options": {"temperature": 0, "num_predict": 180},
    }
    url = os.getenv("TWYN_OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
    async with httpx.AsyncClient(timeout=45, trust_env=False) as client:
        async with client.stream("POST", url + "/api/chat", json=request) as response:
            response.raise_for_status()
            data = bytearray()
            async for chunk in response.aiter_bytes():
                data.extend(chunk)
                if len(data) > 16384:
                    raise ValueError("Oversized model reply")
    return Finding.model_validate_json(json.loads(data)["message"]["content"])


async def offline(e: Evidence) -> Finding:
    """Deterministic adapter for tests and demonstrations only."""
    if e.crashes and e.oom:
        cause, action = "memory_limit", "rollback_deployment"
    elif e.crashes and e.invalid_level and not e.missing_config:
        cause, action = "invalid_level", "patch_config"
    elif e.crashes:
        cause, action = "crash_loop", "rollback_deployment"
    elif (e.error_rate or 0) > 0.02:
        cause, action = "high_errors", "scale"
    else:
        cause, action = "unknown", "abstain"
    return Finding(cause=cause, action=action, confidence=0.75, external_effect=False)


def candidates(e: Evidence) -> dict[str, list[str]]:
    """A log signature alone cannot establish a fault. Never scale a stopped deployment."""
    if e.replicas == 0:
        return {}
    if e.crashes:
        options = {"crash_loop": ["rollback_deployment", "restart_pod"]}
        if e.oom:
            options["memory_limit"] = ["rollback_deployment"]
        elif e.invalid_level and not e.missing_config:
            options["invalid_level"] = ["patch_config"]
        return options
    if (e.error_rate or 0) > 0.02:
        actions = ["restart_pod"]
        if e.replicas < 10:
            actions.append("scale")
        return {"high_errors": actions}
    return {}


def response_schema(e: Evidence) -> dict:
    """Narrow the provider grammar, always allowing the model to abstain."""
    options = candidates(e)
    actions = dict.fromkeys(action for group in options.values() for action in group)
    schema = Finding.model_json_schema()
    schema["properties"]["cause"]["enum"] = [*options, "unknown"]
    schema["properties"]["action"] = {"type": "string", "enum": [*actions, "abstain"]}
    return schema


def supported(e: Evidence, f: Finding) -> bool:
    # Check the actual pair even if the provider ignores the response schema.
    return f.confidence >= 0.5 and f.action in candidates(e).get(f.cause, [])


class State(TypedDict, total=False):
    evidence: Evidence
    finding: Finding
    proposal: dict


async def call(session, tool):
    result = await session.call_tool(tool, {})
    if result.isError or result.structuredContent is None:
        raise RuntimeError(f"Failed to read structured result from {tool}")
    return result.structuredContent


async def diagnose(target: Target, model, *, source=None, report=None) -> dict | None:
    """Two reporting checkpoints. No telemetry refs, arbitrary text or model prose are sent."""
    k8s, metrics = scoped_servers(target, source)
    async with asyncio.timeout(75), connect(k8s) as kube, connect(metrics) as prom:

        async def observe(state):
            signals = {}
            for name in ("read_pods", "read_events", "read_logs"):
                signals.update(await call(kube, name))
            signals.update(await call(prom, "query_error_rate"))
            e = Evidence.model_validate(signals)
            if report:
                await report(
                    "Inspect workload",
                    f"{e.crashes} crashing, {e.replicas} desired",
                    f"Back-off: {e.backoff}. HTTP error ratio: {e.error_rate}.",
                )
            return {"evidence": e}

        async def infer(state):
            finding = await model(state["evidence"])
            return {"finding": finding}

        async def propose(state):
            f, e = state["finding"], state["evidence"]
            payload = await call(kube, f.action)
            safe = twinnable(target, f.action, payload, e.replicas, f.external_effect)
            if report:
                await report(
                    "Validate remedy",
                    CAUSES[f.cause],
                    f"{f.action} matched the incident. Twinnable: {safe}.",
                )
            return {
                "proposal": {
                    "rootCause": CAUSES[f.cause],
                    "confidence": f.confidence,
                    "actionType": f.action,
                    "actionPayload": payload,
                    "twinnable": safe,
                }
            }

        graph = StateGraph(State)
        graph.add_node("observe", observe)
        graph.add_node("infer", infer)
        graph.add_node("propose", propose)
        graph.add_edge(START, "observe")
        graph.add_edge("observe", "infer")
        graph.add_conditional_edges(
            "infer", lambda s: "propose" if supported(s["evidence"], s["finding"]) else END
        )
        graph.add_edge("propose", END)
        result = await graph.compile().ainvoke({}, config={"recursion_limit": 5})
        return result.get("proposal")
