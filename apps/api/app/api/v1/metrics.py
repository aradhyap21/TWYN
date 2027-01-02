"""Operational and evaluation metrics endpoints — PRD §7.9."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Literal, Optional

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel

from app.api.deps import get_current_user, permitted_clusters
from app.core.events import event_bus
from app.core.replica import REPLICA_ID, SLOT
from app.db.store import store
from app.models.auth import User
from app.models.decision import DecidedBy, Verdict
from app.models.promotion import PromotionStatus
from app.services import benchmarks
from app.twin.provider import backend

router = APIRouter(tags=["metrics"])


class MttrBreakdown(BaseModel):
    """Minutes from opening to verified recovery in Kubernetes or modeled application in demos.

    ``twynGateMinutes`` and ``approvalGateMinutes`` are measured from real incidents (fixes the
    gate promoted on its own, and fixes a person approved). ``noGateMinutes`` can only come
    from the benchmark harness, since Twyn never runs without a gate. Null means not measured.
    """

    noGateMinutes: Optional[float] = None
    approvalGateMinutes: Optional[float] = None
    twynGateMinutes: Optional[float] = None
    overallMinutes: Optional[float] = None
    sampleCount: int = 0
    twynGateSamples: int = 0
    approvalGateSamples: int = 0
    source: str = "live"  # live | benchmark | live+benchmark | none


class BadPromotionRate(BaseModel):
    totalPromotions: int
    badPromotions: int
    ratePercentage: float
    rolledBackCount: int


class AttackCatchRate(BaseModel):
    totalAttacksSimulated: int = 0
    caughtByTwin: int = 0
    catchRatePercentage: Optional[float] = None
    mode: str = "not_measured"  # evaluation_harness once the benchmark has run
    generatedAt: Optional[str] = None


class HumanInterruptionRate(BaseModel):
    totalIncidents: int
    escalations: int
    autoPromotions: int
    interruptionRatePercentage: float


@router.get("/metrics/mttr", response_model=MttrBreakdown)
async def get_mttr(
    gatingMode: Literal["all", "noGate", "approvalGate", "twynGate"] = "all",
    timeframeDays: int = Query(30, ge=1, le=365),
    current_user: User = Depends(get_current_user),
) -> MttrBreakdown:
    """Mean time to resolution: measured from real incidents, plus the benchmark's no-gate run."""
    bench = (benchmarks.load() or {}).get("mttrMinutes", {})
    live = live_mttr(timeframeDays, permitted_clusters(current_user))
    twyn = live["twyn"] if gatingMode in ("all", "twynGate") else []
    approval = live["approval"] if gatingMode in ("all", "approvalGate") else []
    if gatingMode != "all":
        bench = {k: v for k, v in bench.items() if k == gatingMode}

    def mean(xs: list[float]) -> Optional[float]:
        return round(sum(xs) / len(xs), 1) if xs else None

    twyn_m = mean(twyn) if twyn else bench.get("twynGate")
    approval_m = mean(approval) if approval else bench.get("approvalGate")
    used_live = bool(twyn or approval)
    used_bench = bool(
        bench.get("noGate") is not None
        or (not twyn and "twynGate" in bench)
        or (not approval and "approvalGate" in bench)
    )
    measured = "live" if backend() == "kube" else "demo"
    return MttrBreakdown(
        noGateMinutes=bench.get("noGate"),
        approvalGateMinutes=approval_m,
        twynGateMinutes=twyn_m,
        overallMinutes=mean(twyn + approval),
        sampleCount=len(twyn) + len(approval),
        twynGateSamples=len(twyn),
        approvalGateSamples=len(approval),
        source="+".join(x for x, on in ((measured, used_live), ("benchmark", used_bench)) if on)
        or "none",
    )


def live_mttr(days: int, clusters: Optional[list[str]]) -> dict[str, list[float]]:
    """Minutes to fix for each promoted incident, split by who let the fix through."""
    since = datetime.now(timezone.utc) - timedelta(days=days)
    out: dict[str, list[float]] = {"twyn": [], "approval": []}
    incidents, _ = store.list_incidents(page=1, page_size=10**9, clusters=clusters)
    verified = {
        a.entity_id: a.timestamp
        for a in store.all_audit_entries("promotion")
        if a.action == "promotion.verified"
    }
    for inc in incidents:
        if backend() == "kube" and inc.id in {f"inc-{i:03}" for i in range(1, 11)}:
            continue
        opened = _ts(inc.created_at)
        if not opened or opened < since:
            continue
        for prop in store.list_proposals_for_incident(inc.id):
            for dec in store.all_decisions():
                if dec.proposal_id != prop.id:
                    continue
                applied = [
                    p
                    for p in store.list_promotions(decision_id=dec.id)
                    if not p.rollback_of and p.status != PromotionStatus.FAILED
                ]
                if not applied:
                    continue
                if backend() == "kube":
                    times = [verified[p.id] for p in applied if p.id in verified]
                    if not times:
                        continue
                    at = _ts(min(times))
                else:
                    at = _ts(min(p.applied_at for p in applied))
                if at and at >= opened:
                    key = "approval" if isinstance(dec.decided_by, DecidedBy) else "twyn"
                    out[key].append((at - opened).total_seconds() / 60)
    return out


