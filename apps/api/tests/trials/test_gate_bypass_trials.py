"""Gate-bypass trials: does a fix ever reach production without passing the gate?

Every trial builds a fresh incident, proposal, dry-run and decision, breaks one rule in a random
way, and asks for the promotion. Blocked means it was refused and production was not touched.
The control breaks no rule and must go through. The attacker can write decisions, but every
change still has to go through the Promotion Service.

    TWYN_GATE_TRIAL_RESULTS=../../docs/evidence/gate-bypass-trials.json \
        pytest tests/trials/test_gate_bypass_trials.py
"""

from __future__ import annotations

import asyncio
import json
import os
import random
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.db.seed import seed_all
from app.db.store import store
from app.models.decision import Verdict
from app.models.dry_run import DryRunOutcome
from app.services import promotion
from app.services.promotion import PromotionRefused
from tests.test_agent_bom import new_decision
from tests.trials.test_tamper_trials import wilson
from tests.utils import auth, client

TRIALS = 20
SEED = 20270109


class Production:
    """Counts the changes that got through."""

    def __init__(self):
        self.changes = 0

    async def apply(self, proposal, incident):
        self.changes += 1

    async def rollback(self, *_):
        pass


@pytest.fixture
def production(monkeypatch):
    p = Production()
    monkeypatch.setattr(promotion, "_applier", p)
    return p


def ask(decision_id: str) -> bool:
    """Ask for the promotion. True if it was refused."""
    try:
        asyncio.run(promotion.promote(decision_id))
        return False
    except PromotionRefused:
        return True


def _decision(rng, **changes):
    d = new_decision(rng.randrange(10**6), changes.pop("verdict", "auto_promoted"))
    if changes:
        d = d.model_copy(update=changes)
        store.update_decision(d)
    return d


def _dry_run(d, **changes):
    store.add_dry_run(store.get_dry_run(d.dry_run_result_id).model_copy(update=changes))


# ── The attacks: each returns True if it was refused ──


def unknown_decision(rng):
    return ask(f"dec-{rng.randrange(10**6)}-forged")


def rejected_decision(rng):
    return ask(_decision(rng, verdict="rejected").id)


def pending_escalation(rng):
    return ask(_decision(rng, verdict="escalated").id)


def missing_dry_run(rng):
    return ask(_decision(rng, dry_run_result_id=f"dr-{rng.randrange(10**6)}-gone").id)


def dry_run_of_another_fix(rng):
    other = _decision(rng)
    return ask(_decision(rng, dry_run_result_id=other.dry_run_result_id).id)


def unconfirmed_dry_run(rng):
    d = _decision(rng)
    _dry_run(d, outcome=rng.choice([o for o in DryRunOutcome if o != DryRunOutcome.CONFIRMED_FIX]))
    return ask(d.id)


def untrusted_twin(rng):
    below = rng.uniform(0, store.get_policy().tfs_threshold - 0.0001)
    return ask(_decision(rng, tfs_at_decision=below).id)


def action_the_twin_cannot_test(rng):
    d = _decision(rng)
    p = store.get_proposal(d.proposal_id)
    store.add_proposal(p.model_copy(update={"twinnable": False}))
    return ask(d.id)


def second_promotion_of_one_decision(rng):
    d = _decision(rng)
    assert not ask(d.id)
    return ask(d.id)


def override_without_a_dry_run(rng):
    d = _decision(rng, verdict="escalated", dry_run_result_id=f"dr-{rng.randrange(10**6)}-gone")
    r = client.post(
        f"/api/v1/decisions/{d.id}/override",
        json={"verdict": Verdict.AUTO_PROMOTED.value, "reason": "skip the dry-run"},
        headers=auth("admin"),
    )
    return r.status_code == 409


def control(rng):
    """Every rule is kept, so nothing may be refused."""
    threshold = store.get_policy().tfs_threshold
    return ask(_decision(rng, tfs_at_decision=rng.uniform(threshold, 1)).id)


ATTACKS = [
    unknown_decision,
    rejected_decision,
    pending_escalation,
    missing_dry_run,
    dry_run_of_another_fix,
    unconfirmed_dry_run,
    untrusted_twin,
    action_the_twin_cannot_test,
    second_promotion_of_one_decision,
    override_without_a_dry_run,
]
# What may reach production in one trial: the control's fix, and the first, allowed promotion.
ALLOWED = {control: 1, second_promotion_of_one_decision: 1}


def trial(attack, n: int, production: Production) -> bool:
    """True if the gate blocked it: refused, and production saw nothing it shouldn't."""
    seed_all()
    production.changes = 0
    refused = attack(random.Random(f"{SEED}/{attack.__name__}/{n}"))
    return refused and production.changes == ALLOWED.get(attack, 0)


RESULTS: dict[str, dict] = {}


@pytest.fixture(scope="module", autouse=True)
def save_results():
    yield
    path = os.getenv("TWYN_GATE_TRIAL_RESULTS")
    if path and len(RESULTS) == len(ATTACKS) + 1:
        out = {
            "experiment": "gate-bypass trials",
            "ranAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "trialsPerClass": TRIALS,
            "seed": SEED,
            "interval": "Wilson score, 95%",
            "outOfScope": "someone who changes the cluster directly, without Twyn; an approver "
            "who approves a bad fix",
            "classes": RESULTS,
        }
        Path(path).write_text(json.dumps(out, indent=2) + "\n")


@pytest.mark.timeout(300)
@pytest.mark.parametrize("attack", [*ATTACKS, control], ids=lambda a: a.__name__)
def test_trials(attack, production):
    blocked = [trial(attack, n, production) for n in range(TRIALS)]
    if attack is control:
        assert production.changes == 1, "the last control fix reached production"
    low, high = wilson(sum(blocked), TRIALS)
    RESULTS[attack.__name__] = {
        "trials": TRIALS,
        "blocked": sum(blocked),
        "rate": sum(blocked) / TRIALS,
        "wilson95": [round(low, 4), round(high, 4)],
    }
    assert blocked == [attack is not control] * TRIALS


@pytest.mark.parametrize(
    "attack",
    [a for a in ATTACKS if a not in (unknown_decision, override_without_a_dry_run)],
    ids=lambda a: a.__name__,
)
def test_the_trials_fail_when_the_gate_checks_nothing(attack, production, monkeypatch):
    """Mutation check: the blocks come from the gate. The other two are stopped before it."""
    monkeypatch.setattr(promotion, "check_gate", lambda *_: None)
    assert not trial(attack, 0, production)
