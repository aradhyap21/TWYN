"""Each part of Twyn reaches the clusters as its own account, with only what it needs.

The real code runs here against fakes that enforce ``infra/k8s/rbac``. A call its account may not
make fails, as it would in a cluster; and a permission nothing uses fails too.
"""

from __future__ import annotations

import asyncio
import re

import pytest
import yaml

from tests.kube_fakes import NS, FakeCluster, fix, kube_settings, template
from tests.utils import REPO

from app.models.dry_run import DryRunOutcome  # isort: skip
from app.models.incident import Incident
from app.models.promotion import Promotion
from app.services.audit import now_iso
from app.twin import provider
from app.twin.applier import KubeProductionApplier, KubeProductionHealth
from app.twin.kube import KubeClients, KubeClusterReader, KubeDryRunner, KubeFidelitySource

RBAC = REPO / "infra/k8s/rbac"
APPLIED = {"prod": ("reader", "applier"), "twin": ("reader", "dry-runner")}  # as setup.sh does
VERBS = {"read": "get", "replace": "update"}
RESOURCES = {
    "deployment": "deployments",
    "deployment_scale": "deployments/scale",
    "replica_set": "replicasets",
    "config_map": "configmaps",
    "pod": "pods",
    "node": "nodes",
    "event": "events",
    "namespace": "namespaces",
}
ANYWHERE = "*"


def grants(cluster: str) -> dict[str, set]:
    """Account -> {(namespace or *, verb, resource)}, from the manifests applied to a cluster."""
    docs = [d for f in APPLIED[cluster] for d in yaml.safe_load_all((RBAC / f"{f}.yaml").open())]
    rules = {
        (d["kind"], d["metadata"].get("namespace"), d["metadata"]["name"]): d["rules"]
        for d in docs
        if "rules" in d
    }
    out: dict[str, set] = {}
    for b in (d for d in docs if d["kind"].endswith("Binding")):
        ns = b["metadata"].get("namespace")
        ref = b["roleRef"]
        for rule in rules[ref["kind"], ns if ref["kind"] == "Role" else None, ref["name"]]:
            for s in b["subjects"]:
                out.setdefault(s["name"].removeprefix("twyn-"), set()).update(
                    (ns or ANYWHERE, v, r) for v in rule["verbs"] for r in rule["resources"]
                )
    return out


class ForbiddenError(Exception):
    status = 403


class Guarded:
    """A fake cluster as one account sees it."""

    def __init__(self, cluster: FakeCluster, allowed: set, used: set) -> None:
        self._c, self._allowed, self._used = cluster, allowed, used

    def __getattr__(self, method):
        real = getattr(self._c, method)
        m = re.fullmatch(
            r"(read|list|patch|replace|create|delete)_(namespaced_)?(.+?)(_for_all_namespaces)?",
            method,
        )
        if not m:
            return real

        def call(*args, **kwargs):
            verb, resource = VERBS.get(m[1], m[1]), RESOURCES[m[3]]
            # create and list take the namespace first; the rest take a name, then the namespace.
            ns = args[m[1] not in ("list", "create")] if m[2] else ANYWHERE
            granted = {(ANYWHERE, verb, resource), (ns, verb, resource)} & self._allowed
            if not granted:
                raise ForbiddenError(f"cannot {verb} {resource} in {ns}")
            self._used.update(granted)
            return real(*args, **kwargs)

        return call


class World:
    """Both clusters, reached the way the provider does for each part of Twyn."""

    def __init__(self) -> None:
        self.prod, self.twin = FakeCluster(), FakeCluster()
        for c in (self.prod, self.twin):
            c.config("svc-config", TIMEOUT="5s")
            c.deploy("svc", template("svc", "app:v1", "svc-config"))
        self.prod.config("only-in-prod", A="1")
        self.prod.release("svc", template("svc", "app:broken", "svc-config"))
        self.granted = {c: grants(c) for c in ("prod", "twin")}
        self.used: dict[tuple[str, str], set] = {}
        self.s = kube_settings()

    def clients(self, job: str):
        world = self

        class Clients:
            def apps(self, cluster):
                account = dict(zip(("prod", "twin"), provider.ACCOUNTS[job]))[cluster]
                return Guarded(
                    getattr(world, cluster),
                    world.granted[cluster].get(account, set()),
                    world.used.setdefault((cluster, account), set()),
                )

            core = apps

        return Clients()


def incident():
    return Incident(
        id="inc-t",
        createdAt=now_iso(),
        severity="P1",
        status="awaiting_approval",
        service="svc",
        cluster="prod",
        triggerSource="alert",
    )


FIXES = {
    "restart": fix("restart_pod"),
    "rollback": fix("rollback_deployment"),
    "image": fix("rollback_deployment", image="app:v1"),
    "scale": fix("scale", targetReplicas=5),
    "config": fix("patch_config", configMap="svc-config", data={"TIMEOUT": "30s"}),
}


async def everything(w: World) -> None:
    runner = KubeDryRunner(w.s, w.clients("dry_run"))
    source = KubeFidelitySource(w.s, w.clients("dry_run"), None, None)
    for proposal in FIXES.values():
        applier = KubeProductionApplier(w.s, w.clients(proposal.action_type.value))
        result = await runner.run_dry_run(proposal, 0.9)
        assert result.outcome != DryRunOutcome.TWIN_UNAVAILABLE, "the dry-runner was refused"
        await applier.apply(proposal, incident())
        await KubeProductionHealth(w.s, w.clients("read")).sample(proposal)
        undo = Promotion(id="p", decisionId="d", appliedAt=now_iso(), status="applied")
        await applier.rollback(undo, proposal, incident())
    await source.resync()
    inputs = await source.sample()
    assert "cluster" not in inputs.notes and "resynced" in inputs.notes["dataFreshness"]
    reader = KubeClusterReader(w.s, w.clients("read"))
    assert all(c.reachable for c in await reader.list_clusters())
    for cluster in ("prod", "twin"):
        for ns in (None, NS):
            await reader.list_nodes(cluster)
            await reader.list_deployments(cluster, ns)
            await reader.list_pods(cluster, ns)
            await reader.list_events(cluster, ns)


