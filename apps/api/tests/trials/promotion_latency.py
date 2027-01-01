"""How much time the audit entries and the signed Agent-BOM add to a promotion.

Not a test: timings depend on the machine. From apps/api:

    python -m tests.trials.promotion_latency --out ../../docs/evidence/promotion-latency.json

Set TWYN_TEST_DATABASE_URL to measure on Postgres instead of in memory. The fix itself is not
applied to a cluster (record-only applier), so this is Twyn's own share and not a rollout's.
The three variants take turns, so a slow moment on the machine hits all of them.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import platform
import statistics
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests import conftest  # noqa: F401  (points the store at TWYN_TEST_DATABASE_URL)

from app.cli import new_signing_key  # isort: skip
from app.core.config import settings
from app.db.seed import seed_all
from app.db.store import store
from app.services import attestation, promotion
from tests.test_agent_bom import new_decision

RUNS, WARM_UP = 200, 20


@contextlib.contextmanager
def without(*names: str):
    """Replace steps of the Promotion Service with ones that do nothing."""
    nothing = SimpleNamespace(id="none")
    with contextlib.ExitStack() as s:
        for n in names:
            s.enter_context(mock.patch.object(promotion, n, lambda *a, **k: nothing))
        if "attest" in names:
            s.enter_context(mock.patch.object(promotion, "record_hash", lambda _: ""))
        yield


VARIANTS = {
    "noAuditNoAttestation": ("write_audit", "try_write_audit", "attest"),
    "auditOnly": ("attest",),
    "auditAndAttestation": (),
}


def measure() -> dict[str, list[float]]:
    times: dict[str, list[float]] = {v: [] for v in VARIANTS}
    n = 0
    for i in range(WARM_UP + RUNS):
        for variant, skipped in VARIANTS.items():
            n += 1
            decision = new_decision(n)
            with without(*skipped):
                start = time.perf_counter()
                asyncio.run(promotion.promote(decision.id))
                took = (time.perf_counter() - start) * 1000
            if i >= WARM_UP:
                times[variant].append(took)
    return times


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--out", required=True)
    args = p.parse_args()
    logging.disable(logging.CRITICAL)
    with tempfile.TemporaryDirectory() as d:
        new_signing_key(d)
        settings.ATTESTATION_KEY_FILE = f"{d}/attestation.key"
        settings.ANCHOR_FILE = f"{d}/anchor.jsonl"
        attestation.reset()
        seed_all()
        times = measure()
    backend = "memory" if store.backend == "memory" else store.target.engine.dialect.name
    result = {
        "experiment": "promotion latency",
        "ranAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "unit": "ms",
        "runsPerVariant": RUNS,
        "store": backend,
        "machine": f"{platform.system()} {platform.machine()}, Python {platform.python_version()}",
        "notIncluded": "changing the cluster",
        "variants": {
            k: {
                "median": round(statistics.median(v), 3),
                "p95": round(statistics.quantiles(v, n=20)[-1], 3),
                "min": round(min(v), 3),
                "max": round(max(v), 3),
            }
            for k, v in times.items()
        },
    }
    out = Path(args.out)
    done = json.loads(out.read_text()) if out.exists() else {}
    out.write_text(json.dumps({**done, backend: result}, indent=2) + "\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
