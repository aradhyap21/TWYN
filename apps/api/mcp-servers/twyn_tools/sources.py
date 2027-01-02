"""Namespaced read adapters. No API credentials or free-form queries come from the model."""

import asyncio
import math
import os
from dataclasses import dataclass
from functools import cached_property

from app.twin.kube import CRASH_REASONS, KubeClients
from app.twin.prometheus import PrometheusClient
from twyn_tools.contracts import Target


@dataclass
class Fixture:
    replicas: int = 3
    crashes: int = 1
    oom: bool = False
    backoff: bool = True
    log: str = "fatal: config key DATABASE_URL missing"
    error_rate: float | None = 0.18

    def pods(self):
        return dict(replicas=self.replicas, crashes=self.crashes, oom=self.oom)

    def logs(self):
        return self.log

    def events(self):
        return dict(backoff=self.backoff)

    async def metric(self):
        return self.error_rate


class Kubernetes:
    def __init__(self, target: Target):
        if target.cluster != os.getenv("TWYN_PROD_CLUSTER", "twyn-prod"):
            raise ValueError("Unmanaged cluster")
        path = os.environ["TWYN_AGENT_KUBECONFIG"]
        if not path:
            raise ValueError("A read-only agent kubeconfig is required")
        self.target = target
        self.clients = KubeClients(
            {target.cluster: os.getenv("TWYN_PROD_CONTEXT", "kind-twyn-prod")},
            {target.cluster: os.path.expanduser(path)},
        )

    @cached_property
    def core(self):
        return self.clients.core(self.target.cluster)

    @cached_property
    def inventory(self):
        t = self.target
        dep = self.clients.apps(t.cluster).read_namespaced_deployment(
            t.service, t.namespace, _request_timeout=5
        )
        self.revision = getattr(getattr(dep, "metadata", None), "generation", None)
        if (
            dep.spec.selector.match_labels != {"app": t.service}
            or dep.spec.selector.match_expressions
        ):
            raise ValueError("Expected Twyn workload selector")
        pods = self.core.list_namespaced_pod(
            t.namespace, label_selector=f"app={t.service}", limit=100, _request_timeout=5
        ).items
        return dep.spec.replicas, [p for p in pods if not p.metadata.deletion_timestamp]

    def pods(self):
        replicas, pods = self.inventory
        crashed = 0
        oom = False
        for pod in pods:
            reasons = set()
            for c in pod.status.container_statuses or []:
                if c.ready:
                    continue
                if getattr(c.state, "terminated", None):
                    reasons.add(c.state.terminated.reason)
                if c.state and c.state.waiting:
                    reasons.add(c.state.waiting.reason)
                if c.last_state and c.last_state.terminated:
                    reasons.add(c.last_state.terminated.reason)
            crashed += bool(reasons & CRASH_REASONS)
            oom |= "OOMKilled" in reasons
        return dict(replicas=replicas, crashes=crashed, oom=oom)

    def logs(self):
        from kubernetes.client.exceptions import ApiException

        pods = self.inventory[1]
        if not pods:
            return None

        def priority(pod):
            # Early in a rolling failure both healthy and failed pods can have zero restarts.
            statuses = pod.status.container_statuses or []
            return (
                any(
                    not c.ready
                    and (
                        getattr(c.state, "terminated", None)
                        or getattr(getattr(c.state, "waiting", None), "reason", "") in CRASH_REASONS
                    )
                    for c in statuses
                ),
                sum(c.restart_count or 0 for c in statuses),
            )

        pod = max(pods, key=priority)
        try:
            return self.core.read_namespaced_pod_log(
                pod.metadata.name,
                self.target.namespace,
                tail_lines=40,
                limit_bytes=4096,
                _request_timeout=5,
            )
        except ApiException:
            return None  # A starting pod may have no logs yet.

    def events(self):
        names = {p.metadata.name for p in self.inventory[1]}
        events = self.core.list_namespaced_event(
            self.target.namespace, field_selector="reason=BackOff", limit=100, _request_timeout=5
        ).items
        return {"backoff": any(e.involved_object.name in names for e in events)}

    async def metric(self):
        url = os.getenv("TWYN_PROD_PROMETHEUS_URL")
        if not url:
            return None
        return await PrometheusClient(url).scalar(
            os.getenv("TWYN_ERROR_RATE_QUERY"),
            {"deployment": self.target.service, "namespace": self.target.namespace},
        )


async def cpu_cores(target):
    url = os.getenv("TWYN_PROD_PROMETHEUS_URL")
    if url:
        return await PrometheusClient(url).scalar(
            os.getenv("TWYN_CPU_QUERY"),
            {"deployment": target.service, "namespace": target.namespace},
        )
    return None


async def error_rate(source):
    value = await source.metric()
    return {
        "error_rate": value
        if value is not None and math.isfinite(value) and 0 <= value <= 1
        else None
    }


async def log_signals(source):
    # Raw text never enters graph state, tracing, the model request or the dashboard.
    text = await asyncio.to_thread(source.logs)
    sample = (text or "")[:4096].lower()
    return {
        "logs_available": text is not None,
        "missing_config": "config key" in sample and "missing" in sample,
        "invalid_level": "invalid log_level" in sample,
    }
