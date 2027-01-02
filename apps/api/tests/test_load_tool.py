"""The load-test tool's arithmetic and its targets (benchmarks/load/loadtest.py)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location("loadtest", ROOT / "benchmarks/load/loadtest.py")
loadtest = importlib.util.module_from_spec(spec)
sys.modules["loadtest"] = loadtest  # dataclasses look their module up
spec.loader.exec_module(loadtest)


def _result(**over):
    r = {
        "reads": {"p95Ms": 100, "p99Ms": 200},
        "writes": {"p95Ms": 300},
        "errorRatePercent": 0.0,
        "liveFeed": {"p95Ms": 50, "expected": 100, "missed": 0},
        "requestsPerSecond": 50,
    }
    r.update(over)
    return r


def test_percentiles():
    xs = [i / 1000 for i in range(1, 101)]
    assert loadtest.pct(xs, 50) in (0.05, 0.051)
    assert loadtest.pct(xs, 99) == 0.099
    assert loadtest.pct([], 95) is None


def test_targets_met_and_missed():
    slo = {"readP95Ms": 300, "maxErrorRatePercent": 1, "maxLiveFeedMissPercent": 1}
    assert loadtest.check_slo(_result(), slo) == []
    missed = loadtest.check_slo(
        _result(
            reads={"p95Ms": 450, "p99Ms": 900},
            errorRatePercent=2.5,
            liveFeed={"p95Ms": 1, "expected": 100, "missed": 5},
        ),
        slo,
    )
    assert len(missed) == 3
    assert any("read p95" in m for m in missed)


def test_unmeasured_targets_are_not_checked():
    assert loadtest.check_slo(_result(writes={"p95Ms": None}), {"writeP95Ms": 1}) == []


def test_profiles_fill_unset_options_only():
    args = loadtest.parse(["--profile", "smoke", "--users", "9"])
    assert args.users == 9 and args.duration == 15 and args.sockets == 2
