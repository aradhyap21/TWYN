"""Run a disposable loopback API and exercise two proposals. Never point at an existing API."""

import argparse
import json
import os
import socket
import subprocess
import sys
import time
import uuid

import httpx


def exercise(client):
    for _ in range(100):
        try:
            if client.get("/readyz").json()["status"] == "ready":
                break
        except httpx.ConnectError:
            pass
        time.sleep(0.2)
    else:
        raise RuntimeError("Local API did not start")
    login = client.post(
        "/api/v1/auth/login", json={"username": "admin", "password": "demo-password"}
    )
    client.headers["Authorization"] = "Bearer " + login.raise_for_status().json()["accessToken"]

    def get(path):
        return client.get("/api/v1/" + path).raise_for_status().json()

    results = []
    for service in ("user-auth-service", "payment-service"):
        body = {"service": service, "cluster": "prod-eu-1", "triggerSource": "manual"}
        inc = client.post("/api/v1/incidents", json=body).raise_for_status().json()
        iid = inc["id"]
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            inc = get("incidents/" + iid)
            if inc["status"] != "diagnosing":
                break
            time.sleep(0.5)
        assert inc["status"] == "proposal_ready", inc
        steps = [s["action"] for s in inc["diagnosis"]["reasoningTrace"]]
        assert steps[-2:] == ["Model reasoning", "Validate remedy"], steps
        [proposal] = get(f"incidents/{iid}/proposals")
        pid = proposal["id"]
        assert proposal["actionType"] == "rollback_deployment"
        assert proposal["actionPayload"]["deployment"] == service
        assert proposal["twinnable"] == (service == "user-auth-service")
        assert not any(d["proposalId"] == pid for d in get("decisions")["items"])
        # Separate, authenticated operator action. The agent cannot start a dry-run.
        dry = client.post(f"/api/v1/proposals/{pid}/dry-run?wait=true").raise_for_status().json()
        decision = next(d for d in get("decisions")["items"] if d["proposalId"] == pid)
        assert decision["verdict"] == ("auto_promoted" if proposal["twinnable"] else "escalated")
        results.append(
            dict(
                incident=iid,
                service=service,
                action=proposal["actionType"],
                twinnable=proposal["twinnable"],
                outcome=dry["outcome"],
                verdict=decision["verdict"],
                status=get("incidents/" + iid)["status"],
            )
        )
    print(
        json.dumps(
            dict(
                twin="fake",
                incidents=results,
                mttr=get("metrics/mttr"),
                attacks=get("metrics/attack-catch-rate"),
            ),
            indent=2,
        )
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", choices=["fixture", "ollama"], default="fixture")
    args = parser.parse_args()
    env = {
        k: v
        for k, v in os.environ.items()
        if k in {"PATH", "HOME", "TWYN_AGENT_MODEL", "TWYN_OLLAMA_URL", "TWYN_BENCHMARK_RESULTS"}
    }
    env.update(
        TWYN_ENV="development",
        TWYN_TWIN_BACKEND="fake",
        TWYN_AGENT_MODE=args.model,
        TWYN_AGENT_TOKEN=uuid.uuid4().hex,
        TWYN_AGENT_TWINNABLE_SERVICES="user-auth-service",
        TWYN_RUN_TFS="false",
        TWYN_RUN_SLA_WORKER="false",
        TWYN_LOG_LEVEL="warning",
    )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--log-level",
            "warning",
        ],
        env=env,
    )
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False) as client:
            exercise(client)
    finally:
        proc.terminate()
        proc.wait(timeout=15)


if __name__ == "__main__":
    main()
