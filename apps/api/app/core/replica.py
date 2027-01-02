"""Which copy of the API this is, and the one-leader rule for jobs that must not run N times.

Several API replicas share one database and one Redis. Most work is already safe to run
everywhere (each dry-run, watch, diagnosis and page takes its own expiring claim in the store).
A few periodic loops are not: the TFS sampler would write one snapshot per replica per tick, and
the demo simulator would advance the same incident several times. Those loops ask
``is_leader(name)`` at every tick. Leadership is an expiring lock in the store, renewed by the
holder on each tick, so when the leader stops another replica takes over within ``ttl`` seconds.
"""

from __future__ import annotations

import os
import socket
import uuid

from app.db.store import store

# Stable for the life of the process; the pod name on Kubernetes (HOSTNAME), plus a suffix so
# two processes on one host (uvicorn --workers, local tests) never share an identity.
REPLICA_ID = os.getenv("TWYN_REPLICA_ID") or f"{socket.gethostname()}-{uuid.uuid4().hex[:6]}"

# The slot (blue or green) this replica was deployed in, when deployed blue/green.
SLOT = os.getenv("TWYN_SLOT", "")


def lease_key(name: str) -> str:
    return f"leader:{name}"


def is_leader(name: str, ttl_seconds: float = 45.0) -> bool:
    """Take or renew the lease on ``name``. True while this replica holds it."""
    try:
        return store.acquire_lock(lease_key(name), REPLICA_ID, ttl_seconds)
    except Exception:
        return False  # no database: don't act as leader


def resign(name: str) -> None:
    """Give the lease up at shutdown, so the next leader needn't wait for it to expire."""
    try:
        store.release_lock(lease_key(name), REPLICA_ID)
    except Exception:
        pass


def leader_of(name: str) -> str | None:
    try:
        return store.get_lock_owner(lease_key(name))
    except Exception:
        return None
