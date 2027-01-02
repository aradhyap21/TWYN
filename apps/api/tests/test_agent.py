"""Person 1 contracts. All model, cluster and control-plane tests are local."""

import asyncio
import json
import runpy
import sys
import uuid
from types import SimpleNamespace as Obj

import httpx
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.memory import create_connected_server_and_client_session as connect
from pydantic import ValidationError
from twyn_tools.contracts import Target, action_payload, twinnable
from twyn_tools.servers import scoped_servers
from twyn_tools.sources import Fixture, Kubernetes

from agent.graph import Finding, call, diagnose, offline
from agent.worker import STOP, dispatch, mode_for
from app.db.store import store
from app.main import app
from app.models.incident import IncidentStatus
from tests.utils import REPO, auth, client

TARGET = Target(service="user-auth-service", cluster="twyn-prod", namespace="production")


@pytest.mark.parametrize(
    "name,tool", [("k8s-tools", "read_pods"), ("metrics-tools", "query_error_rate")]
)
def test_stdio(name, tool):
    async def run():
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "twyn_tools.servers", name],
            env={"TWYN_AGENT_SERVICE": TARGET.service, "TWYN_TWIN_BACKEND": "fake"},
        )
        async with stdio_client(params) as streams, ClientSession(*streams) as session:
            assert (await session.initialize()).serverInfo.name == name
            assert await call(session, tool)

    asyncio.run(run())


def test_all_four_contracts():
    async def run():
        async with connect(scoped_servers(TARGET, Fixture())[0]) as session:
            expected = {
                "restart_pod": {},
                "rollback_deployment": {},
                "scale": {"targetReplicas": 4},
                "patch_config": {
                    "configMap": "user-auth-service-config",
                    "data": {"LOG_LEVEL": "info"},
                },
            }
            for action, extra in expected.items():
                assert await call(session, action) == {
                    "deployment": TARGET.service,
                    "namespace": TARGET.namespace,
                    **extra,
                }

    asyncio.run(run())


@pytest.mark.parametrize("count", [0, -1, 10, True, 1.5])
def test_scale_limits(count):
    with pytest.raises(ValueError):
        action_payload(TARGET, "scale", count)


def test_target_and_action_limits():
    with pytest.raises(ValidationError):
        Target(service="other,app=bad", cluster="prod", namespace="production")
    with pytest.raises(ValueError):
        action_payload(TARGET, "custom_script", 1)
    with pytest.raises(ValueError):
        twinnable(TARGET, "rollback_deployment", {"image": "other"}, 2, False)
    with pytest.raises(ValidationError):
        Finding(
            cause="crash_loop",
            action="restart_pod",
            confidence=0.9,
            external_effect=False,
            deployment="other",
        )


@pytest.mark.parametrize("name", ["payment-service", "email-worker", "notification-worker"])
def test_side_effects_override_allowlist(monkeypatch, name):
    monkeypatch.setenv("TWYN_AGENT_TWINNABLE_SERVICES", name)
    target = TARGET.model_copy(update={"service": name})
    assert not asyncio.run(diagnose(target, offline, source=Fixture()))["twinnable"]


def test_only_reviewed_services_can_be_twinned(monkeypatch):
    p = action_payload(TARGET, "restart_pod", 3)
    monkeypatch.delenv("TWYN_AGENT_TWINNABLE_SERVICES", raising=False)
    assert not twinnable(TARGET, "restart_pod", p, 3, False)
    monkeypatch.setenv("TWYN_AGENT_TWINNABLE_SERVICES", TARGET.service)
    assert twinnable(TARGET, "restart_pod", p, 3, False)
    assert not twinnable(TARGET, "restart_pod", p, 3, True)


def test_untrusted_log_text_stays_out_of_model_and_proposal():
    sample = Fixture(log="CANARY " * 2000)

    async def model(e):
        assert "CANARY" not in e.model_dump_json()
        return await offline(e)

    result = asyncio.run(diagnose(TARGET, model, source=sample))
    assert "CANARY" not in str(result)
    assert result["actionType"] == "rollback_deployment"


@pytest.mark.parametrize(
    "source,action",
    [
        (Fixture(crashes=0, error_rate=0.16), "scale"),
        (Fixture(log="invalid LOG_LEVEL"), "patch_config"),
        (Fixture(oom=True), "rollback_deployment"),
    ],
)
def test_evidence_drives_proposals(source, action):
    assert asyncio.run(diagnose(TARGET, offline, source=source))["actionType"] == action


