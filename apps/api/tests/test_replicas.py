"""Several API replicas on one Postgres and one Redis behave like one API.

Starts two real ``uvicorn`` processes against a fresh database of their own, the way a
Kubernetes Deployment with two pods would, and checks what must hold across them:

- they start together on an empty database and seed the demo data once;
- a token from one works on the other, and logging out on one ends it on both;
- a WebSocket on one replica receives an event caused through the other;
- the failed sign-in limit counts guesses sent to either replica;
- exactly one replica runs the leader-only loops, and the other takes over when it stops.

Needs ``TWYN_TEST_DATABASE_URL`` (a role that may create databases) and ``TWYN_TEST_REDIS_URL``.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path

import httpx
import pytest

DB_URL = os.getenv("TWYN_TEST_DATABASE_URL", "")
REDIS_URL = os.getenv("TWYN_TEST_REDIS_URL", "")
pytestmark = [
    pytest.mark.skipif(
        not (DB_URL.startswith("postgresql") and REDIS_URL),
        reason="needs TWYN_TEST_DATABASE_URL (Postgres) and TWYN_TEST_REDIS_URL",
    ),
    pytest.mark.timeout(180),
]
API_DIR = Path(__file__).resolve().parents[1]


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _admin_exec(sql: str) -> None:
    import sqlalchemy as sa

    url = DB_URL.replace("postgresql://", "postgresql+psycopg://", 1)
    engine = sa.create_engine(url, isolation_level="AUTOCOMMIT")
    try:
        with engine.connect() as c:
            c.exec_driver_sql(sql)
    finally:
        engine.dispose()


class Replica:
    def __init__(self, name: str, env: dict[str, str]) -> None:
        self.name, self.port = name, _free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.log = open(API_DIR / f".replica-{name}.log", "w+")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(self.port)],
            cwd=API_DIR,
            env={**env, "TWYN_REPLICA_ID": name},
            stdout=self.log,
            stderr=subprocess.STDOUT,
        )

    def wait_ready(self, timeout: float = 90) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                break
            try:
                if httpx.get(self.url + "/readyz", timeout=2).status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            time.sleep(0.3)
        self.log.seek(0)
        raise AssertionError(
            f"replica {self.name} did not become ready:\n{self.log.read()[-4000:]}"
        )

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(20)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.log.close()
        Path(self.log.name).unlink(missing_ok=True)


@pytest.fixture(scope="module")
def cluster():
    """Two replicas on a database created for this module (the other tests reset theirs)."""
    db = f"twyn_replicas_{uuid.uuid4().hex[:8]}"
    _admin_exec(f"CREATE DATABASE {db}")
    base, _, _ = DB_URL.rpartition("/")
    env = {
        **{k: v for k, v in os.environ.items() if not k.startswith("TWYN_")},
        "TWYN_DATABASE_URL": f"{base}/{db}",
        "TWYN_REDIS_URL": REDIS_URL,
        "TWYN_SEED_DEMO": "true",
        "TWYN_RUN_SIMULATOR": "false",  # no demo incidents: only the TFS sampler runs
        "TWYN_RUN_TFS": "true",
        "TWYN_RUN_SLA_WORKER": "false",
        "TWYN_LOG_LEVEL": "warning",
        "TWYN_AGENT_MODE": "simulator",
    }
    # Both at once on the empty database: migrations and seeding must not collide.
    replicas = [Replica("replica-a", env), Replica("replica-b", env)]
    try:
        for r in replicas:
            r.wait_ready()
        yield replicas, env
    finally:
        for r in replicas:
            r.stop()
        _admin_exec(f"DROP DATABASE IF EXISTS {db} WITH (FORCE)")


def _login(replica: Replica, username: str = "admin", password: str = "demo-password"):
    return httpx.post(
        replica.url + "/api/v1/auth/login",
        json={"username": username, "password": password},
        timeout=10,
    )


def _token(replica: Replica) -> str:
    r = _login(replica)
    assert r.status_code == 200, r.text
    return r.json()["accessToken"]


def test_seeded_once_although_both_started_together(cluster):
    (a, b), _ = cluster
    token = _token(a)
    users = httpx.get(
        b.url + "/api/v1/users", headers={"Authorization": f"Bearer {token}"}, timeout=10
    )
    assert users.status_code == 200, users.text
    body = users.json()
    names = [u["username"] for u in (body["items"] if isinstance(body, dict) else body)]
    assert sorted(names) == ["admin", "approver", "viewer"]


def test_each_replica_names_itself(cluster):
    (a, b), _ = cluster
    assert httpx.get(a.url + "/healthz").headers["X-Twyn-Replica"] == "replica-a"
    ready = httpx.get(b.url + "/readyz").json()
    assert ready["replica"] == "replica-b"
    assert ready["store"] == "sql" and ready["eventBus"] == "redis"


def test_logout_on_one_replica_ends_the_session_on_the_other(cluster):
    (a, b), _ = cluster
    token = _token(a)
    auth = {"Authorization": f"Bearer {token}"}
    assert httpx.get(b.url + "/api/v1/auth/me", headers=auth).status_code == 200
    assert httpx.post(a.url + "/api/v1/auth/logout", headers=auth).status_code in (200, 204)
    assert httpx.get(b.url + "/api/v1/auth/me", headers=auth).status_code == 401


def test_live_feed_on_one_replica_sees_events_from_the_other(cluster):
    (a, b), _ = cluster
    import websockets

    token = _token(a)

    async def scenario() -> dict:
        ws_url = b.url.replace("http", "ws") + "/ws/live"
        async with websockets.connect(ws_url, subprotocols=["twyn.bearer", token]) as ws:
            await asyncio.sleep(0.5)  # subscribed on B before A publishes
            async with httpx.AsyncClient() as client:
                made = await client.post(
                    a.url + "/api/v1/incidents",
                    json={"service": "payment-service", "cluster": "prod-eu-1", "severity": "P2"},
                    headers={"Authorization": f"Bearer {token}"},
                )
            assert made.status_code == 201, made.text
            wanted = made.json()["id"]
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=15))
                if wanted in json.dumps(msg):
                    return msg
        raise AssertionError("replica B never relayed the incident created on replica A")

    msg = asyncio.run(scenario())
    assert msg["type"].startswith("incident")


def test_failed_sign_ins_are_counted_across_replicas(cluster):
    (a, b), _ = cluster
    user = "viewer"
    for i in range(10):
        r = _login(a if i % 2 else b, user, "wrong-password-123")
        assert r.status_code == 401, r.text
    # Five guesses went to each replica; together they reach the limit on both.
    assert _login(a, user, "demo-password").status_code == 429
    assert _login(b, user, "demo-password").status_code == 429


def test_one_leader_and_a_takeover_when_it_stops(cluster):
    (a, b), env = cluster
    import sqlalchemy as sa

    engine = sa.create_engine(
        env["TWYN_DATABASE_URL"].replace("postgresql://", "postgresql+psycopg://")
    )

    def leader() -> str | None:
        with engine.connect() as c:
            row = c.execute(
                sa.text("SELECT owner FROM deployment_locks WHERE key = 'leader:simulator'")
            ).first()
        return row[0] if row else None

    try:
        deadline = time.monotonic() + 30  # the loop's first tick comes 5 s after start
        while leader() is None and time.monotonic() < deadline:
            time.sleep(0.5)
        first = leader()
        assert first in ("replica-a", "replica-b")
        stopping, other = (a, b) if first == "replica-a" else (b, a)
        stopping.stop()  # a clean stop gives the lease up at once
        deadline = time.monotonic() + 60
        while leader() != other.name and time.monotonic() < deadline:
            time.sleep(0.5)
        assert leader() == other.name
    finally:
        engine.dispose()
