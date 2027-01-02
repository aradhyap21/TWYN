#!/usr/bin/env python3
"""Load test for the Twyn control plane: many users on the dashboard, alerts arriving, live feeds.

    python benchmarks/load/loadtest.py --base-url http://localhost:8000 --users 50 --duration 120
    python benchmarks/load/loadtest.py --profile smoke          # 15 s, 5 users: a quick trial

Each virtual user signs in once, then loops: pick a request by weight (see ``SCENARIO``), send
it, wait ``--think`` seconds. Alongside them, ``--sockets`` live-feed clients stay connected and
time how long each new incident takes to reach them (the event-bus path across replicas), and
``--alerts-per-second`` incidents are opened with the agent token (the write path: locks,
audit entries and events).

Several ``--base-url`` values (comma-separated) send each user to one of them in turn, which is how
to load individual replicas without a load balancer. Replies carry ``X-Twyn-Replica``, so the
report shows how requests were spread.

It writes a JSON report (``--out``) and exits 1 if any target in ``--slo`` is missed, 2 if it
could not run. Needs only ``httpx`` and ``websockets`` (both API dependencies).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import statistics
import sys
import time
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import httpx

HERE = Path(__file__).resolve().parent

# name -> (weight, method, path). {incident} is filled from the user's own incident list.
SCENARIO: dict[str, tuple[int, str, str]] = {
    "list_incidents": (30, "GET", "/api/v1/incidents?page=1&pageSize=20"),
    "incident_detail": (20, "GET", "/api/v1/incidents/{incident}"),
    "approvals_queue": (10, "GET", "/api/v1/decisions?verdict=escalated"),
    "audit_page": (10, "GET", "/api/v1/audit-log?page=1&pageSize=50"),
    "twin_status": (10, "GET", "/api/v1/twin/status"),
    "metrics_mttr": (5, "GET", "/api/v1/metrics/mttr"),
    "metrics_bad_promotions": (5, "GET", "/api/v1/metrics/bad-promotion-rate"),
    "me": (5, "GET", "/api/v1/auth/me"),
    "readyz": (5, "GET", "/readyz"),
}

PROFILES = {
    "smoke": {"users": 5, "duration": 15, "sockets": 2, "alerts_per_second": 0.5},
    "standard": {"users": 50, "duration": 120, "sockets": 20, "alerts_per_second": 2},
    "stress": {"users": 200, "duration": 300, "sockets": 100, "alerts_per_second": 10},
}


@dataclass
class Stats:
    latencies: dict[str, list[float]] = field(default_factory=lambda: defaultdict(list))
    errors: Counter = field(default_factory=Counter)
    statuses: Counter = field(default_factory=Counter)
    replicas: Counter = field(default_factory=Counter)
    feed_latencies: list[float] = field(default_factory=list)
    feed_missed: int = 0
    started: float = 0.0
    ended: float = 0.0

    def record(self, name: str, seconds: float, response: Optional[httpx.Response], err: str = ""):
        self.latencies[name].append(seconds)
        if response is not None:
            self.statuses[f"{name}:{response.status_code}"] += 1
            replica = response.headers.get("x-twyn-replica")
            if replica:
                self.replicas[replica] += 1
            if response.status_code >= 400:
                self.errors[name] += 1
        else:
            self.errors[name] += 1
            self.statuses[f"{name}:{err or 'error'}"] += 1


def pct(xs: list[float], p: float) -> Optional[float]:
    if not xs:
        return None
    xs = sorted(xs)
    k = max(0, min(len(xs) - 1, round(p / 100 * (len(xs) - 1))))
    return xs[k]


def ms(x: Optional[float]) -> Optional[float]:
    return None if x is None else round(x * 1000, 1)


async def sign_in(client: httpx.AsyncClient, base: str, user: str, password: str) -> str:
    r = await client.post(
        f"{base}/api/v1/auth/login", json={"username": user, "password": password}
    )
    if r.status_code != 200:
        raise RuntimeError(f"sign-in as {user} on {base} failed: {r.status_code} {r.text[:200]}")
    return r.json()["accessToken"]


async def virtual_user(i: int, args, bases: list[str], stats: Stats, stop: float) -> None:
    base = bases[i % len(bases)]
    names, weights = list(SCENARIO), [w for w, _, _ in SCENARIO.values()]
    async with httpx.AsyncClient(timeout=args.timeout) as client:
        t0 = time.perf_counter()
        try:
            token = await sign_in(client, base, args.user, args.password)
            stats.record("login", time.perf_counter() - t0, _Ok())
        except Exception as e:
            stats.record("login", time.perf_counter() - t0, None, type(e).__name__)
            return
        headers = {"Authorization": f"Bearer {token}"}
        incidents: list[str] = []
        rng = random.Random(i)
        await asyncio.sleep(rng.random() * args.think)  # don't all start on the same tick
        while time.monotonic() < stop:
            name = rng.choices(names, weights)[0]
            _, method, path = SCENARIO[name]
            if "{incident}" in path:
                if not incidents:
                    name, path = "list_incidents", SCENARIO["list_incidents"][2]
                else:
                    path = path.format(incident=rng.choice(incidents))
            t = time.perf_counter()
            try:
                r = await client.request(method, base + path, headers=headers)
                stats.record(name, time.perf_counter() - t, r)
                if name == "list_incidents" and r.status_code == 200:
                    incidents = [x["id"] for x in r.json().get("items", [])][:20] or incidents
            except httpx.HTTPError as e:
                stats.record(name, time.perf_counter() - t, None, type(e).__name__)
            await asyncio.sleep(rng.expovariate(1 / args.think) if args.think else 0)


class _Ok:
    """Stands in for a response when only the timing matters."""

    status_code = 200
    headers: dict[str, str] = {}


async def alert_source(args, bases: list[str], stats: Stats, stop: float, sent: dict) -> None:
    """Open incidents at a steady rate, as alert webhooks or the agent would."""
    if args.alerts_per_second <= 0:
        return
    token = args.agent_token or os.getenv("TWYN_AGENT_TOKEN", "")
    async with httpx.AsyncClient(timeout=args.timeout) as client:
        if token:
            headers = {"X-Twyn-Agent-Token": token}
        else:  # an approver or admin may open incidents too
            session = await sign_in(client, bases[0], args.user, args.password)
            headers = {"Authorization": f"Bearer {session}"}
        interval, n = 1 / args.alerts_per_second, 0
        clusters = args.clusters.split(",")
        next_at = time.monotonic()
        while time.monotonic() < stop:
            base = bases[n % len(bases)]
            body = {
                "service": rng_service(n),
                "cluster": clusters[n % len(clusters)],
                "severity": "P3",
                "alertId": f"load-{args.run_id}-{n}",
            }
            # The API names an alert's incident after it, so the id is known before the reply
            # (whose event can reach a live feed before the reply reaches us).
            key = f"{body['cluster']}/{body['service']}/{body['alertId']}"
            iid = "inc-" + uuid.uuid5(uuid.NAMESPACE_URL, key).hex
            t = time.perf_counter()
            sent[iid] = t
            try:
                r = await client.post(f"{base}/api/v1/incidents", json=body, headers=headers)
                stats.record("open_incident", time.perf_counter() - t, r)
                if r.status_code != 201:
                    sent.pop(iid, None)
            except httpx.HTTPError as e:
                stats.record("open_incident", time.perf_counter() - t, None, type(e).__name__)
            n += 1
            next_at += interval
            await asyncio.sleep(max(0.0, next_at - time.monotonic()))


def rng_service(n: int) -> str:
    return ("payment-service", "order-gateway", "user-auth-service")[n % 3]


async def feed_listener(i: int, args, bases: list[str], stats: Stats, stop: float, sent, seen):
    """A dashboard's live feed: measures how long a new incident takes to reach it."""
    import websockets

    base = bases[(i + 1) % len(bases)]  # a different replica from the one the alert went to
    async with httpx.AsyncClient(timeout=args.timeout) as client:
        token = await sign_in(client, base, args.user, args.password)
    url = base.replace("http", "ws", 1) + "/ws/live"
    try:
        async with websockets.connect(url, subprotocols=["twyn.bearer", token]) as ws:
            while time.monotonic() < stop + 5:
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=1)
                except asyncio.TimeoutError:
                    continue
                msg = json.loads(raw)
                payload = msg.get("payload") or msg.get("data") or {}
                iid = payload.get("id") or payload.get("incidentId")
                if iid in sent and (i, iid) not in seen:
                    seen.add((i, iid))
                    stats.feed_latencies.append(time.perf_counter() - sent[iid])
    except Exception as e:
        stats.errors["live_feed"] += 1
        stats.statuses[f"live_feed:{type(e).__name__}"] += 1


