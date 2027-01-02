"""Twyn's own control plane on Kubernetes: the blue/green API, KEDA autoscaling, the release.

No cluster needed. ``bluegreen.sh`` runs for real against a stub ``kubectl`` that keeps the state
of the two slots, the Services and the ScaledObject, and can be told to fail at any step.

    pip install -e "apps/api[dev]" && pytest infra/tests/test_control_plane.py
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

INFRA = Path(__file__).resolve().parents[1]
CP = INFRA / "k8s" / "control-plane"
SCRIPT = INFRA / "release" / "bluegreen.sh"


def docs(name: str) -> list[dict]:
    return [d for d in yaml.safe_load_all((CP / name).read_text()) if d]


ALL = [d for f in sorted(CP.glob("*.yaml")) for d in docs(f.name)]


def one(kind: str, name: str) -> dict:
    [d] = [d for d in ALL if d["kind"] == kind and d["metadata"]["name"] == name]
    return d


BLUE, GREEN = one("Deployment", "twyn-api-blue"), one("Deployment", "twyn-api-green")


# ── Manifests ──


def test_everything_lives_in_twyn_system():
    assert {d["metadata"]["namespace"] for d in ALL} == {"twyn-system"}


def test_the_two_slots_differ_only_in_their_slot_and_size():
    def norm(d: dict, slot: str) -> str:
        d = json.loads(json.dumps(d))
        d["spec"].pop("replicas")
        return json.dumps(d, sort_keys=True).replace(slot, "SLOT")

    assert norm(BLUE, "blue") == norm(GREEN, "green")
    assert BLUE["spec"]["replicas"] >= 2 and GREEN["spec"]["replicas"] == 0


@pytest.mark.parametrize("dep", [BLUE, GREEN], ids=["blue", "green"])
def test_each_slot_names_itself_and_is_probed(dep):
    slot = dep["metadata"]["labels"]["slot"]
    pod = dep["spec"]["template"]
    assert pod["metadata"]["labels"] == {"app": "twyn-api", "slot": slot}
    [c] = pod["spec"]["containers"]
    env = {e["name"]: e for e in c["env"]}
    assert env["TWYN_SLOT"]["value"] == slot
    assert env["TWYN_REPLICA_ID"]["valueFrom"]["fieldRef"]["fieldPath"] == "metadata.name"
    assert c["readinessProbe"]["httpGet"]["path"] == "/readyz"
    assert c["livenessProbe"]["httpGet"]["path"] == "/healthz"
    assert c["lifecycle"]["preStop"], "pods must leave the Service before they stop"
    assert c["securityContext"]["readOnlyRootFilesystem"] is True
    assert pod["spec"]["automountServiceAccountToken"] is False
    # Never two API pods of a slot down at once during its own rolling update
    assert dep["spec"]["strategy"]["rollingUpdate"]["maxUnavailable"] == 0


def test_config_passes_the_apis_production_checks():
    cfg = one("ConfigMap", "twyn-api-config")["data"]
    assert cfg["TWYN_ENV"] == "production" and cfg["TWYN_SEED_DEMO"] == "false"
    assert cfg["TWYN_TWIN_BACKEND"] == "kube"
    assert float(cfg["TWYN_PROMOTION_WATCH_SECONDS"]) > 0
    mounts = {
        m["mountPath"] for m in BLUE["spec"]["template"]["spec"]["containers"][0]["volumeMounts"]
    }
    for key in ("TWYN_ATTESTATION_KEY_FILE", "TWYN_ANCHOR_FILE", "TWYN_APPLIER_KUBECONFIG"):
        assert any(cfg[key].startswith(m + "/") for m in mounts), key
    # Every replica appends to one anchor file
    assert one("PersistentVolumeClaim", "twyn-anchor")["spec"]["accessModes"] == ["ReadWriteMany"]


def test_live_and_preview_services_point_at_different_slots():
    live, preview = one("Service", "twyn-api"), one("Service", "twyn-api-preview")
    assert live["spec"]["selector"] == {"app": "twyn-api", "slot": "blue"}
    assert preview["spec"]["selector"] == {"app": "twyn-api", "slot": "green"}
    assert live["metadata"]["annotations"]["twyn.dev/live-slot"] == "blue"
    port = BLUE["spec"]["template"]["spec"]["containers"][0]["ports"][0]["containerPort"]
    assert {p["targetPort"] for s in (live, preview) for p in s["spec"]["ports"]} == {port}


def test_disruption_budgets_cover_both_slots():
    for slot in ("blue", "green"):
        pdb = one("PodDisruptionBudget", f"twyn-api-{slot}")
        assert pdb["spec"]["selector"]["matchLabels"] == {"app": "twyn-api", "slot": slot}
        assert pdb["spec"]["minAvailable"] >= 1


def test_keda_scales_the_live_slot_on_backlog_and_cpu():
    so = one("ScaledObject", "twyn-api")
    assert so["spec"]["scaleTargetRef"]["name"] == "twyn-api-blue"
    assert so["spec"]["minReplicaCount"] >= 2, "one pod or node may fail without an outage"
    assert so["spec"]["maxReplicaCount"] > so["spec"]["minReplicaCount"]
    triggers = {t["type"]: t for t in so["spec"]["triggers"]}
    assert set(triggers) == {"postgresql", "cpu"}
    auth = triggers["postgresql"]["authenticationRef"]["name"]
    assert (
        one("TriggerAuthentication", auth)["spec"]["secretTargetRef"][0]["parameter"]
        == "connection"
    )
    down = so["spec"]["advanced"]["horizontalPodAutoscalerConfig"]["behavior"]["scaleDown"]
    assert down["stabilizationWindowSeconds"] >= 120


def test_the_backlog_query_matches_the_schema():
    """The statuses KEDA counts must be real incident statuses, in a real column."""
    import re

    from app.db.sql import incidents
    from app.models.incident import IncidentStatus

    so = one("ScaledObject", "twyn-api")
    query = next(t for t in so["spec"]["triggers"] if t["type"] == "postgresql")["metadata"][
        "query"
    ]
    assert re.search(r"FROM incidents\b", query) and "status" in incidents.c
    counted = set(re.findall(r"'([a-z_]+)'", query))
    assert counted and counted <= {s.value for s in IncidentStatus}
    # Waiting for a person is not work a replica can do
    assert IncidentStatus.AWAITING_APPROVAL.value not in counted


# ── bluegreen.sh, against a stateful stub kubectl ──

STUB = r"""#!/usr/bin/env python3
import json, os, re, sys
args = sys.argv[1:]
state_file = os.environ["STUB_STATE"]
s = json.load(open(state_file))
s["log"].append(args)
fail = set(filter(None, os.environ.get("STUB_FAIL", "").split(",")))
# Drop --context=... and -n <namespace>: the rest is the command itself
rest, skip = [], False
for a in args:
    if skip or a.startswith("--context="):
        skip = False
        continue
    if a == "-n":
        skip = True
        continue
    rest.append(a)
