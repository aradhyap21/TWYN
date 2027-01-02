"""Pick the fake or the real twin from the environment.

``TWYN_TWIN_BACKEND=fake`` (default) needs nothing. ``TWYN_TWIN_BACKEND=kube`` needs the
``twin`` extra (``pip install -e ".[twin]"``) and a kubeconfig with both contexts; see
``infra/README.md``.

Each part gets its own Kubernetes account (``infra/k8s/rbac``), so only the production applier can
change production.
"""

from __future__ import annotations

import json
import logging
import os
from functools import lru_cache
from typing import TYPE_CHECKING, Optional

from app.twin.contracts import ClusterReader, DryRunner, FidelitySource, ProductionHealth
from app.twin.fake import FakeClusterReader, FakeDryRunner, FakeFidelitySource

if TYPE_CHECKING:
    from app.services.promotion import ProductionApplier
    from app.twin.kube import KubeClients

logger = logging.getLogger(__name__)

# What each part of Twyn acts as in (production, the twin).
ACCOUNTS = {
    "read": ("reader", "reader"),
    "dry_run": ("reader", "dry-runner"),
    "apply": ("applier", "reader"),
    "rollback_deployment": ("applier", "reader"),
    "restart_pod": ("restart", "reader"),
    "patch_config": ("config", "reader"),
    "scale": ("scale", "reader"),
}


def _env(name: str, default: Optional[str] = None) -> Optional[str]:
    v = os.getenv(name)
    return v if v not in (None, "") else default


def data_lag_budget() -> float:
    """Maximum permissible freshness age in seconds for the paired system."""
    import math

    budget = float(_env("TWYN_MAX_DATA_LAG_SECONDS", "3600"))
    if not math.isfinite(budget) or not 0 < budget <= 3600:
        raise ValueError("TWYN_MAX_DATA_LAG_SECONDS must be greater than 0 and at most 3600")
    if budget < 3600 and not _env("TWYN_DATA_LAG_QUERY"):
        raise ValueError("A replica-lag budget requires TWYN_DATA_LAG_QUERY")
    return budget


def backend() -> str:
    return (_env("TWYN_TWIN_BACKEND", "fake") or "fake").lower()


@lru_cache
def _kube():
    from app.twin.contracts import ResponseContract
    from app.twin.kube import KubeSettings
    from app.twin.prometheus import PrometheusClient

    data_lag_budget()
    raw_contracts = json.loads(_env("TWYN_RESPONSE_CONTRACTS", "{}"))
    if not isinstance(raw_contracts, dict):
        raise ValueError("TWYN_RESPONSE_CONTRACTS must map service names to contracts")
    contracts = {
        name: ResponseContract.model_validate(
            {"equals": value} if isinstance(value, str) else value
        )
        for name, value in raw_contracts.items()
    }
    s = KubeSettings(
        prod_cluster=_env("TWYN_PROD_CLUSTER", "twyn-prod"),
        twin_cluster=_env("TWYN_TWIN_CLUSTER", "twyn-twin"),
        prod_context=_env("TWYN_PROD_CONTEXT", "kind-twyn-prod"),
        twin_context=_env("TWYN_TWIN_CONTEXT", "kind-twyn-twin"),
        namespace=_env("TWYN_WORKLOAD_NAMESPACE", "production"),
        settle_timeout_s=float(_env("TWYN_DRY_RUN_SETTLE_SECONDS", "180")),
        observe_window_s=float(_env("TWYN_DRY_RUN_OBSERVE_SECONDS", "30")),
        reproduce_timeout_s=float(_env("TWYN_DRY_RUN_REPRODUCE_SECONDS", "60")),
        sync_before_dry_run=_env("TWYN_SYNC_BEFORE_DRY_RUN", "true").lower() == "true",
        prod_prometheus_url=_env("TWYN_PROD_PROMETHEUS_URL"),
        twin_prometheus_url=_env("TWYN_TWIN_PROMETHEUS_URL"),
        error_rate_query=_env("TWYN_ERROR_RATE_QUERY"),
        latency_p99_query=_env("TWYN_LATENCY_P99_QUERY"),
        cpu_query=_env("TWYN_POD_CPU_QUERY"),
        cpu_warmup_s=float(_env("TWYN_CPU_WARMUP_SECONDS", "50")),
        traffic_query=_env("TWYN_TRAFFIC_QUERY"),
        data_lag_query=_env("TWYN_DATA_LAG_QUERY"),
        response_contracts=contracts,
    )
    prod_prom = PrometheusClient(s.prod_prometheus_url) if s.prod_prometheus_url else None
    twin_prom = PrometheusClient(s.twin_prometheus_url) if s.twin_prometheus_url else None
    return s, prod_prom, twin_prom


def _kubeconfig(account: str) -> str:
    """Never substitute the operator's credentials for an application identity."""
    var = f"TWYN_{account.upper().replace('-', '_')}_KUBECONFIG"
    path = _env(var)
    if not path:
        raise RuntimeError(f"{var} is required for the Kubernetes backend")
    path = os.path.expanduser(path)
    if not os.path.exists(path):
        raise RuntimeError(f"{var}: {path} does not exist; run infra/k8s/rbac/setup.sh")
    return path


@lru_cache
def _clients(job: str) -> KubeClients:
    from app.twin.kube import KubeClients

    s = _kube()[0]
    prod, twin = ACCOUNTS[job]
    return KubeClients(
        {s.prod_cluster: s.prod_context, s.twin_cluster: s.twin_context},
        {s.prod_cluster: _kubeconfig(prod), s.twin_cluster: _kubeconfig(twin)},
    )


@lru_cache
def get_dry_runner() -> DryRunner:
    if backend() == "kube":
        from app.twin.kube import KubeDryRunner

        s, _, twin_prom = _kube()
        return KubeDryRunner(s, _clients("dry_run"), twin_prom)
    return FakeDryRunner()


def get_production_applier() -> Optional[ProductionApplier]:
    """What changes production, or None to keep only recording promotions."""
    if backend() != "kube":
        return None
    from app.twin.applier import KubeProductionApplier

    return KubeProductionApplier(_kube()[0], _clients("apply"), action_clients=_clients)


def get_production_health() -> Optional[ProductionHealth]:
    """How to see if a fix worked in production, or None when fixes are only recorded."""
    if backend() != "kube":
        return None
    from app.twin.applier import KubeProductionHealth

    s, prod_prom, _ = _kube()
    return KubeProductionHealth(s, _clients("read"), prod_prom)


@lru_cache
def get_fidelity_source() -> FidelitySource:
    if backend() == "kube":
        from app.twin.kube import KubeFidelitySource

        s, prod_prom, twin_prom = _kube()
        # A resync writes to the twin.
        return KubeFidelitySource(s, _clients("dry_run"), prod_prom, twin_prom)
    return FakeFidelitySource()


@lru_cache
def get_cluster_reader() -> ClusterReader:
    if backend() == "kube":
        from app.twin.kube import KubeClusterReader

        return KubeClusterReader(_kube()[0], _clients("read"))
    return FakeClusterReader()


def clear_caches() -> None:
    """Read the environment again (tests)."""
    for f in (_kube, _clients, get_dry_runner, get_fidelity_source, get_cluster_reader):
        f.cache_clear()