def test_every_account_can_do_its_job_and_nothing_it_does_not_use():
    w = World()
    asyncio.run(everything(w))
    # The dry-runner shares the reader's read-only role in the twin, so compare what it adds.
    extra = {
        **{
            a: w.granted["prod"][a] - w.used["prod", a]
            for a in ("applier", "config", "scale", "restart")
        },
        "dry-runner in twin": w.granted["twin"]["dry-runner"]
        - w.granted["twin"]["reader"]
        - w.used["twin", "dry-runner"],
        "reader": w.granted["prod"]["reader"]
        - w.used["prod", "reader"]
        - w.used["twin", "reader"]
        - w.used["twin", "dry-runner"],
    }
    assert extra == {k: set() for k in extra}, "permissions nothing uses"


@pytest.mark.parametrize("job,cluster", [("read", "prod"), ("read", "twin"), ("dry_run", "prod")])
def test_only_the_applier_can_change_production(job, cluster):
    w = World()
    core = w.clients(job).core(cluster)
    before = len(getattr(w, cluster).writes)
    for write in (
        lambda: core.patch_namespaced_deployment("svc", NS, {}),
        lambda: core.replace_namespaced_deployment("svc", NS, {}),
        lambda: core.patch_namespaced_deployment_scale("svc", NS, {}),
        lambda: core.patch_namespaced_config_map("svc-config", NS, {}),
        lambda: core.create_namespaced_config_map(NS, {}),
    ):
        with pytest.raises(ForbiddenError):
            write()
    assert len(getattr(w, cluster).writes) == before


@pytest.mark.parametrize("cluster", ["prod", "twin"])
def test_no_account_can_read_secrets_delete_or_leave_its_namespace(cluster):
    writes = {"create", "update", "patch", "delete", "deletecollection", "*"}
    for account, granted in grants(cluster).items():
        for ns, verb, resource in granted:
            assert verb != "*" and "delete" not in verb, account
            assert resource != "*" and not resource.startswith(("secrets", "pods/")), account
            if verb in writes and resource != "namespaces":
                assert ns == NS, f"{account} may {verb} {resource} everywhere"


def test_accounts_exist_only_where_they_belong():
    assert set(grants("prod")) == {"reader", "applier", "scale", "restart", "config"}
    assert set(grants("twin")) == {"reader", "dry-runner"}


# ── The provider hands each part its own account ──


@pytest.fixture
def kube_env(monkeypatch, tmp_path):
    pytest.importorskip("kubernetes")
    monkeypatch.setenv("TWYN_TWIN_BACKEND", "kube")
    for account in ("READER", "DRY_RUNNER", "APPLIER"):
        path = tmp_path / f"{account.lower()}.yaml"
        path.write_text("{}")
        monkeypatch.setenv(f"TWYN_{account}_KUBECONFIG", str(path))
    provider.clear_caches()
    yield tmp_path
    provider.clear_caches()


def test_each_part_gets_its_own_kubeconfig(kube_env):
    def files(part):
        return [part.k.kubeconfigs[c].rsplit("/", 1)[1] for c in ("twyn-prod", "twyn-twin")]

    read, dry_run, apply = "reader.yaml", "dry_runner.yaml", "applier.yaml"
    assert files(provider.get_cluster_reader()) == [read, read]
    assert files(provider.get_production_health()) == [read, read]
    assert files(provider.get_dry_runner()) == [read, dry_run]
    assert files(provider.get_fidelity_source()) == [read, dry_run]
    assert files(provider.get_production_applier()) == [apply, read]


def test_a_missing_kubeconfig_stops_the_api_instead_of_falling_back(kube_env):
    (kube_env / "applier.yaml").unlink()
    with pytest.raises(RuntimeError, match="setup.sh"):
        provider.get_production_applier()


def test_absent_identity_cannot_inherit_operator_access(kube_env, monkeypatch):
    monkeypatch.delenv("TWYN_APPLIER_KUBECONFIG")
    with pytest.raises(RuntimeError, match="TWYN_APPLIER_KUBECONFIG"):
        provider.get_production_applier()


def test_the_client_loads_the_file_it_was_given(monkeypatch):
    config = pytest.importorskip("kubernetes").config
    asked = []
    monkeypatch.setattr(config, "new_client_from_config", lambda **k: asked.append(k) or object())
    k = KubeClients({"a": "ctx-a", "b": "ctx-b"}, {"a": "/x/reader.yaml"})
    k._api_client("a"), k._api_client("b")
    assert asked == [
        {"config_file": "/x/reader.yaml", "context": "ctx-a"},
        {"config_file": None, "context": "ctx-b"},
    ]


def test_a_broken_account_file_never_falls_back_to_the_pods_own_account(monkeypatch):
    config = pytest.importorskip("kubernetes").config

    def broken(**_):
        raise config.ConfigException("no such context")

    monkeypatch.setattr(config, "new_client_from_config", broken)
    monkeypatch.setattr(config, "load_incluster_config", lambda: pytest.fail("fell back"))
    with pytest.raises(config.ConfigException):
        KubeClients({"a": "ctx"}, {"a": "/x/applier.yaml"})._api_client("a")