line = " ".join(rest)
out, code = "", 0

def dep(name):
    return s["deployments"][name.split("/")[-1]]

def slot_serving(service):
    slot = s["services"][service]
    return slot if dep("twyn-api-" + slot)["replicas"] > 0 and f"down-{slot}" not in fail else None

if rest[:2] == ["get", "service"] and rest[2] == "twyn-api":
    out = s["services"]["twyn-api"]
elif rest[0] == "get" and rest[1].startswith("deployment/"):
    d = dep(rest[1])
    out = str(d["replicas"]) if ".spec.replicas" in line else d["image"]
elif rest[0] == "get" and rest[1] == "endpointslices":
    slot = slot_serving("twyn-api")
    out = f"twyn-api-{slot}-aaaa twyn-api-{slot}-bbbb" if slot else ""
    if "mixed-endpoints" in fail:
        out += " twyn-api-blue-old"
elif rest[0] == "patch" and rest[1] == "service":
    body = json.loads(rest[rest.index("-p") + 1])
    s["services"][rest[2]] = body["spec"]["selector"]["slot"]
elif rest[0] == "patch" and rest[1] == "scaledobject":
    if "keda" in fail:
        code = 1
    else:
        s["scaledobject"] = json.loads(rest[rest.index("-p") + 1])["spec"]["scaleTargetRef"]["name"]
elif rest[0] == "annotate":
    pass
elif rest[0] == "scale":
    dep(rest[1])["replicas"] = int(rest[2].split("=")[1])
elif rest[:2] == ["rollout", "status"]:
    name = rest[2].split("/")[-1]
    code = 1 if f"rollout-{name}" in fail else 0
elif rest[:2] == ["set", "image"]:
    d = dep(rest[2])
    d["image"] = rest[3].split("=", 1)[1]
elif rest[0] == "exec":
    cmd = rest[rest.index("--") + 1:]
    if cmd[:3] == ["python", "-m", "app.cli"]:
        code = 1 if "migrate" in fail else 0
        s["migrated"] = s.get("migrated", 0) + 1
    else:
        service = re.search(r"http://([a-z-]+)\.", cmd[-1]).group(1)
        slot = slot_serving(service)
        if slot:
            out = json.dumps({"status": "ready", "slot": slot}, separators=(",", ":"))
        else:
            code = 22
else:
    print("unexpected: " + line, file=sys.stderr)
    code = 3
