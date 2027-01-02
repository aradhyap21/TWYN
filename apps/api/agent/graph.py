"""Bounded diagnosis. The only model inputs are typed telemetry and a fixed instruction."""

import asyncio
import hashlib
import inspect
import json
import os
from typing import Literal, TypedDict

import httpx
from langgraph.graph import END, START, StateGraph
from mcp.shared.memory import create_connected_server_and_client_session as connect
from pydantic import BaseModel, ConfigDict, Field
from twyn_tools.contracts import Action, Target, runbook_for, twinnable
from twyn_tools.servers import scoped_servers

Cause = Literal[
    "crash_loop",
    "memory_limit",
    "invalid_level",
    "high_errors",
    "cpu_saturation",
    "latency_regression",
]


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
    cpu_cores: float | None = Field(default=None, ge=0)
    cpu_saturated: bool = False
    latency_p99_ms: float | None = Field(default=None, ge=0)
    latency_regressed: bool = False
    has_previous_release: bool = True
    recent_release: bool = False
    # Causes with a reviewed runbook for this service, from the operator's trusted catalog.
    runbooks: list[Cause] = Field(default_factory=list)


class Finding(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    cause: Cause | Literal["unknown"]
    action: Action | Literal["abstain"]
    confidence: float = Field(ge=0, le=1)
    external_effect: bool
    # The model's own short explanation. Its input holds no log text, so no attacker text.
    rationale: str = Field(default="", max_length=600)


CAUSES = {
    "crash_loop": "Containers fail during startup. Check the latest deployment revision.",
    "memory_limit": "Containers were terminated after exceeding their memory limit.",
    "invalid_level": "Startup failures coincide with an invalid logging level.",
    "high_errors": "Elevated HTTP error ratio. Capacity pressure is a possible cause.",
    "cpu_saturation": "Pods are saturating their CPU. A recent release or demand is the cause.",
    "latency_regression": "Response latency is above its objective. Check the latest release.",
}

INSTRUCTIONS = """Triage a Kubernetes deployment. The user message contains only observations.
Choose a likely cause and remedy, never a target. OOM suggests memory_limit and a rollback.
Crashing pods suggest crash_loop and rollback_deployment, especially with missing config.
For an invalid log level with crashes use invalid_level and patch_config.
Without crashes, cpu_saturated suggests cpu_saturation and latency_regressed suggests
latency_regression. If recent_release is true, the new release is the likely cause, so
prefer rollback_deployment. Without a recent release, demand is the likely cause: prefer
custom_script when the cause is listed in runbooks (a reviewed runbook a person approves),
otherwise scale. CPU saturation often causes latency and errors, so prefer cpu_saturation
when both are present. For high HTTP errors without crashes consider high_errors and scale
or restart_pod. Without evidence choose unknown and abstain. Flag external_effect if the
remedy can send messages or initiate transactions. Choose the PRIMARY fault. Crashes take
precedence over everything else. A rollback does not itself send messages.
In rationale, explain in at most three short sentences which observations support the
cause, which other causes you ruled out and why this remedy fits. Return only JSON.
Example for a failed rollout with crashes:
{"cause":"crash_loop","action":"rollback_deployment","confidence":0.84,"external_effect":false,
"rationale":"1 of 3 pods crash at startup with back-off and a missing config key. No OOM, so \
memory is ruled out. The previous revision was healthy, so roll back."}
Example for CPU saturation right after a release:
{"cause":"cpu_saturation","action":"rollback_deployment","confidence":0.8,\
"external_effect":false,"rationale":"CPU is above its limit with no crashes. A release rolled \
out minutes ago, so the new code is the likely cause rather than demand. Roll back."}
Example for an elevated error ratio with zero crashes:
{"cause":"high_errors","action":"scale","confidence":0.65,"external_effect":false,
"rationale":"No crashes, CPU and latency are normal, but 18% of requests fail. Add a replica."}"""


# Model builds seen on the Ollama server, by name: the digest of the weights actually served.
_builds: dict[str, str] = {}


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def provenance(mode: str) -> dict:
    """What the in-process agent ran with, for the signed Agent-BOM."""
    if mode == "fixture":
        rules = inspect.getsource(offline) + inspect.getsource(candidates)
        return {"rulesSha256": sha256(rules)}
    name = os.getenv("TWYN_AGENT_MODEL", "qwen3:1.7b")
    return {
        # The fixed instruction. The per-incident schema only narrows it to the allowed pairs.
        "promptSha256": sha256(INSTRUCTIONS),
        "schemaSha256": sha256(json.dumps(Finding.model_json_schema(), sort_keys=True)),
        "modelDigest": _builds.get(name),  # None: the server never said which build it served
    }


async def learn_build(client: httpx.AsyncClient, url: str, name: str) -> None:
    """Best effort: ask the server for the digest of the model it serves under this name."""
    if name in _builds:
        return
    try:
        response = await client.get(url + "/api/tags")
        response.raise_for_status()
        names = {name, name + ":latest"}
        for item in response.json().get("models") or []:
            if item.get("name") in names or item.get("model") in names:
                digest = str(item.get("digest", ""))
                if digest and len(digest) <= 128:
                    _builds[name] = digest
                return
    except (httpx.HTTPError, ValueError, AttributeError):
        return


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
        "options": {"temperature": 0, "num_predict": 400},
    }
    url = os.getenv("TWYN_OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
    timeout = float(os.getenv("TWYN_OLLAMA_TIMEOUT_SECONDS", "45"))
    async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
        async with client.stream("POST", url + "/api/chat", json=request) as response:
            response.raise_for_status()
            data = bytearray()
            async for chunk in response.aiter_bytes():
                data.extend(chunk)
                if len(data) > 16384:
                    raise ValueError("Oversized model reply")
        await learn_build(client, url, request["model"])
    return Finding.model_validate_json(json.loads(data)["message"]["content"])


async def offline(e: Evidence) -> Finding:
    """Deterministic adapter for tests and demonstrations only."""
    options = candidates(e)
    release = "a release rolled out recently" if e.recent_release else "no recent release"
    if e.crashes and e.oom:
        cause, action = "memory_limit", "rollback_deployment"
        why = f"{e.crashes} pod(s) crash and were OOM-killed, so roll back the release."
    elif e.crashes and e.invalid_level and not e.missing_config:
        cause, action = "invalid_level", "patch_config"
        why = "Pods crash and the logs flag an invalid log level, so reset the level."
    elif e.crashes:
        cause, action = "crash_loop", "rollback_deployment"
        why = f"{e.crashes} pod(s) crash at startup without OOM, so roll back the release."
    elif "cpu_saturation" in options or "latency_regression" in options:
        cause = "cpu_saturation" if "cpu_saturation" in options else "latency_regression"
        seen = (
            f"CPU at {e.cpu_cores} cores"
            if cause == "cpu_saturation"
            else f"p99 latency at {e.latency_p99_ms} ms"
        )
        action = next(
            a for a in ("rollback_deployment", "custom_script", "scale") if a in options[cause]
        )
        why = f"No crashes, {seen} and {release}, so {action}."
    elif "high_errors" in options:
        cause, action = (
            "high_errors",
            "scale" if "scale" in options["high_errors"] else "restart_pod",
        )
        why = f"No crashes, CPU and latency normal, error ratio {e.error_rate}, so {action}."
    else:
        cause, action = "unknown", "abstain"
        why = "No observation supports a known cause, so abstain."
    return Finding(
        cause=cause, action=action, confidence=0.75, external_effect=False, rationale=why
    )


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
    else:
        options = {}
        growable = e.replicas < 10
        for cause, seen in (
            ("cpu_saturation", e.cpu_saturated),
            ("latency_regression", e.latency_regressed),
        ):
            if seen:
                options[cause] = [
                    *(["rollback_deployment"] if e.recent_release else []),
                    *(["scale"] if growable else []),
                ]
        if (e.error_rate or 0) > 0.02:
            options["high_errors"] = ["restart_pod", *(["scale"] if growable else [])]
    for cause in e.runbooks:
        if cause in options:
            options[cause].append("custom_script")
    return {cause: actions for cause, actions in options.items() if actions}


def response_schema(e: Evidence) -> dict:
    """Narrow the provider grammar, always allowing the model to abstain."""
    options = candidates(e)
    actions = dict.fromkeys(action for group in options.values() for action in group)
    schema = Finding.model_json_schema()
    schema["properties"]["cause"] = {"type": "string", "enum": [*options, "unknown"]}
    schema["properties"]["action"] = {"type": "string", "enum": [*actions, "abstain"]}
    schema["required"] = [*schema.get("required", []), "rationale"]
    return schema


def supported(e: Evidence, f: Finding) -> bool:
    # Check the actual pair even if the provider ignores the response schema.
    return f.confidence >= 0.5 and f.action in candidates(e).get(f.cause, [])


def plain(text: str, limit: int = 400) -> str:
    """Model prose for the dashboard: printable, one line, bounded."""
    text = "".join(ch if ch.isprintable() else " " for ch in text)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def yes(flag: bool) -> str:
    return "yes" if flag else "no"


class State(TypedDict, total=False):
    evidence: Evidence
    finding: Finding
    proposal: dict


async def call(session, tool, arguments=None):
    result = await session.call_tool(tool, arguments or {})
    if result.isError or result.structuredContent is None:
        raise RuntimeError(f"Failed to read structured result from {tool}")
    return result.structuredContent


def hypotheses(e: Evidence) -> str:
    options = candidates(e)
    if not options:
        return "No known cause fits these observations."
    return "; ".join(f"{cause}: {', '.join(actions)}" for cause, actions in options.items())


async def diagnose(target: Target, model, *, source=None, report=None) -> dict | None:
    """Reports each observation, the model's reasoning and the check of its answer.

    No telemetry refs, log text or other untrusted text is sent. Model prose is only shown.
    """
    k8s, metrics = scoped_servers(target, source)

    async def note(action, observation, reasoning=""):
        if report:
            await report(action, plain(observation), plain(reasoning))

    async with asyncio.timeout(75), connect(k8s) as kube, connect(metrics) as prom:

        async def observe(state):
            signals = {}
            for name in ("read_pods", "read_events", "read_rollout"):
                signals.update(await call(kube, name))
            await note(
                "Inspect workload",
                f"{signals['crashes']} crashing, {signals['replicas']} desired",
                f"OOM-killed: {yes(signals['oom'])}. Back-off: {yes(signals['backoff'])}. "
                f"Recent release: {yes(signals['recent_release'])}.",
            )
            signals.update(await call(kube, "read_logs"))
            await note(
                "Read logs",
                "Logs available" if signals["logs_available"] else "No logs yet",
                f"Missing config key: {yes(signals['missing_config'])}. "
                f"Invalid log level: {yes(signals['invalid_level'])}. Log text is not kept.",
            )
            for name in ("query_error_rate", "query_cpu", "query_latency"):
                signals.update(await call(prom, name))
            signals["runbooks"] = sorted(c for c in CAUSES if runbook_for(target, c) is not None)
            e = Evidence.model_validate(signals)
            await note(
                "Query metrics",
                f"HTTP error ratio {e.error_rate}, CPU {e.cpu_cores} cores, "
                f"p99 latency {e.latency_p99_ms} ms",
                f"CPU saturated: {yes(e.cpu_saturated)}. "
                f"Latency above objective: {yes(e.latency_regressed)}.",
            )
            await note("Form hypotheses", hypotheses(e), "Only these pairs can be proposed.")
            return {"evidence": e}

        async def infer(state):
            finding = await model(state["evidence"])
            await note(
                "Model reasoning",
                f"{finding.cause} → {finding.action} (confidence {finding.confidence:.2f})",
                finding.rationale or "The model gave no explanation.",
            )
            return {"finding": finding}

        async def reject(state):
            f, e = state["finding"], state["evidence"]
            why = (
                "Confidence is below 0.5."
                if f.confidence < 0.5 and f.action != "abstain"
                else "The model abstained."
                if f.action == "abstain"
                else f"{f.action} is not a remedy for {f.cause} with this evidence."
            )
            await note("Reject diagnosis", f"No fix from {f.cause}", why + " " + hypotheses(e))
            return {}

        async def propose(state):
            f, e = state["finding"], state["evidence"]
            args = {"cause": f.cause} if f.action == "custom_script" else None
            payload = await call(kube, f.action, args)
            safe = twinnable(target, f.action, payload, e.replicas, f.external_effect, f.cause)
            await note(
                "Validate remedy",
                CAUSES[f.cause],
                f"{f.action} matched the incident. Twinnable: {safe}."
                + (" A person must approve this runbook." if f.action == "custom_script" else ""),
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
        graph.add_node("reject", reject)
        graph.add_edge(START, "observe")
        graph.add_edge("observe", "infer")
        graph.add_conditional_edges(
            "infer",
            lambda s: "propose" if supported(s["evidence"], s["finding"]) else "reject",
        )
        graph.add_edge("propose", END)
        graph.add_edge("reject", END)
        result = await graph.compile().ainvoke({}, config={"recursion_limit": 6})
        return result.get("proposal")