def report(args, stats: Stats, sent: dict, seen: set) -> dict[str, Any]:
    elapsed = max(stats.ended - stats.started, 1e-9)
    per = {}
    total = errors = 0
    for name, xs in sorted(stats.latencies.items()):
        total += len(xs)
        errors += stats.errors[name]
        per[name] = {
            "requests": len(xs),
            "errors": stats.errors[name],
            "p50Ms": ms(pct(xs, 50)),
            "p95Ms": ms(pct(xs, 95)),
            "p99Ms": ms(pct(xs, 99)),
            "maxMs": ms(max(xs) if xs else None),
        }
    reads = [x for n, xs in stats.latencies.items() if n in SCENARIO for x in xs]
    writes = stats.latencies.get("open_incident", [])
    expected = len(sent) * args.sockets
    stats.feed_missed = max(0, expected - len(seen))
    return {
        "format": "twyn-load/1",
        "runId": args.run_id,
        "target": args.base_url,
        "config": {
            "users": args.users,
            "durationSeconds": args.duration,
            "thinkSeconds": args.think,
            "sockets": args.sockets,
            "alertsPerSecond": args.alerts_per_second,
        },
        "elapsedSeconds": round(elapsed, 1),
        "requests": total,
        "requestsPerSecond": round(total / elapsed, 1),
        "errorRatePercent": round(100 * errors / total, 2) if total else None,
        "reads": {
            "p50Ms": ms(pct(reads, 50)),
            "p95Ms": ms(pct(reads, 95)),
            "p99Ms": ms(pct(reads, 99)),
        },
        "writes": {
            "p50Ms": ms(pct(writes, 50)),
            "p95Ms": ms(pct(writes, 95)),
            "p99Ms": ms(pct(writes, 99)),
        },
        "liveFeed": {
            "deliveries": len(stats.feed_latencies),
            "expected": expected,
            "missed": stats.feed_missed,
            "p50Ms": ms(pct(stats.feed_latencies, 50)),
            "p95Ms": ms(pct(stats.feed_latencies, 95)),
            "meanMs": ms(statistics.fmean(stats.feed_latencies)) if stats.feed_latencies else None,
        },
        "byEndpoint": per,
        "byReplica": dict(stats.replicas),
        "statuses": dict(stats.statuses),
    }