json.dump(s, open(state_file, "w"))
print(out, end="")
sys.exit(code)
"""


@pytest.fixture
def release(tmp_path):
    (tmp_path / "kubectl").write_text(STUB)
    (tmp_path / "kubectl").chmod(0o755)
    (tmp_path / "sleep").write_text("#!/bin/sh\nexit 0\n")
    (tmp_path / "sleep").chmod(0o755)
    state = tmp_path / "state.json"

    def go(*args: str, live: str = "blue", fail: str = ""):
        idle = "green" if live == "blue" else "blue"
        state.write_text(
            json.dumps(
                {
                    "log": [],
                    "services": {"twyn-api": live, "twyn-api-preview": idle},
                    "scaledobject": f"twyn-api-{live}",
                    "deployments": {
                        f"twyn-api-{live}": {"replicas": 3, "image": "api:old"},
                        f"twyn-api-{idle}": {"replicas": 0, "image": "api:older"},
                        "twyn-web": {"replicas": 2, "image": "web:old"},
                    },
                }
            )
        )
        p = subprocess.run(
            ["bash", str(SCRIPT), "ctx", *args],
            env={
                **os.environ,
                "PATH": f"{tmp_path}:{os.environ['PATH']}",
                "STUB_STATE": str(state),
                "STUB_FAIL": fail,
                "TWYN_RELEASE_BAKE_SECONDS": "1",
            },
            capture_output=True,
            text=True,
            timeout=30,
        )
        return p, json.loads(state.read_text())

    return go


def test_a_release_moves_traffic_and_autoscaling_to_the_idle_slot(release):
    p, s = release("api:new", "web:new")
    assert p.returncode == 0, p.stderr
    assert s["services"] == {"twyn-api": "green", "twyn-api-preview": "blue"}
    assert s["scaledobject"] == "twyn-api-green"
    d = s["deployments"]
    assert d["twyn-api-green"] == {"replicas": 3, "image": "api:new"}  # the live slot's size
    assert d["twyn-api-blue"]["replicas"] == 0 and d["twyn-api-blue"]["image"] == "api:old"
    assert d["twyn-web"]["image"] == "web:new"
    assert s["migrated"] == 1
    # Autoscaling moves before the traffic does, so the new slot is never left unscaled
    patches = [a for a in s["log"] if "patch" in a]
    assert "scaledobject" in patches[0]


def test_it_works_from_either_slot(release):
    p, s = release("api:new", "web:new", live="green")
    assert p.returncode == 0, p.stderr
    assert (
        s["services"]["twyn-api"] == "blue" and s["deployments"]["twyn-api-green"]["replicas"] == 0
    )


@pytest.mark.parametrize("fail", ["rollout-twyn-api-green", "migrate", "down-green"])
def test_a_failure_before_the_switch_never_touches_production(release, fail):
    p, s = release("api:new", "web:new", fail=fail)
    assert p.returncode == 1
    assert s["services"] == {"twyn-api": "blue", "twyn-api-preview": "green"}
    assert s["scaledobject"] == "twyn-api-blue"
    assert s["deployments"]["twyn-api-blue"] == {"replicas": 3, "image": "api:old"}
    assert s["deployments"]["twyn-api-green"] == {"replicas": 0, "image": "api:older"}
    assert s["deployments"]["twyn-web"]["image"] == "web:old"
    assert not any("patch" in a for a in s["log"])


@pytest.mark.parametrize("fail", ["mixed-endpoints", "rollout-twyn-web"])
def test_a_failure_after_the_switch_goes_back_to_the_old_slot(release, fail):
    p, s = release("api:new", "web:new", fail=fail)
    assert p.returncode == 1, p.stderr
    assert "Production is on the blue slot again" in p.stderr
    assert s["services"] == {"twyn-api": "blue", "twyn-api-preview": "green"}
    assert s["scaledobject"] == "twyn-api-blue"
    assert s["deployments"]["twyn-api-blue"]["replicas"] == 3
    assert s["deployments"]["twyn-web"]["image"] == "web:old"


def test_it_says_so_when_even_the_switch_back_fails(release):
    p, s = release("api:new", "web:new", fail="rollout-twyn-web,rollout-twyn-api-blue")
    assert p.returncode == 2
    assert "Inspect twyn-api-blue and twyn-api-green now" in p.stderr


def test_switch_back_returns_to_the_previous_slot(release):
    p, s = release("--switch-back", live="green")
    assert p.returncode == 0, p.stderr
    assert s["services"] == {"twyn-api": "blue", "twyn-api-preview": "green"}
    assert s["scaledobject"] == "twyn-api-blue"
    assert s["deployments"]["twyn-api-blue"]["replicas"] == 3
    assert s["deployments"]["twyn-api-green"]["replicas"] == 0


def test_migrations_can_be_skipped(release, monkeypatch):
    monkeypatch.setenv("TWYN_RELEASE_MIGRATE", "false")
    p, s = release("api:new", "web:new")
    assert p.returncode == 0, p.stderr
    assert "migrated" not in s


def test_it_refuses_a_service_that_points_at_no_slot(release):
    p, _ = release("api:new", "web:new", live="purple")
    assert p.returncode == 1 and "does not point at a slot" in p.stderr
