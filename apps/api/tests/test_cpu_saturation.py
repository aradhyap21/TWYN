"""The twin and the production watcher see a service pinned at its CPU limit as unhealthy.

CPU saturation doesn't crash pods or fail probes, so without this the twin would call a
saturated service healthy and could never confirm the fix for it.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest

from tests.kube_fakes import FakeClients, FakeCluster, fix, kube_settings, template

from app.models.dry_run import DryRunOutcome  # isort: skip
from app.services.promotion_watch import _problem
from app.twin.contracts import HealthSnapshot
from app.twin.kube import KubeDryRunner, busiest_pod, cpu_cores, measure
from app.twin.outcome import classify, health_delta, is_healthy, worst

LIMITED = {"resources": {"limits": {"cpu": "200m", "memory": "128Mi"}}}


def pair(**container):
    out = []
    for _ in range(2):
        c = FakeCluster()
        c.deploy("svc", template("svc", "app:v1", **container))
        out.append(c)
    return out[0], out[1]


class HotWhileReleased:
    """podinfo --stress-cpu: the hot release uses its whole limit, the old one almost none.

    A pod that has already gone keeps its last hot series for a while, as in Prometheus.
    """

    def __init__(self, cluster):
        self.cluster = cluster
        self.queries = []

    async def scalar(self, query, fmt):
        return None

    async def vector(self, query):
        self.queries.append(query)
        cores = 0.2 if self.cluster.image("svc") == "app:hot" else 0.01
        series = {f"app=svc,pod=svc-{i}": cores for i in range(3)}
        return {**series, "app=svc,pod=svc-gone-hot": 0.2}


def dry_run(prod, twin, proposal, prom):
    runner = KubeDryRunner(
        kube_settings(cpu_query='rate(cpu{app="$deployment"}[40s])'), FakeClients(prod, twin), prom
    )
    return asyncio.run(runner.run_dry_run(proposal, 0.9))


@pytest.mark.parametrize(
    "text,cores",
    [("200m", 0.2), ("1", 1.0), ("1.5", 1.5), ("0", None), ("", None), (None, None), ("2Gi", None)],
)
def test_cpu_quantities(text, cores):
    assert cpu_cores(text) == cores


def snap(**kw) -> HealthSnapshot:
    return HealthSnapshot(desired_replicas=3, ready_replicas=3, restart_count=0, **kw)


def test_a_pod_at_its_cpu_limit_is_not_healthy():
    assert is_healthy(snap(cpu_saturation=0.3), 0)
    assert is_healthy(snap(), 0)  # unknown CPU is not held against it
    assert not is_healthy(snap(cpu_saturation=0.95), 0)
    assert not is_healthy(snap(cpu_saturation=-1.0), 0)


def test_cpu_saturation_is_part_of_the_outcome_and_the_delta():
    hot, cool = snap(cpu_saturation=1.0), snap(cpu_saturation=0.05)
    assert classify(hot, 0, cool, 0) == DryRunOutcome.CONFIRMED_FIX
    assert classify(hot, 0, hot, 0) == DryRunOutcome.NO_EFFECT
    assert classify(cool, 0, hot, 0) == DryRunOutcome.MADE_WORSE
    assert health_delta(hot, cool)["cpu_saturation"] == pytest.approx(-0.95)


def test_cpu_that_showed_the_incident_and_then_vanished_proves_nothing():
    assert classify(snap(cpu_saturation=1.0), 0, snap(), 0) == DryRunOutcome.INCONCLUSIVE


def test_the_worst_sample_keeps_the_hottest_reading():
    w = worst([snap(cpu_saturation=0.1), snap(cpu_saturation=0.97), snap()])
    assert w.cpu_saturation == 0.97


def test_saturation_is_measured_against_the_pods_cpu_limit():
    prod, twin = pair(**LIMITED)
    prod.release("svc", template("svc", "app:hot", **LIMITED))
    h, _ = asyncio.run(
        measure(
            FakeClients(prod, twin),
            kube_settings(cpu_query='rate(cpu{app="$deployment"}[40s])'),
            "prod",
            HotWhileReleased(prod),
            "svc",
            "production",
        )
    )
    assert h.cpu_saturation == 1.0


def test_without_a_cpu_limit_saturation_is_unknown():
    prod, twin = pair()
    prod.release("svc", template("svc", "app:hot"))
    h, _ = asyncio.run(
        measure(
            FakeClients(prod, twin),
            kube_settings(cpu_query='rate(cpu{app="$deployment"}[40s])'),
            "prod",
            HotWhileReleased(prod),
            "svc",
            "production",
        )
    )
    assert h.cpu_saturation is None


def test_rolling_back_a_cpu_hungry_release_is_confirmed_and_a_restart_is_not():
    prod, twin = pair(**LIMITED)
    prod.release("svc", template("svc", "app:hot", **LIMITED))
    restart = dry_run(prod, twin, fix("restart_pod"), HotWhileReleased(twin))
    assert restart.outcome == DryRunOutcome.NO_EFFECT
    right = dry_run(prod, twin, fix("rollback_deployment"), HotWhileReleased(twin))
    assert right.outcome == DryRunOutcome.CONFIRMED_FIX
    assert right.health_delta["cpu_saturation"] == pytest.approx(-0.95)
    assert prod.image("svc") == "app:hot" and prod.writes == []


def test_only_live_pods_count_towards_saturation():
    series = {"app=svc,pod=a": 0.05, "app=svc,pod=gone": 0.2, "app=svc": 0.3, "pod=b": float("nan")}
    assert busiest_pod(series, ["a", "b"]) == 0.05
    assert busiest_pod(series, ["c"]) is None
    assert busiest_pod({}, ["a"]) is None


def test_the_cpu_query_is_filled_in_for_the_deployment():
    prod, twin = pair(**LIMITED)
    prom = HotWhileReleased(prod)
    settings = kube_settings(cpu_query='rate(cpu{app="$deployment"}[40s])')
    asyncio.run(measure(FakeClients(prod, twin), settings, "prod", prom, "svc", "production"))
    assert prom.queries == ['rate(cpu{app="svc"}[40s])']


def test_the_production_watcher_says_the_cpu_is_saturated():
    assert _problem(snap(cpu_saturation=0.99), True, False) == "CPU at 99% of its limit"
    assert _problem(replace(snap(), cpu_saturation=0.2), True, False) is None


def test_pods_too_young_for_a_cpu_rate_do_not_count():
    from datetime import datetime, timedelta, timezone

    from app.twin.kube import warm_pods
    from tests.kube_fakes import model, pod

    def started(name, seconds_ago):
        doc = pod(name, "svc")
        doc["status"]["startTime"] = (
            datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)
        ).isoformat()
        return model("V1Pod", doc)

    pods = [started("old", 120), started("new", 10), model("V1Pod", pod("unknown", "svc"))]
    assert warm_pods(pods, 50) == ["old", "unknown"]
