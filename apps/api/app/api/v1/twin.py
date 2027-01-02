"""Twin management and fidelity telemetry endpoints — PRD §7.4."""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.api.deps import can_see_cluster, get_current_user, require_role
from app.core.events import event_bus
from app.db.store import store
from app.models.audit import AuditEntityType, AuditEntry
from app.models.auth import User, UserRole
from app.models.twin import DriftReport, DriftSource, TwinFidelitySnapshot, TwinStatus
from app.services.trust_scorer import compute_tfs
from app.twin.provider import backend, get_fidelity_source

router = APIRouter(prefix="/twin", tags=["twin"])


def _target(cluster, user):
    if backend() != "kube":
        return cluster or "prod-eu-1"
    configured = os.getenv("TWYN_PROD_CLUSTER", "twyn-prod")
    if cluster and cluster != configured or not can_see_cluster(user, configured):
        raise HTTPException(404, "Unknown cluster")
    return configured


@router.get("/status", response_model=TwinStatus)
async def get_twin_status(
    cluster: str | None = Query(None, description="Cluster name"),
    current_user: User = Depends(get_current_user),
) -> TwinStatus:
    """Retrieve current digital twin health and live TFS breakdown."""
    cluster = _target(cluster, current_user)
    latest = store.get_latest_tfs()
    policy = store.get_policy()
    threshold = policy.tfs_threshold if policy else 0.80

    if latest:
        tfs_val = latest.tfs
        components = {
            "trafficSimilarity": latest.traffic_similarity,
            "configParity": latest.config_parity,
            "dataFreshnessSeconds": latest.data_freshness_seconds,
            "twinStability": latest.twin_stability,
        }
    else:
        tfs_val = 0.0
        components = dict(
            trafficSimilarity=0, configParity=0, dataFreshnessSeconds=3600, twinStability=0
        )
    synced = next(
        (
            a.timestamp
            for a in store.all_audit_entries("dry_run")
            if a.action == "twin.resynced" and a.entity_id == f"resync-{cluster}"
        ),
        None,
    )
    source = "simulated"
    if backend() == "kube":
        source = "database lag" if os.getenv("TWYN_DATA_LAG_QUERY") else "time since sync"
        stamp = await get_fidelity_source().last_sync()
        synced = stamp.isoformat() if stamp else synced
    return TwinStatus(
        cluster=cluster,
        tfs=tfs_val,
        components=components,
        threshold=threshold,
        lastResyncAt=synced,
        backend=backend(),
        freshnessSource=source,
        twinCluster=os.getenv("TWYN_TWIN_CLUSTER", "twyn-twin")
        if backend() == "kube"
        else "twin-eu-1",
    )


@router.get("/fidelity-history", response_model=list[TwinFidelitySnapshot])
async def get_fidelity_history(
    limit: int = Query(50, ge=5, le=200),
    current_user: User = Depends(get_current_user),
) -> list[TwinFidelitySnapshot]:
    """Retrieve time series history of Twin Fidelity Scores and subcomponents."""
    _target(None, current_user)
    return store.get_tfs_history(limit=limit)


@router.post("/resync", response_model=dict[str, str])
async def resync_twin(
    cluster: str | None = Query(None, description="Target cluster"),
    current_user: User = Depends(require_role(UserRole.APPROVER, UserRole.ADMIN)),
) -> dict[str, str]:
    """Force an immediate digital twin resync from production (config + sanitized data)."""
    cluster = _target(cluster, current_user)
    now_iso = datetime.now(timezone.utc).isoformat()
    policy = store.get_policy()

    # Refresh the twin from production, then measure how faithful it is now
    source = get_fidelity_source()
    try:
        await source.resync()
    except Exception as e:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, f"Twin resync failed: {e}")
    inputs = await source.sample()
    traffic, config = inputs.traffic_similarity, inputs.config_parity
    freshness, stability = inputs.data_freshness_seconds, inputs.twin_stability

    if policy:
        new_tfs = compute_tfs(traffic, config, freshness, stability, policy.weights)
    else:
        new_tfs = 0.95

    new_snap = TwinFidelitySnapshot(
        timestamp=now_iso,
        trafficSimilarity=traffic,
        configParity=config,
        dataFreshnessSeconds=freshness,
        twinStability=stability,
        tfs=new_tfs,
    )
    store.add_tfs_snapshot(new_snap)

    # Log audit
    store.add_audit_entry(
        AuditEntry(
            id=f"audit-{uuid.uuid4().hex[:6]}",
            entityType=AuditEntityType.DRY_RUN,
            entityId=f"resync-{cluster}",
            actor={"userId": current_user.id},
            action="twin.resynced",
            after=new_snap.model_dump(by_alias=True),
            timestamp=now_iso,
        )
    )

    await event_bus.publish("twin.tfs_updated", new_snap.model_dump(by_alias=True))

    return {
        "status": "resync_completed",
        "cluster": cluster,
        "newTfs": str(new_tfs),
        "timestamp": now_iso,
    }


@router.get("/drift-report", response_model=DriftReport)
async def get_drift_report(
    cluster: str | None = Query(None, description="Cluster name"),
    current_user: User = Depends(get_current_user),
) -> DriftReport:
    """Human-readable breakdown of current drift sources between prod and twin."""
    cluster = _target(cluster, current_user)
    latest = store.get_latest_tfs()
    sources = []
    if latest:
        for title, value, goal, text in [
            (
                "Traffic similarity",
                latest.traffic_similarity,
                1,
                "Similarity of request distributions",
            ),
            (
                "Config parity",
                latest.config_parity,
                1,
                "Fraction of matching workload configurations",
            ),
            (
                "Data freshness",
                latest.data_freshness_seconds,
                0,
                "Seconds of replica lag"
                if os.getenv("TWYN_DATA_LAG_QUERY")
                else "Seconds since sync",
            ),
            ("Twin stability", latest.twin_stability, 1, "Node readiness and system pod stability"),
        ]:
            sources.append(
                DriftSource(
                    component=title,
                    description=f"{text} = {value:g}",
                    severity="low" if value == goal else "medium",
                    currentValue=value,
                    expectedValue=goal,
                )
            )
    return DriftReport(
        cluster=cluster,
        generatedAt=datetime.now(timezone.utc).isoformat(),
        driftSources=sources,
        summary=(
            f"{backend()} sample at {latest.timestamp}. Fidelity {latest.tfs:.4f}."
            if latest
            else "Waiting for the first measurement."
        ),
    )