def check_slo(result: dict[str, Any], slo: dict[str, Any]) -> list[str]:
    """Each missed target, as a sentence. A target with no measurement is not checked."""
    missed = []

    def over(label: str, value: Optional[float], limit: Optional[float]) -> None:
        if value is not None and limit is not None and value > limit:
            missed.append(f"{label} is {value}, over the target of {limit}")

    over("read p95 (ms)", result["reads"]["p95Ms"], slo.get("readP95Ms"))
    over("read p99 (ms)", result["reads"]["p99Ms"], slo.get("readP99Ms"))
    over("write p95 (ms)", result["writes"]["p95Ms"], slo.get("writeP95Ms"))
    over("error rate (%)", result["errorRatePercent"], slo.get("maxErrorRatePercent"))
    over("live feed p95 (ms)", result["liveFeed"]["p95Ms"], slo.get("liveFeedP95Ms"))
    feed = result["liveFeed"]
    if feed["expected"] and slo.get("maxLiveFeedMissPercent") is not None:
        over(
            "live feed missed (%)",
            round(100 * feed["missed"] / feed["expected"], 2),
            slo["maxLiveFeedMissPercent"],
        )
    minimum = slo.get("minRequestsPerSecond")
    if minimum is not None and result["requestsPerSecond"] < minimum:
        missed.append(f"throughput is {result['requestsPerSecond']} req/s, under {minimum}")
    return missed


