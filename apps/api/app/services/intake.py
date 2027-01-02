"""Opt-in polling for the paired namespace. SQL incidents are the durable work queue."""

import asyncio
import logging
import os

from twyn_tools.contracts import Target
from twyn_tools.sources import Kubernetes, cpu_cores

from app.db.store import store
from app.models.incident import IncidentStatus
from app.services import remediation
from app.services.promotion import PromotionRefused

log = logging.getLogger(__name__)


def active_signal(target: Target, signal: str) -> bool:
    incidents, _ = store.list_incidents(
        service=target.service, cluster=target.cluster, page_size=10**9
    )
    return any(
        f"monitor:{signal}" in incident.raw_telemetry_refs
        and incident.status
        not in (IncidentStatus.RESOLVED, IncidentStatus.REJECTED, IncidentStatus.FAILED)
        for incident in incidents
    )


async def observe(client, service):
    target = Target(
        service=service,
        cluster=os.getenv("TWYN_PROD_CLUSTER", "twyn-prod"),
        namespace=os.getenv("TWYN_WORKLOAD_NAMESPACE", "production"),
    )
    source = Kubernetes(target)
    pods = await asyncio.to_thread(source.pods)
    if not source.revision:
        return
    if pods["crashes"]:
        signal = "startup"
    elif (await cpu_cores(target) or 0) >= float(os.getenv("TWYN_CPU_ALERT_CORES", "0.18")):
        signal = "cpu"
    elif (await source.latency_p99_ms() or 0) > float(os.getenv("TWYN_LATENCY_SLO_MS", "500")):
        signal = "latency"
    elif (await source.metric() or 0) > 0.02:
        signal = "errors"
    else:
        return
    # A rolling repair changes the deployment generation while the previous
    # pods can still contribute to the metrics window. Keep one open handoff.
    if active_signal(target, signal):
        return
    key = f"{target.namespace}/{source.revision}/{signal}"
    result = await client.post(
        "/api/v1/incidents",
        json={
            "alertId": key,
            "service": service,
            "cluster": target.cluster,
            "severity": "P1",
            "triggerSource": "alert",
            "rawTelemetryRefs": [f"monitor:{signal}"],
        },
    )
    if result.status_code != 409:
        result.raise_for_status()


async def poll(client):
    for service in filter(None, os.getenv("TWYN_MONITOR_SERVICES", "").split(",")):
        try:
            await observe(client, service.strip())
        except Exception as exc:
            log.warning("Could not sample %s (%s)", service, type(exc).__name__)


async def evaluate(inc):
    """Separate policy worker. Only trusted operators can opt in to automatic evaluation."""
    if inc.status != IncidentStatus.PROPOSAL_READY or not inc.diagnosis:
        return
    proposal = store.get_proposal(inc.diagnosis.proposal_id)
    if not proposal or proposal.incident_id != inc.id:
        return
    if proposal.twinnable and os.getenv("TWYN_AUTO_EVALUATE", "false").lower() != "true":
        return
    try:
        key = await remediation.begin(proposal, inc, None)
    except PromotionRefused:
        return
    remediation.start_dry_run_job(proposal, inc, None, key)
