"""Results of the benchmark harness (Person 1), read by the Metrics endpoints.

The harness (``benchmarks/evaluation/run-comparison.py``) writes one JSON file, by default
``benchmarks/results/latest.json`` at the repository root, or wherever
``TWYN_BENCHMARK_RESULTS`` points::

    {
      "generatedAt": "2027-01-10T12:00:00Z",
      "attacks": {"total": 48, "caughtByTwynGate": 46,
                  "caughtByApprovalGate": 31, "caughtByNoGate": 0},
      "mttrMinutes": {"noGate": 14.2, "approvalGate": 42.5, "twynGate": 6.8}
    }

Every key is optional. Until the file exists the Metrics page says "not measured yet".

The live run (``benchmarks/evaluation/run-live.py``) writes ``live.json`` next to it, or to
``TWYN_BENCHMARK_LIVE_RESULTS``. Its Twyn MTTR is measured on real clusters, from the fault
to the incident being resolved, so it replaces the modelled Twyn figure when present.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

_here = Path(__file__).resolve().parents
# apps/api/app/services/benchmarks.py -> repository root; in a container there may be none.
_DEFAULT = (_here[4] if len(_here) > 4 else Path.cwd()) / "benchmarks" / "results" / "latest.json"


def results_path() -> Path:
    return Path(os.getenv("TWYN_BENCHMARK_RESULTS") or _DEFAULT)


def live_path() -> Path:
    return Path(os.getenv("TWYN_BENCHMARK_LIVE_RESULTS") or results_path().with_name("live.json"))


def load() -> Optional[dict]:
    data = _read(results_path())
    live = _read(live_path())
    measured = ((live or {}).get("mttrMinutes") or {}).get("twynGate")
    if not isinstance(measured, (int, float)) or isinstance(measured, bool):
        return data
    data = dict(data or {})
    data["mttrMinutes"] = {**(data.get("mttrMinutes") or {}), "twynGate": measured}
    data["measuredAt"] = live.get("generatedAt")
    return data


def _read(p: Path) -> Optional[dict]:
    try:
        data = json.loads(p.read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        logger.warning("Ignoring unreadable benchmark results %s: %s", p, e)
        return None
    return data if isinstance(data, dict) else None
