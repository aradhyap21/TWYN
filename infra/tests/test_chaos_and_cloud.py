"""No-cluster checks for the chaos end-to-end run and the GKE setup.

pip install -e "apps/api[dev]" && pytest infra/tests
"""

from __future__ import annotations

import ast
import json
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

INFRA = Path(__file__).resolve().parents[1]
ROOT = INFRA.parent
CI = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
TF = (INFRA / "terraform/gke/main.tf").read_text()


def env_file(path: Path) -> dict[str, str]:
    out = {}
    for line in path.read_text().splitlines():
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            out[k] = v
    return out


def twin_steps() -> list[dict]:
    return CI["jobs"]["twin-e2e"]["steps"]


def test_ci_runs_the_chaos_after_the_crash_loop_and_the_promotion():
    runs = [s.get("run", "") for s in twin_steps()]
    order = [
        next(i for i, r in enumerate(runs) if needle in r)
        for needle in ("crashloop", "e2e_dry_run.py", "e2e_promotion.py", "e2e_chaos.py")
    ]
    assert order == sorted(order)
    chaos = next(s for s in twin_steps() if "e2e_chaos.py" in s.get("run", ""))
    assert set(chaos["env"]["E2E_CHAOS_MODES"].split(",")) == {"oom", "cpu"}
    assert "source infra/kind/twin.env" in chaos["run"]


def test_the_chaos_uses_a_service_the_other_runs_leave_alone():
    chaos = next(s for s in twin_steps() if "e2e_chaos.py" in s.get("run", ""))
    dep = chaos["env"]["E2E_CHAOS_DEPLOYMENT"]
    promotion = (INFRA / "tests/e2e_promotion.py").read_text()
    assert dep not in promotion
    contracts = json.loads(env_file(INFRA / "kind/twin.env")["TWYN_RESPONSE_CONTRACTS"].strip("'"))
    assert dep in contracts  # without a contract the twin can't call it healthy
    load = (INFRA / "k8s/traffic/load.yaml").read_text()
    assert f"http://{dep}.production/" in load  # and without traffic no error rate


def test_the_twin_can_measure_cpu_in_ci():
    assert "TWYN_POD_CPU_QUERY" in env_file(INFRA / "kind/twin.env")
    for d in yaml.safe_load_all((INFRA / "k8s/workloads/order-gateway.yaml").read_text()):
        if d and d["kind"] == "Deployment":
            assert d["spec"]["template"]["spec"]["containers"][0]["resources"]["limits"]["cpu"]


def test_the_chaos_script_is_valid_python_and_checks_each_fault():
    src = (INFRA / "tests/e2e_chaos.py").read_text()
    ast.parse(src)
    for needle in ("OOMKilled", "cpu_saturation", "CONFIRMED_FIX", "RESOLVED", "restart_pod"):
        assert needle in src


# ── GKE ──


def test_terraform_sizes_a_cheap_zonal_pair_by_default():
    assert re.search(r'variable "machine_type" \{[^}]*default = "e2-standard-2"', TF)
    assert re.search(r'variable "node_count" \{[^}]*default\s+= 2', TF)
    assert 'var.zone != "" ? var.zone : var.region' in TF


def test_private_nodes_can_pull_images_and_the_twin_enforces_network_policy():
    assert 'resource "google_compute_router_nat" "pair"' in TF
    assert "enable_private_nodes    = true" in TF
    assert 'datapath_provider = "ADVANCED_DATAPATH"' in TF
    assert "master_authorized_networks_config" in TF


def test_terraform_state_and_variables_are_never_committed():
    ignored = (ROOT / ".gitignore").read_text().split()
    assert {"*.tfstate", "*.tfvars", ".terraform/"} <= set(ignored)


def test_the_gke_env_only_changes_what_differs_from_kind():
    kind, gke = env_file(INFRA / "kind/twin.env"), env_file(INFRA / "gke/twin.env")
    assert set(gke) <= set(kind)
    assert gke["TWYN_PROD_CONTEXT"].endswith("_twyn-prod")
    assert gke["TWYN_TWIN_CONTEXT"].endswith("_twyn-twin")


STUB = """#!/usr/bin/env python3
import json, os, sys
name, args = os.path.basename(sys.argv[0]), sys.argv[1:]
manifest = [sys.stdin.read()] if args[-3:] == ["apply", "-f", "-"] else []
with open(os.environ["STUB_LOG"], "a") as f:
    f.write(json.dumps([name, *args, *manifest]) + "\\n")
line = " ".join(args)
if name == "terraform":
    out = {"location": "us-central1-a", "twin_control_plane_cidr": "172.16.1.0/28"}
    print(out[args[-1]], end="")
elif name == "gcloud" and "get-value project" in line:
    print("my-project")
elif "create token" in line:
    print("a-token")
elif "config view" in line:
    print("a-value", end="")
"""


@pytest.fixture
def gke_up(tmp_path):
    for name in ("kubectl", "gcloud", "terraform"):
        (tmp_path / name).write_text(STUB)
        (tmp_path / name).chmod(0o755)
    log = tmp_path / "log"
    log.write_text("")
    env = {k: v for k, v in os.environ.items() if k not in ("PROD_CONTEXT", "TWIN_CONTEXT")} | {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "STUB_LOG": str(log),
        "HOME": str(tmp_path),
    }
    p = subprocess.run(
        ["bash", str(INFRA / "gke/up.sh")], env=env, capture_output=True, text=True, timeout=30
    )
    return p, [json.loads(x) for x in log.read_text().splitlines()]


def test_gke_up_deploys_what_kind_up_does_to_the_terraform_clusters(gke_up):
    p, calls = gke_up
    assert p.returncode == 0, p.stderr
    creds = [c for c in calls if c[0] == "gcloud" and "get-credentials" in c]
    assert [c[4] for c in creds] == ["twyn-prod", "twyn-twin"]
    assert all("us-central1-a" in c and "my-project" in c for c in creds)
    prod, twin = "gke_my-project_us-central1-a_twyn-prod", "gke_my-project_us-central1-a_twyn-twin"
    kube = [c for c in calls if c[0] == "kubectl"]
    contexts = {c[c.index("--context") + 1] for c in kube if "--context" in c}
    assert contexts == {prod, twin}
    # Isolation goes to the twin only, and probes are admitted from its control-plane range.
    policies = [c for c in kube if any("network-policies.yaml" in a for a in c)]
    assert policies and all(c[2] == twin for c in policies)
    probe = next(c for c in kube if c[-1].startswith("apiVersion") and "ipBlock" in c[-1])
    assert probe[2] == twin and "cidr: 172.16.1.0/28" in probe[-1]
    # Twyn's scoped accounts are written for these clusters.
    assert any("create" in c and "token" in c for c in kube)
