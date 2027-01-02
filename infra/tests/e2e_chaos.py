"""Out-of-memory and CPU-saturation chaos on the two kind clusters from infra/kind/up.sh.

Run after ``e2e_promotion.py`` (or on fresh clusters). It breaks a healthy service itself:

    cd apps/api && set -a && source ../../infra/kind/twin.env && set +a
    python ../../infra/tests/e2e_chaos.py              # oom, then cpu, on order-gateway

For each fault it ships the bad release with ``infra/chaos/inject.sh`` and checks, against real
clusters, that:
1. production shows the fault: OOMKilled pods, or pods pinned at their CPU limit;
2. a restart in the twin is not confirmed as a fix (the bad release is still there);
3. the twin reproduces the fault and confirms a rollback, and the dry-run leaves production alone;
4. the gate promotes the rollback without a human, production recovers and the watcher resolves
   the incident;
5. production now runs the release the twin tested, with its CPU back under the limit.

``E2E_CHAOS_MODES`` (default ``oom,cpu``) and ``E2E_CHAOS_DEPLOYMENT`` (default ``order-gateway``)
pick what to break.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", "apps", "api"))

from app.db.seed import seed_all  # noqa: E402
from app.db.store import store  # noqa: E402
from app.models.dry_run import DryRunOutcome  # noqa: E402
from app.models.incident import Incident, IncidentStatus  # noqa: E402
from app.models.proposal import FixProposal  # noqa: E402
from app.models.twin import TwinFidelitySnapshot  # noqa: E402
from app.services import promotion, remediation  # noqa: E402
from app.services.audit import now_iso  # noqa: E402
from app.services.promotion_watch import PromotionWatcher  # noqa: E402
from app.services.trust_scorer import compute_tfs  # noqa: E402
from app.twin import provider  # noqa: E402
from app.twin.kube import KubeClients, template_key  # noqa: E402
from app.twin.outcome import CPU_SATURATED, is_healthy  # noqa: E402

DEP = os.getenv("E2E_CHAOS_DEPLOYMENT", "order-gateway")
MODES = [m.strip() for m in os.getenv("E2E_CHAOS_MODES", "oom,cpu").split(",") if m.strip()]
NS = "production"
PROD, TWIN = os.environ["TWYN_PROD_CLUSTER"], os.environ["TWYN_TWIN_CLUSTER"]
INJECT = os.path.join(HERE, "..", "chaos", "inject.sh")


def check(ok: bool, what: str) -> None:
    print(("ok    " if ok else "FAIL  ") + what, flush=True)
    if not ok:
        sys.exit(1)


def fix(mode: str, action: str) -> tuple[FixProposal, Incident]:
    n = f"{mode}-{action}-{DEP}-{int(time.time())}".replace("_", "-")
    incident = Incident(
        id=f"inc-{n}",
        createdAt=now_iso(),
        severity="P1",
        status="proposal_ready",
        service=DEP,
        cluster=PROD,
        triggerSource="alert",
    )
    proposal = FixProposal(
        id=f"prop-{n}",
        incidentId=incident.id,
        actionType=action,
        actionPayload={"deployment": DEP},
        twinnable=True,
        createdAt=now_iso(),
    )
    store.add_incident(incident)
    store.add_proposal(proposal)
    return proposal, incident


async def main() -> None:
    assert provider.backend() == "kube", "set TWYN_TWIN_BACKEND=kube (source infra/kind/twin.env)"
    check(
        bool(os.getenv("TWYN_POD_CPU_QUERY")), "TWYN_POD_CPU_QUERY is set, so CPU can be measured"
    )
    # This script looks with your own access; Twyn acts with its own accounts.
    clients = KubeClients(
        {PROD: os.environ["TWYN_PROD_CONTEXT"], TWIN: os.environ["TWYN_TWIN_CONTEXT"]}
    )

    def template(cluster: str):
        api = clients.apps(cluster)
        dep = api.read_namespaced_deployment(DEP, NS)
        return template_key(api.api_client.sanitize_for_serialization(dep.spec.template))

    def oom_killed() -> bool:
        pods = clients.core(PROD).list_namespaced_pod(NS, label_selector=f"app={DEP}").items
        for p in pods:
            for c in p.status.container_statuses or []:
                last = c.last_state.terminated if c.last_state else None
                now = c.state.terminated if c.state else None
                if any(t and t.reason == "OOMKilled" for t in (last, now)):
                    return True
        return False

    seed_all()  # policy and users, in memory
    admin = store.get_user_by_username("admin")
    health = provider.get_production_health()
    applier = provider.get_production_applier()
    check(health is not None and applier is not None, "the kube backend changes production")
    promotion.set_applier(applier)
    watcher = PromotionWatcher(health)
    source, runner = provider.get_fidelity_source(), provider.get_dry_runner()
    probe, _ = fix("probe", "restart_pod")

    async def production():
        return await health.sample(probe)

    async def settle_healthy(seconds: int = 240) -> bool:
        for _ in range(seconds // 5):
            h, done = await production()
            if done and is_healthy(h, 0):
                return True
            await asyncio.sleep(5)
        print("      last seen:", h)
        return False

    check(await settle_healthy(), f"production {DEP} is healthy before the chaos")

    for mode in MODES:
        print(f"== {mode} on {DEP}", flush=True)
        healthy = template(PROD)
        env = {**os.environ, "CONTEXT": os.environ["TWYN_PROD_CONTEXT"], "NAMESPACE": NS}
        subprocess.run([INJECT, mode, DEP], check=True, env=env)

        # 1. Production shows the fault.
        seen, h = False, None
        for _ in range(60):
            h, _ = await production()
            if mode == "oom":
                seen = oom_killed() and not is_healthy(h, 0)
            elif mode == "cpu":
                seen = (h.cpu_saturation or 0) >= CPU_SATURATED
            else:
                seen = not is_healthy(h, 0)
            if seen:
                break
            await asyncio.sleep(5)
        print("      production:", h)
        what = {"oom": "pods are OOMKilled", "cpu": "pods are pinned at their CPU limit"}
        check(seen, f"production shows the fault ({what.get(mode, 'unhealthy')})")
        broken = template(PROD)

        # The TFS loop would resync the twin from production; do it once here.
        await source.resync()
        f = await source.sample()
        tfs = compute_tfs(
            f.traffic_similarity,
            f.config_parity,
            f.data_freshness_seconds,
            f.twin_stability,
            store.get_policy().weights,
        )
        store.add_tfs_snapshot(
            TwinFidelitySnapshot(
                timestamp=now_iso(),
                trafficSimilarity=f.traffic_similarity,
                configParity=f.config_parity,
                dataFreshnessSeconds=f.data_freshness_seconds,
                twinStability=f.twin_stability,
                tfs=tfs,
            )
        )
        print(f"      measured TFS {tfs:.3f} from", f)

        # 2. Restarting keeps the bad release: not a fix.
        restart, _ = fix(mode, "restart_pod")
        wrong = await runner.run_dry_run(restart, tfs)
        print("      restart:", wrong.outcome.value, wrong.health_delta)
        check(wrong.outcome != DryRunOutcome.CONFIRMED_FIX, "a restart is not confirmed")
        check(template(PROD) == broken, "that dry-run left production untouched")

        # 3 and 4. Rollback: dry-run, gate, promote, watch. No human involved.
        proposal, incident = fix(mode, "rollback_deployment")
        key = await remediation.begin(proposal, incident, admin)
        dry_run, decision = await remediation.dry_run_and_decide(proposal, incident, admin, key)
        before = dry_run.checks.get("before") or {}
        print("      rollback:", dry_run.outcome.value, dry_run.health_delta)
        print("      twin before the fix:", before)
        print("      gate:", decision.reason if decision else None)
        check(dry_run.outcome == DryRunOutcome.CONFIRMED_FIX, "the twin confirms the rollback")
        if mode == "cpu":
            check(
                (before.get("cpu_saturation") or 0) >= CPU_SATURATED,
                "the twin reproduced the CPU saturation before fixing it",
            )
            after = (dry_run.checks.get("after") or {}).get("cpu_saturation")
            check(after is not None and after < CPU_SATURATED, f"and it cooled down ({after})")
        if mode == "oom":
            check(
                before.get("crashing_pods", 0) > 0 or before.get("ready_replicas", 0) < 3,
                "the twin reproduced the OOM kills before fixing it",
            )
        status = store.get_incident(incident.id).status
        check(
            status == IncidentStatus.PROMOTED,
            f"the fix was promoted automatically ({status.value})",
        )
        promo = store.list_promotions(decision_id=decision.id)[0]
        check(await watcher.check_once() == [promo.id], "the watcher picked it up")
        await watcher.wait()
        status = store.get_incident(incident.id).status
        check(status == IncidentStatus.RESOLVED, f"the watcher saw it recover ({status.value})")

        # 5. Production runs what the twin tested, and is healthy by every signal.
        check(await settle_healthy(), "production recovered")
        h, _ = await production()
        print("      production after:", h)
        if mode == "cpu":
            check((h.cpu_saturation or 0) < CPU_SATURATED, "production CPU is under the limit")
        check(template(PROD) == healthy, "production runs the release from before the fault")
        check(template(PROD) == template(TWIN), "it is the release the twin tested")


if __name__ == "__main__":
    asyncio.run(main())