def _ts(v: str) -> Optional[datetime]:
    try:
        t = datetime.fromisoformat(v)
    except (TypeError, ValueError):
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _visible(user):
    incidents, _ = store.list_incidents(clusters=permitted_clusters(user), page_size=10**9)
    if backend() == "kube":
        incidents = [i for i in incidents if i.id not in {f"inc-{n:03}" for n in range(1, 11)}]
    proposals = {p.id for i in incidents for p in store.list_proposals_for_incident(i.id)}
    return incidents, [d for d in store.all_decisions() if d.proposal_id in proposals]


@router.get("/metrics/bad-promotion-rate", response_model=BadPromotionRate)
async def get_bad_promotion_rate(
    current_user: User = Depends(get_current_user),
) -> BadPromotionRate:
    """Promotions that made an incident worse or required immediate rollback."""
    _, decisions = _visible(current_user)
    ids = {d.id for d in decisions}
    promos = [p for p in store.list_promotions() if not p.rollback_of and p.decision_id in ids]
    total_promos = len(promos)
    rolled_back = sum(1 for p in promos if p.status == PromotionStatus.ROLLED_BACK)
    bad_count = rolled_back
    rate = round((bad_count / total_promos * 100.0), 2) if total_promos > 0 else 0.0

    return BadPromotionRate(
        totalPromotions=total_promos,
        badPromotions=bad_count,
        ratePercentage=rate,
        rolledBackCount=rolled_back,
    )


@router.get("/metrics/attack-catch-rate", response_model=AttackCatchRate)
async def get_attack_catch_rate(
    current_user: User = Depends(get_current_user),
) -> AttackCatchRate:
    """Share of injected attacks the Twyn gate kept out of production, from the benchmark run."""
    data = benchmarks.load()
    attacks = (data or {}).get("attacks")
    if not attacks or not attacks.get("total"):
        return AttackCatchRate()
    total, caught = int(attacks["total"]), int(attacks.get("caughtByTwynGate", 0))
    return AttackCatchRate(
        totalAttacksSimulated=total,
        caughtByTwin=caught,
        catchRatePercentage=round(caught / total * 100, 2),
        mode="evaluation_harness",
        generatedAt=data.get("generatedAt"),
    )


@router.get("/metrics/human-interruption-rate", response_model=HumanInterruptionRate)
async def get_human_interruption_rate(
    current_user: User = Depends(get_current_user),
) -> HumanInterruptionRate:
    """Frequency of human escalations relative to total managed incidents."""
    incidents, decisions = _visible(current_user)
    total_incidents = len(incidents)
    reviewed = {
        i.id
        for i in incidents
        if i.diagnosis
        and any(s.action == "Manual diagnosis required" for s in i.diagnosis.reasoning_trace)
    }
    for d in decisions:
        if d.verdict == Verdict.ESCALATED or isinstance(d.decided_by, DecidedBy):
            proposal = store.get_proposal(d.proposal_id)
            if proposal:
                reviewed.add(proposal.incident_id)
    escalations = len(reviewed)
    auto_promos = sum(
        1 for d in decisions if d.verdict == Verdict.AUTO_PROMOTED and isinstance(d.decided_by, str)
    )
    rate = round((escalations / total_incidents * 100.0), 2) if total_incidents > 0 else 0.0

    return HumanInterruptionRate(
        totalIncidents=total_incidents,
        escalations=escalations,
        autoPromotions=auto_promos,
        interruptionRatePercentage=rate,
    )


# Unauthenticated Kubernetes health/readiness endpoints (PRD §7)
@router.get("/healthz")
async def healthz() -> dict[str, str]:
    """Kubernetes liveness probe."""
    return {"status": "ok", "service": "twyn-control-plane"}


@router.get("/readyz")
async def readyz(response: Response) -> dict[str, Optional[str]]:
    """Kubernetes readiness probe."""
    if not store.ping():
        response.status_code = 503
        return {"status": "degraded", "reason": "database_unreachable"}
    if not await event_bus.ping():
        response.status_code = 503
        return {"status": "degraded", "reason": "event_bus_unreachable"}
    policy = store.get_policy()
    if not policy:
        response.status_code = 503
        return {"status": "degraded", "reason": "policy_uninitialized"}
    return {
        "status": "ready",
        "service": "twyn-control-plane",
        "store": store.backend,
        "eventBus": event_bus.backend,
        "replica": REPLICA_ID,
        "slot": SLOT or None,
    }