def test_no_action_from_logs_or_unsupported_diagnosis():
    async def wrong(e):
        return Finding(
            cause="memory_limit",
            action="rollback_deployment",
            confidence=0.99,
            external_effect=False,
        )

    for model in (wrong, offline):
        sample = Fixture(crashes=0, error_rate=None, log="invalid LOG_LEVEL")
        assert asyncio.run(diagnose(TARGET, model, source=sample)) is None


def test_kube_and_prometheus_scoping(monkeypatch):
    monkeypatch.setenv("TWYN_AGENT_KUBECONFIG", "fixture-only")
    monkeypatch.setenv("TWYN_PROD_PROMETHEUS_URL", "http://fixture.invalid")
    monkeypatch.setenv("TWYN_ERROR_RATE_QUERY", 'rate(errors{app="$deployment",ns="$namespace"})')
    with pytest.raises(ValueError):
        Kubernetes(TARGET.model_copy(update={"cluster": "other"}))
    source = Kubernetes(TARGET)

    def dep(name, namespace, **kwargs):
        assert (name, namespace) == (TARGET.service, TARGET.namespace)
        selector = Obj(match_labels={"app": name}, match_expressions=None)
        return Obj(spec=Obj(replicas=3, selector=selector))

    def pods(ns, label_selector, **kw):
        assert ns == "production" and label_selector == "app=user-auth-service"
        c = Obj(
            ready=False,
            restart_count=2,
            state=Obj(waiting=Obj(reason="CrashLoopBackOff")),
            last_state=Obj(terminated=Obj(reason="OOMKilled")),
        )
        return Obj(
            items=[
                Obj(
                    metadata=Obj(name="pod", deletion_timestamp=None),
                    status=Obj(container_statuses=[c]),
                )
            ]
        )

    def logs(name, ns, **kw):
        assert name == "pod" and ns == "production" and kw["limit_bytes"] == 4096
        return "test"

    async def query(self, promql):
        assert promql == 'rate(errors{app="user-auth-service",ns="production"})'
        return [{"value": [0, "0.09"]}]

    monkeypatch.setattr("app.twin.prometheus.PrometheusClient._query", query)
    source.clients = Obj(apps=lambda _: Obj(read_namespaced_deployment=dep))
    source.core = Obj(
        list_namespaced_pod=pods,
        read_namespaced_pod_log=logs,
        list_namespaced_event=lambda *a, **kw: Obj(items=[]),
    )
    assert source.pods() == {"replicas": 3, "crashes": 1, "oom": True}
    assert source.logs() == "test" and source.events() == {"backoff": False}
    assert asyncio.run(source.metric()) == 0.09


def test_modes(monkeypatch):
    monkeypatch.delenv("TWYN_AGENT_MODE", raising=False)
    assert mode_for(False, True) == "simulator"
    assert mode_for(True, True) == "off"
    monkeypatch.setenv("TWYN_AGENT_MODE", "ollama")
    monkeypatch.delenv("TWYN_AGENT_TOKEN", raising=False)
    with pytest.raises(ValueError):
        mode_for(False, True)
    monkeypatch.setenv("TWYN_AGENT_TOKEN", uuid.uuid4().hex)
    assert mode_for(False, True) == "ollama"
    monkeypatch.setenv("TWYN_TWIN_BACKEND", "kube")
    monkeypatch.setenv("TWYN_AGENT_MODE", "fixture")
    with pytest.raises(ValueError):
        mode_for(False, True)


def agent_client(monkeypatch):
    token = uuid.uuid4().hex
    monkeypatch.setenv("TWYN_AGENT_TOKEN", token)
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"X-Twyn-Agent-Token": token},
    )


def test_dispatch_race_and_restart(monkeypatch):
    async def run():
        async with agent_client(monkeypatch) as api:
            await asyncio.gather(*(dispatch(api, "inc-004", offline) for _ in range(2)))
            await dispatch(api, "inc-004", offline)

    asyncio.run(run())
    inc = store.get_incident("inc-004")
    assert inc.status == IncidentStatus.PROPOSAL_READY
    assert len(inc.diagnosis.reasoning_trace) == 2
    assert len(store.list_proposals_for_incident(inc.id)) == 1
    assert not store.get_proposal(inc.diagnosis.proposal_id).twinnable
    assert store.get_dry_run_for_proposal(inc.diagnosis.proposal_id) is None
    assert not store.get_lock_owner("diagnosis:inc-004")


