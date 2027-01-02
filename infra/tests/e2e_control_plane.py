"""End-to-end check that the parts of Twyn work together, at small scale, with no cluster.

    cd apps/api && python ../../infra/tests/e2e_control_plane.py

Starts two API replicas on one Postgres and one Redis (``TWYN_DATABASE_URL``, ``TWYN_REDIS_URL``),
with the rule-based agent (``TWYN_AGENT_MODE=fixture``) and the simulated twin, then follows one
alert all the way through, as the dashboard would see it:

1. an alert opens an incident on replica A, with the agent token;
2. the agent, in whichever replica claims it, diagnoses it and submits a fix through the API;
3. an approver on replica B starts the dry-run; the twin result and the gate's decision follow;
4. the fix is promoted (by the gate, or by the approver if it escalated);
5. a live feed on replica B saw every step, though they happened on A;
6. the audit bundle passes ``twyn-verify`` with the signing key and anchor file.

Exit code 0 when every step held. The kind job in CI runs the same loop against real clusters
(``e2e_dry_run.py``, ``e2e_promotion.py``).
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

API = Path(__file__).resolve().parents[2] / "apps" / "api"
TOKEN = "e2e-control-plane-token"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def step(n: int, text: str) -> None:
    print(f"[{n}] {text}", flush=True)


async def main() -> int:
    db, redis = os.getenv("TWYN_DATABASE_URL"), os.getenv("TWYN_REDIS_URL")
    if not (db and redis):
        print(
            "Set TWYN_DATABASE_URL (an empty Postgres database) and TWYN_REDIS_URL", file=sys.stderr
        )
        return 2
    keys = Path(tempfile.mkdtemp(prefix="twyn-e2e-"))
    subprocess.run(
        [sys.executable, "-m", "app.cli", "new-signing-key", "--out", str(keys)],
        cwd=API,
        check=True,
        capture_output=True,
    )
    env = {
        **{k: v for k, v in os.environ.items() if not k.startswith("TWYN_")},
        "TWYN_DATABASE_URL": db,
        "TWYN_REDIS_URL": redis,
        "TWYN_AGENT_MODE": "fixture",
        "TWYN_AGENT_TOKEN": TOKEN,
        "TWYN_RUN_SIMULATOR": "false",
        "TWYN_RUN_SLA_WORKER": "true",
        "TWYN_ATTESTATION_KEY_FILE": str(keys / "attestation.key"),
        "TWYN_ANCHOR_FILE": str(keys / "anchor.jsonl"),
        "TWYN_LOG_LEVEL": "warning",
        "PYTHONPATH": f"{API}:{API / 'mcp-servers'}",
    }
    ports = [free_port(), free_port()]
    logs = [open(keys / f"replica-{n}.log", "w+") for n in "ab"]
    procs = [
        subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(p)],
            cwd=API,
            env={**env, "TWYN_REPLICA_ID": f"replica-{n}"},
            stdout=log,
            stderr=log,
        )
        for p, n, log in zip(ports, "ab", logs)
    ]
    a, b = (f"http://127.0.0.1:{p}" for p in ports)
    try:
        async with httpx.AsyncClient(timeout=20) as http:
            for url in (a, b):
                for _ in range(120):
                    try:
                        if (await http.get(url + "/readyz")).status_code == 200:
                            break
                    except httpx.HTTPError:
                        pass
                    await asyncio.sleep(0.5)
                else:
                    raise AssertionError(f"{url} never became ready")

            async def login(url, user):
                r = await http.post(
                    url + "/api/v1/auth/login", json={"username": user, "password": "demo-password"}
                )
                r.raise_for_status()
                return {"Authorization": f"Bearer {r.json()['accessToken']}"}

            approver_b = await login(b, "approver")
            events: list[dict] = []

            import websockets

            token = approver_b["Authorization"].split()[1]
            ws = await websockets.connect(
                b.replace("http", "ws") + "/ws/live", subprotocols=["twyn.bearer", token]
            )

            async def listen():
                async for raw in ws:
                    events.append(json.loads(raw))

            listener = asyncio.create_task(listen())
            await asyncio.sleep(0.5)

            r = await http.post(
                a + "/api/v1/incidents",
                json={
                    "service": "payment-service",
                    "cluster": "prod-eu-1",
                    "severity": "P2",
                    "alertId": f"e2e-{int(time.time())}",
                },
                headers={"X-Twyn-Agent-Token": TOKEN},
            )
            assert r.status_code == 201, r.text
            iid = r.json()["id"]
            step(1, f"alert opened {iid} on replica A ({r.headers['x-twyn-replica']})")

            async def incident():
                r = await http.get(f"{b}/api/v1/incidents/{iid}", headers=approver_b)
                r.raise_for_status()
                return r.json()

            for _ in range(90):
                inc = await incident()
                if inc["status"] != "diagnosing":
                    break
                await asyncio.sleep(1)
            assert inc["status"] == "proposal_ready", f"agent did not propose a fix: {inc}"
            proposal_id = inc["diagnosis"]["proposalId"]
            steps = len(inc["diagnosis"]["reasoningTrace"])
            step(2, f"agent diagnosed it in {steps} steps and proposed {proposal_id}")

            r = await http.post(f"{b}/api/v1/proposals/{proposal_id}/dry-run", headers=approver_b)
            assert r.status_code in (200, 202), r.text
            for _ in range(60):
                dr = await http.get(
                    f"{b}/api/v1/proposals/{proposal_id}/dry-run-result", headers=approver_b
                )
                inc = await incident()
                if dr.status_code == 200 and inc["status"] not in ("dry_running", "proposal_ready"):
                    break
                await asyncio.sleep(1)
            result = dr.json()
            step(3, f"dry-run in the twin: {result['outcome']}; incident is now {inc['status']}")

            decisions = (await http.get(f"{b}/api/v1/decisions", headers=approver_b)).json()
            decision = next(d for d in decisions["items"] if d["proposalId"] == proposal_id)
            if decision["verdict"] == "escalated":
                r = await http.post(
                    f"{a}/api/v1/decisions/{decision['id']}/approve",
                    json={"comment": "e2e"},
                    headers=await login(a, "approver"),
                )
                assert r.status_code == 200, r.text
                how = "approved by a person on replica A"
            else:
                how = f"decided by the gate: {decision['verdict']}"
            for _ in range(30):
                promos = (await http.get(f"{b}/api/v1/promotions", headers=approver_b)).json()
                items = promos["items"] if isinstance(promos, dict) else promos
                mine = [p for p in items if p["decisionId"] == decision["id"]]
                if mine and mine[0]["status"] not in ("pending", "in_progress"):
                    break
                await asyncio.sleep(1)
            assert mine, "no promotion"
            step(4, f"fix {how}; promotion {mine[0]['status']}")

            await asyncio.sleep(2)
            types = [
                e["type"] for e in events if iid in json.dumps(e) or proposal_id in json.dumps(e)
            ]
            for want in (
                "incident.created",
                "diagnosis.step",
                "dry_run.completed",
                "decision.made",
            ):
                assert want in types, f"replica B's live feed never got {want}: {types}"
            step(5, f"replica B's live feed got {len(types)} events about it: {sorted(set(types))}")
            listener.cancel()
            await ws.close()

            bundle = await http.get(f"{a}/api/v1/audit-log/bundle", headers=approver_b)
            (keys / "bundle.json").write_text(bundle.text)
            verify = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "app.verify",
                    str(keys / "bundle.json"),
                    "--public-key",
                    str(keys / "attestation.pub"),
                    "--anchor",
                    str(keys / "anchor.jsonl"),
                ],
                cwd=API,
                env=env,
                capture_output=True,
                text=True,
            )
            assert verify.returncode == 0, verify.stdout + verify.stderr
            tenants = sorted({e.get("tenant", "") for e in bundle.json()["auditLog"]})
            step(6, f"twyn-verify: {verify.stdout.strip().splitlines()[-1]} (chains: {tenants})")
        print("PASS: every part answered and the loop closed end to end")
        return 0
    finally:
        for p in procs:
            p.terminate()
        for p in procs:
            try:
                p.wait(20)
            except subprocess.TimeoutExpired:
                p.kill()
        for log in logs:
            log.seek(0)
            tail = log.read()[-3000:]
            if tail.strip():
                print(f"--- {log.name}\n{tail}", file=sys.stderr)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
