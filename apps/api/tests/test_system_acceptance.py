"""Acceptance tests for the live gate and durable alert intake."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.db.store import store
from app.models.decision import Verdict
from app.models.dry_run import DryRunOutcome, DryRunResult
from app.models.proposal import FixProposal
from app.services import remediation
from app.services.audit import now_iso
from app.twin.contracts import FidelityInputs, HealthSnapshot
from app.twin.outcome import classify, worst
from tests.utils import auth, client

BEFORE = HealthSnapshot(3, 2, 1, latency_p99_ms=60, error_rate=0)
GOOD = HealthSnapshot(3, 3, 0, latency_p99_ms=65, error_rate=0, response_ok=True, probe_ms=25)


@pytest.mark.parametrize(
    "change",
    [
        {"response_ok": False},
        {"latency_p99_ms": 4000},
        {"probe_ms": 1500},
        {"signals_complete": False},
        {"error_rate": float("nan")},
        {"error_rate": 0.1},
    ],
)
def test_one_bad_sample_blocks_recovery(change):
    assert classify(BEFORE, 0, GOOD, 0) == DryRunOutcome.CONFIRMED_FIX
    observed = worst([GOOD, replace(GOOD, **change), GOOD])
    assert classify(BEFORE, 0, observed, 0) != DryRunOutcome.CONFIRMED_FIX


@pytest.mark.parametrize("missing", [True, False])
def test_fidelity_must_be_measured_after_the_dry_run(monkeypatch, missing):
    proposal = FixProposal(
        id="prop-acceptance",
        incidentId="check",
        actionType="rollback_deployment",
        actionPayload={"deployment": "service"},
        twinnable=True,
        createdAt=now_iso(),
    )
    order = []

    async def run(*args):
        order.append("dry")
        return DryRunResult(
            id="dry-check",
            proposalId=proposal.id,
            outcome="confirmed_fix",
            startedAt=now_iso(),
            completedAt=now_iso(),
            tfsAtDecision=0.99,
        )

    async def sample():
        order.append("sample")
        if missing:
            raise TimeoutError
        return FidelityInputs(0.1, 0.2, 1800, 0.5, source="kube")

    promote = AsyncMock()
    monkeypatch.setattr(remediation, "backend", lambda: "kube")
    monkeypatch.setattr(remediation, "get_dry_runner", lambda: SimpleNamespace(run_dry_run=run))
    monkeypatch.setattr(remediation, "get_fidelity_source", lambda: SimpleNamespace(sample=sample))
    monkeypatch.setattr(remediation.promotion_service, "promote", promote)
    dry, decision = asyncio.run(remediation.dry_run_and_decide(proposal, None, None, "check"))
    assert order == ["dry", "sample"]
    promote.assert_not_awaited()
    assert decision.verdict == Verdict.ESCALATED
    assert dry.tfs_at_decision == decision.tfs_at_decision < decision.threshold_at_decision
    snapshot = decision.evidence["sample"]
    if missing:
        assert snapshot is None and dry.outcome == DryRunOutcome.INCONCLUSIVE
    else:
        assert snapshot["trafficSimilarity"] == 0.1
        assert snapshot["timestamp"] >= dry.completed_at
        assert snapshot["tfs"] == decision.tfs_at_decision
    assert any(a.entity_id == decision.id for a in store.all_audit_entries("decision"))


def test_alert_redelivery_and_query_scope():
    h = auth()
    data = {"alertId": "event-101", "cluster": "prod-eu-1", "service": "example"}
    url = "/api/v1/incidents"
    first = client.post(url, headers=h, json=data)
    assert first.status_code == 201
    assert client.post(url, headers=h, json=data).json()["id"] == first.json()["id"]
    assert client.get(url, headers=h, params={"service": "example"}).json()["total"] == 1
    for path in (url, "/api/v1/decisions"):
        for query in ({"from": "2099-01-01"}, {"to": "1999-01-01"}, {"cluster": "another"}):
            assert client.get(path, headers=h, params=query).json()["total"] == 0
    mttr = client.get("/api/v1/metrics/mttr?gatingMode=noGate", headers=h).json()
    assert mttr["sampleCount"] == 0 and mttr["twynGateMinutes"] is None


def test_a_rolling_repair_does_not_duplicate_the_operator_handoff():
    from app.services.intake import active_signal

    h = auth()
    inc = client.post(
        "/api/v1/incidents",
        headers=h,
        json={
            "cluster": "prod-eu-1",
            "service": "svc",
            "alertId": "generation-1",
            "rawTelemetryRefs": ["monitor:cpu"],
        },
    ).json()
    target = SimpleNamespace(service="svc", cluster="prod-eu-1")
    assert active_signal(target, "cpu")
    assert not active_signal(target, "startup")
    assert not active_signal(SimpleNamespace(service="svc", cluster="prod-us-1"), "cpu")
    assert client.post(f"/api/v1/incidents/{inc['id']}/cancel", headers=h).status_code == 200
    assert not active_signal(target, "cpu")


def test_workload_response_and_latency_budget():
    from app.services.promotion_watch import _problem
    from app.twin.contracts import ResponseContract

    contract = ResponseContract(
        path="health/business", field="checks.canRead", equals=True, max_latency_ms=50
    )
    assert contract.matches({"checks": {"canRead": True}})
    assert not contract.matches({"checks": {"canRead": 1}})
    assert not contract.matches({"checks": []})
    slow = replace(GOOD, max_latency_ms=contract.max_latency_ms)
    assert classify(BEFORE, 0, slow, 0) != DryRunOutcome.CONFIRMED_FIX
    assert (
        _problem(slow, rolled_out=True, restarted=False)
        == "Service latency above the verification limit"
    )


def test_lag_limit_blocks_a_high_weighted_score(monkeypatch):
    f = FidelityInputs(1, 1, 4, 1, source="kube")
    monkeypatch.setenv("TWYN_MAX_DATA_LAG_SECONDS", "3")
    monkeypatch.setenv("TWYN_DATA_LAG_QUERY", "replica_heartbeat_age_seconds")
    monkeypatch.setattr(remediation, "backend", lambda: "kube")
    monkeypatch.setattr(
        remediation,
        "get_fidelity_source",
        lambda: SimpleNamespace(sample=AsyncMock(return_value=f)),
    )
    result, policy = asyncio.run(remediation.decision_sample())
    assert remediation.compute_tfs(1, 1, 4, 1, policy.weights) > policy.tfs_threshold
    assert result is None