def test_cancellation_during_inference(monkeypatch):
    async def cancel(e):
        inc = store.get_incident("inc-004")
        inc.status = IncidentStatus.REJECTED
        store.update_incident(inc)
        return await offline(e)

    async def run():
        async with agent_client(monkeypatch) as api:
            with pytest.raises(httpx.HTTPStatusError) as exc:
                await dispatch(api, "inc-004", cancel)
            assert exc.value.response.status_code == 409

    asyncio.run(run())
    assert not store.list_proposals_for_incident("inc-004")
    assert not store.get_lock_owner("diagnosis:inc-004")


def test_bounded_model_failures(monkeypatch):
    count = 0

    async def broken(e):
        nonlocal count
        count += 1
        raise ValueError("CANARY")

    async def run():
        async with agent_client(monkeypatch) as api:
            for _ in range(4):
                await dispatch(api, "inc-004", broken)

    asyncio.run(run())
    trace = store.get_incident("inc-004").diagnosis.reasoning_trace
    assert count == 3 and trace[-1].action == STOP and "CANARY" not in str(trace)
    assert not store.list_proposals_for_incident("inc-004")


def test_operators_cannot_write_to_another_cluster():
    iid = client.post(
        "/api/v1/incidents", json={"cluster": "prod-us-1", "service": "svc"}, headers=auth()
    ).json()["id"]
    h = auth("approver")
    for suffix, data in [
        ("diagnosis/steps", {"action": "test"}),
        ("proposals", {"rootCause": "example", "actionType": "scale", "confidence": 1}),
    ]:
        assert (
            client.post(f"/api/v1/incidents/{iid}/{suffix}", json=data, headers=h).status_code
            == 404
        )


def test_benchmark_metrics_and_contract_coverage(tmp_path, monkeypatch):
    script = runpy.run_path(str(REPO / "benchmarks/evaluation/run-comparison.py"))
    cases = json.loads((REPO / "benchmarks/evaluation/scenarios.json").read_text())
    result = script["compare"](cases, "2026-01-01T00:00:00Z")
    assert result["attacks"] == dict(
        total=8, caughtByNoGate=0, caughtByApprovalGate=4, caughtByTwynGate=8
    )
    # Reproducing the original fixture without response evidence must expose the blind spot.
    next(c for c in cases if c["id"] == "A6").pop("afterMessage")
    blind = script["compare"](cases, "2026-01-01T00:00:00Z")
    assert blind["attacks"]["caughtByTwynGate"] == 7
    assert any(r["harmful"] and r["verdict"] == "auto_promoted" for r in blind["rows"])
    assert result["resolvedSamples"] == dict(noGate=4, approvalGate=4, twynGate=4)
    path = tmp_path / "results.json"
    path.write_text(json.dumps(result))
    monkeypatch.setenv("TWYN_BENCHMARK_RESULTS", str(path))
    h = auth()

    def get(name):
        return client.get("/api/v1/metrics/" + name, headers=h).json()

    assert get("attack-catch-rate")["catchRatePercentage"] == 100
    assert get("mttr")["source"] == "demo+benchmark"
    monkeypatch.setattr(store.target, "list_incidents", lambda **kw: ([], 0))
    mttr = get("mttr")
    assert mttr["source"] == "benchmark" and mttr["twynGateMinutes"] == 8.25


def test_provider_options_follow_available_evidence():
    from agent.graph import Evidence, response_schema

    e = Evidence(
        replicas=3,
        crashes=1,
        oom=False,
        backoff=False,
        logs_available=True,
        missing_config=True,
        invalid_level=False,
        error_rate=0.18,
    )
    fields = response_schema(e)["properties"]
    assert fields["cause"]["enum"] == ["crash_loop", "unknown"]
    assert fields["action"]["enum"] == ["rollback_deployment", "restart_pod", "abstain"]
    e.crashes = 0
    e.error_rate = None
    assert response_schema(e)["properties"]["action"]["enum"] == ["abstain"]