async def run(args) -> dict[str, Any]:
    bases = [b.rstrip("/") for b in args.base_url.split(",") if b.strip()]
    stats, sent, seen = Stats(), {}, set()
    async with httpx.AsyncClient(timeout=args.timeout) as client:
        for b in bases:  # fail fast, before any load, if a target is down
            r = await client.get(b + "/readyz")
            if r.status_code != 200:
                raise RuntimeError(f"{b} is not ready: {r.status_code} {r.text[:200]}")
    stats.started = time.perf_counter()
    stop = time.monotonic() + args.duration
    listeners = [
        asyncio.create_task(feed_listener(i, args, bases, stats, stop, sent, seen))
        for i in range(args.sockets)
    ]
    await asyncio.sleep(1 if args.sockets else 0)  # sockets subscribed before the first alert
    tasks = [
        asyncio.create_task(virtual_user(i, args, bases, stats, stop)) for i in range(args.users)
    ]
    tasks.append(asyncio.create_task(alert_source(args, bases, stats, stop, sent)))
    await asyncio.gather(*tasks)
    stats.ended = time.perf_counter()
    await asyncio.gather(*listeners)
    return report(args, stats, sent, seen)


def parse(argv: Optional[list[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--base-url", default=os.getenv("TWYN_LOAD_BASE_URL", "http://localhost:8000"))
    p.add_argument(
        "--profile", choices=PROFILES, help="preset users, duration, sockets, alert rate"
    )
    p.add_argument("--users", type=int)
    p.add_argument("--duration", type=float, help="seconds")
    p.add_argument("--sockets", type=int, help="live-feed clients")
    p.add_argument("--alerts-per-second", type=float)
    p.add_argument(
        "--think", type=float, default=1.0, help="mean seconds between a user's requests"
    )
    p.add_argument("--timeout", type=float, default=10.0)
    p.add_argument("--user", default="admin")
    p.add_argument("--password", default=os.getenv("TWYN_DEMO_PASSWORD", "demo-password"))
    p.add_argument("--agent-token", default="")
    p.add_argument("--clusters", default="prod-eu-1,prod-us-1", help="clusters alerts go to")
    p.add_argument("--slo", default=str(HERE / "slo.json"))
    p.add_argument("--out", default="", help="report file (default: print only)")
    p.add_argument("--run-id", default=time.strftime("%Y%m%dT%H%M%S"))
    args = p.parse_args(argv)
    preset = PROFILES[args.profile or "standard"]
    for k, v in preset.items():
        if getattr(args, k) is None:
            setattr(args, k, v)
    return args


def main(argv: Optional[list[str]] = None) -> int:
    args = parse(argv)
    try:
        slo = json.loads(Path(args.slo).read_text()) if args.slo else {}
        result = asyncio.run(run(args))
    except (OSError, ValueError, RuntimeError, httpx.HTTPError) as e:
        print(f"ERROR {e}", file=sys.stderr)
        return 2
    missed = check_slo(result, slo)
    result["slo"] = {"targets": slo, "missed": missed, "passed": not missed}
    text = json.dumps(result, indent=2)
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(text + "\n")
    print(text)
    for m in missed:
        print(f"MISSED {m}", file=sys.stderr)
    print(
        ("PASS" if not missed else "FAIL") + f": {result['requests']} requests, "
        f"{result['requestsPerSecond']} req/s, read p95 {result['reads']['p95Ms']} ms",
        file=sys.stderr,
    )
    return 1 if missed else 0


if __name__ == "__main__":
    raise SystemExit(main())
