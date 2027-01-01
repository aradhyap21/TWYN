"""Dispatch locally. All observations and proposals still cross the authenticated API."""

import asyncio
import logging
import os
import uuid

import httpx
from twyn_tools.contracts import Target

from app.db.store import store
from app.models.incident import IncidentStatus
from app.twin.provider import backend

logger = logging.getLogger(__name__)
STOP = "Manual diagnosis required"
RETRY = "Diagnosis interrupted"


def mode_for(production: bool, simulator: bool) -> str:
    demo = not production and backend() == "fake"
    mode = os.getenv("TWYN_AGENT_MODE") or ("simulator" if demo and simulator else "off")
    if mode not in {"simulator", "fixture", "ollama", "off"}:
        raise ValueError("Unknown TWYN_AGENT_MODE")
    if not demo and mode in {"simulator", "fixture"}:
        raise ValueError("Demo diagnosis is disabled for production and Kubernetes")
    if mode in {"fixture", "ollama"}:
        if not os.getenv("TWYN_AGENT_TOKEN"):
            raise ValueError("Set TWYN_AGENT_TOKEN for agent submissions")
        if production and backend() != "kube":
            raise ValueError("Agent requires Kubernetes in production")
        if backend() == "kube" and not os.getenv("TWYN_AGENT_KUBECONFIG"):
            raise ValueError("Set TWYN_AGENT_KUBECONFIG for the read-only agent")
    return mode


async def dispatch(client, incident_id: str, model):
    from agent.graph import diagnose

    key, owner = f"diagnosis:{incident_id}", uuid.uuid4().hex
    if not store.acquire_lock(key, owner, 120):
        return
    try:
        inc = store.get_incident(incident_id)
        if not inc or inc.status != IncidentStatus.DIAGNOSING:
            return
        trace = inc.diagnosis.reasoning_trace if inc.diagnosis else []
        if any(step.action == STOP for step in trace):
            return

        async def post(path, body):
            if store.get_lock_owner(key) != owner:
                raise RuntimeError("Diagnosis lease expired")
            response = await client.post(f"/api/v1/incidents/{inc.id}/{path}", json=body)
            response.raise_for_status()

        async def report(action, observation, reasoning):
            await post(
                "diagnosis/steps", dict(action=action, observation=observation, reasoning=reasoning)
            )

        try:
            target = Target(
                service=inc.service,
                cluster=inc.cluster,
                namespace=os.getenv("TWYN_WORKLOAD_NAMESPACE", "production"),
            )
            if backend() == "kube":
                from twyn_tools.sources import cpu_cores

                cpu = await cpu_cores(target)
                if (cpu or 0) >= float(os.getenv("TWYN_CPU_ALERT_CORES", "0.18")):
                    await report(
                        STOP,
                        f"CPU saturation at {cpu:.3f} cores per busiest pod",
                        "Review demand, limits and recent releases before changing capacity.",
                    )
                    return
            proposal = await diagnose(target, model, report=report)
        except Exception as exc:
            # No raw model output, log text or provider credentials in exceptions on the feed.
            logger.warning("Diagnosis interrupted for %s (%s)", inc.id, type(exc).__name__)
            attempts = sum(step.action == RETRY for step in trace)
            await report(
                RETRY if attempts < 2 else STOP,
                "No fix submitted",
                "Check the model, tool access and incident target.",
            )
            return
        if proposal:
            await post("proposals", proposal)
        else:
            await report(STOP, "No supported remedy", "Review the evidence before proposing a fix.")
    finally:
        store.release_lock(key, owner)


async def run(app, mode):
    from agent.graph import offline, ollama
    from app.services import intake

    model = ollama if mode == "ollama" else offline
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://twyn.internal",
        headers={"X-Twyn-Agent-Token": os.environ["TWYN_AGENT_TOKEN"]},
    ) as client:
        while True:
            try:
                if backend() == "kube":
                    await intake.poll(client)
                for inc in store.all_incidents():
                    if backend() == "kube" and inc.cluster == os.getenv(
                        "TWYN_PROD_CLUSTER", "twyn-prod"
                    ):
                        await intake.evaluate(inc)
                    if inc.status != IncidentStatus.DIAGNOSING:
                        continue
                    if backend() == "kube" and inc.cluster != os.getenv(
                        "TWYN_PROD_CLUSTER", "twyn-prod"
                    ):
                        continue
                    try:
                        await dispatch(client, inc.id, model)
                    except Exception as exc:
                        logger.warning(
                            "Agent submission stopped for %s (%s)", inc.id, type(exc).__name__
                        )
            except Exception:
                logger.exception("Incident scan failed")
            await asyncio.sleep(5)
