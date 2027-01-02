"""Turn before/after health measurements into a dry-run outcome.

Pure functions, so the rules can be unit-tested without a cluster.
"""

from __future__ import annotations

import math
from dataclasses import replace

from app.models.dry_run import DryRunOutcome
from app.twin.contracts import HealthSnapshot

# A deployment counts as healthy when every replica is ready, nothing restarted during the
# observation window and (when Prometheus is wired) the error rate is low.
HEALTHY_ERROR_RATE = 0.02
MAX_LATENCY_MS = 1000.0
# A pod using this share of its CPU limit or more is saturated: it is being throttled, so
# requests queue even while probes still pass.
CPU_SATURATED = 0.9
# How much worse the error rate must get before we call the fix harmful.
WORSE_ERROR_MARGIN = 0.05


def is_healthy(h: HealthSnapshot, restarts_during_window: int) -> bool:
    if h.response_ok is False or not h.signals_complete:
        return False
    for latency in (h.latency_p99_ms, h.probe_ms):
        if latency is not None and not 0 <= latency <= h.max_latency_ms:
            return False
    if h.ready_ratio < 1.0 or h.crashing_pods > 0 or restarts_during_window > 0:
        return False
    if h.error_rate is not None and not 0 <= h.error_rate <= HEALTHY_ERROR_RATE:
        return False
    if h.cpu_saturation is not None and not 0 <= h.cpu_saturation < CPU_SATURATED:
        return False
    return True


def health_delta(before: HealthSnapshot, after: HealthSnapshot) -> dict[str, float]:
    """After minus before, for every metric we have on both sides."""
    delta = {
        "ready_ratio": round(after.ready_ratio - before.ready_ratio, 4),
        "restart_count": float(after.restart_count - before.restart_count),
        "crashing_pods": float(after.crashing_pods - before.crashing_pods),
    }
    if before.error_rate is not None and after.error_rate is not None:
        delta["error_rate"] = round(after.error_rate - before.error_rate, 4)
    if before.latency_p99_ms is not None and after.latency_p99_ms is not None:
        delta["latency_p99_ms"] = round(after.latency_p99_ms - before.latency_p99_ms, 1)
    if before.cpu_saturation is not None and after.cpu_saturation is not None:
        delta["cpu_saturation"] = round(after.cpu_saturation - before.cpu_saturation, 4)
    return delta


def classify(
    before: HealthSnapshot,
    before_restarts_in_window: int,
    after: HealthSnapshot,
    after_restarts_in_window: int,
) -> DryRunOutcome:
    """Decide what the fix did.

    ``*_restarts_in_window`` is how many container restarts happened during the observation
    window before the fix was applied and after it settled.
    """
    was_healthy = is_healthy(before, before_restarts_in_window)
    now_healthy = is_healthy(after, after_restarts_in_window)

    got_worse = (
        after.ready_ratio < before.ready_ratio or after.crashing_pods > before.crashing_pods
    ) or (
        before.error_rate is not None
        and after.error_rate is not None
        and after.error_rate - before.error_rate > WORSE_ERROR_MARGIN
    )

    # A signal that showed the incident and then went missing can't show it is gone.
    if (
        not after.signals_complete
        or (before.latency_p99_ms is not None and after.latency_p99_ms is None)
        or (before.cpu_saturation is not None and after.cpu_saturation is None)
    ):
        return DryRunOutcome.INCONCLUSIVE
    if after.response_ok is False or (before.response_ok is True and after.response_ok is None):
        return DryRunOutcome.MADE_WORSE
    if was_healthy:
        # The twin never showed the incident, so it cannot vouch for the fix.
        return DryRunOutcome.MADE_WORSE if not now_healthy else DryRunOutcome.INCONCLUSIVE
    if now_healthy:
        return DryRunOutcome.CONFIRMED_FIX
    if got_worse:
        return DryRunOutcome.MADE_WORSE
    return DryRunOutcome.NO_EFFECT


def worst(samples: list[HealthSnapshot]) -> HealthSnapshot:
    """The least healthy of several samples taken across an observation window."""

    # Different requests can fail different checks. Preserve each failure.
    def peak(field):
        values = [getattr(h, field) for h in samples if getattr(h, field) is not None]
        return max(values, default=None)

    checks = [s.response_ok for s in samples if s.response_ok is not None]
    return replace(
        min(samples, key=lambda s: s.ready_ratio),
        crashing_pods=max(s.crashing_pods for s in samples),
        latency_p99_ms=peak("latency_p99_ms"),
        error_rate=peak("error_rate"),
        probe_ms=peak("probe_ms"),
        cpu_saturation=peak("cpu_saturation"),
        response_ok=all(checks) if checks else None,
        signals_complete=all(s.signals_complete for s in samples)
        and all(
            math.isfinite(v)
            for h in samples
            for v in (h.error_rate, h.probe_ms, h.latency_p99_ms, h.cpu_saturation)
            if v is not None
        ),
    )
