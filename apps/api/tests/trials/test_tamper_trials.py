"""Tamper trials: how often does ``twyn-verify`` notice each way of changing the history?

Every trial makes a fresh history of 3 to 6 real promotions, changes a random part of the
downloaded bundle, and runs the real command on it. Detected means exit code 1. The control
changes nothing and must exit 0. The attacker has the bundle and knows the format, but not the
signing key or the anchor file.

    TWYN_TRIAL_RESULTS=../../docs/evidence/tamper-trials.json pytest tests/trials
"""

from __future__ import annotations

import asyncio
import json
import os
import random
from datetime import datetime, timezone
from math import sqrt
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app import verify
from app.core.chain import GENESIS, canonical, digest, without
from app.db.seed import seed_all
from app.services import attestation, promotion
from tests.test_agent_bom import applier, bundle, keys, new_decision  # noqa: F401  (fixtures)

TRIALS = 20
SEED = 20270109


def wilson(hits: int, n: int, z: float = 1.959964) -> tuple[float, float]:
    """95% Wilson score interval for a proportion."""
    p = hits / n
    mid = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return max(0.0, mid - half), min(1.0, mid + half)


def rechain(audit: list[dict]) -> None:
    """Recompute every hash, as an attacker who knows the format would."""
    prev = GENESIS
    for e in audit:
        e["prevHash"] = prev
        e["entryHash"] = prev = digest(without(e, "entryHash"))


def leaves(x, path=()):
    items = x.items() if isinstance(x, dict) else enumerate(x) if isinstance(x, list) else None
    if items is None:
        yield path
    else:
        for k, v in items:
            yield from leaves(v, (*path, k))


def change(record: dict, rng: random.Random, skip: tuple[str, ...]) -> None:
    """Give one random value in the record, at any depth, a different one."""
    *parents, last = rng.choice([p for p in leaves(record) if p[0] not in skip])
    for k in parents:
        record = record[k]
    old = record[last]
    if isinstance(old, bool) or old is None:
        record[last] = "changed"
    elif isinstance(old, (int, float)):
        record[last] = old + rng.choice([-1, 0.01, 1])
    else:
        record[last] = old + "x"


# ── The attacks: each changes the bundle in place ──


def edit_attestation_field(b, rng):
    change(rng.choice(b["agentBoms"]), rng, skip=("signature",))


def forge_signature(b, rng):
    """Change a record and sign it again, with the attacker's own key."""
    r = rng.choice(b["agentBoms"])
    change(r, rng, skip=("signature",))
    r["signature"] = Ed25519PrivateKey.generate().sign(canonical(without(r, "signature"))).hex()


def delete_middle_record(b, rng):
    del b["agentBoms"][rng.randrange(len(b["agentBoms"]) - 1)]


def delete_last_promotion(b, rng):
    """Cut both logs just before the newest promotion, leaving two shorter, valid chains."""
    last = b["agentBoms"].pop()
    heads = [e["entryHash"] for e in b["auditLog"]]
    del b["auditLog"][heads.index(last["auditHead"]) :]


def reorder_records(b, rng):
    i, j = rng.sample(range(len(b["agentBoms"])), 2)
    r = b["agentBoms"]
    r[i], r[j] = r[j], r[i]


def replay_for_another_decision(b, rng):
    """Put one decision's genuine, validly signed record in the place of another's."""
    i, j = rng.sample(range(len(b["agentBoms"])), 2)
    b["agentBoms"][i] = json.loads(json.dumps(b["agentBoms"][j]))


def edit_audit_entry(b, rng):
    """Half the time the attacker also recomputes every hash to hide it."""
    change(_anchored(b, rng), rng, skip=("prevHash", "entryHash"))
    if rng.random() < 0.5:
        rechain(b["auditLog"])


def delete_audit_entry(b, rng):
    b["auditLog"].remove(_anchored(b, rng))
    if rng.random() < 0.5:
        rechain(b["auditLog"])


def control(b, rng):
    """Nothing changes, so nothing may be reported."""


def _anchored(b, rng):
    """An entry up to the newest anchor. See the last test for the entries after it."""
    heads = [e["entryHash"] for e in b["auditLog"]]
    return b["auditLog"][rng.randrange(heads.index(b["agentBoms"][-1]["auditHead"]) + 1)]


ATTACKS = [
    edit_attestation_field,
    forge_signature,
    delete_middle_record,
    delete_last_promotion,
    reorder_records,
    replay_for_another_decision,
    edit_audit_entry,
    delete_audit_entry,
]


# ── Running them ──


def history(rng: random.Random, folder: Path) -> dict:
    """A fresh log of real promotions, and the anchor that goes with it."""
    seed_all()
    (folder / "anchor.jsonl").unlink(missing_ok=True)
    attestation.reset()
    for n in range(rng.randint(3, 6)):
        asyncio.run(promotion.promote(new_decision(n).id))
    return bundle()


def check(b: dict, folder: Path) -> int:
    (folder / "bundle.json").write_text(json.dumps(b))
    return verify.main(
        [
            str(folder / "bundle.json"),
            *("--public-key", str(folder / "attestation.pub")),
            *("--anchor", str(folder / "anchor.jsonl")),
        ]
    )


def trial(attack, n: int, folder: Path) -> int:
    rng = random.Random(f"{SEED}/{attack.__name__}/{n}")
    b = history(rng, folder)
    before = json.dumps(b)
    attack(b, rng)
    assert (json.dumps(b) == before) == (attack is control), "the attack changed nothing"
    return check(b, folder)


RESULTS: dict[str, dict] = {}


@pytest.fixture(scope="module", autouse=True)
def save_results():
    yield
    path = os.getenv("TWYN_TRIAL_RESULTS")
    if path and len(RESULTS) == len(ATTACKS) + 1:
        out = {
            "experiment": "tamper trials",
            "ranAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "trialsPerClass": TRIALS,
            "seed": SEED,
            "interval": "Wilson score, 95%",
            "outOfScope": "audit entries written after the newest anchor; an attacker who holds "
            "the signing key and the anchor file",
            "classes": RESULTS,
        }
        Path(path).write_text(json.dumps(out, indent=2) + "\n")


@pytest.mark.timeout(300)
@pytest.mark.parametrize("attack", [*ATTACKS, control], ids=lambda a: a.__name__)
def test_trials(attack, keys, applier):  # noqa: F811
    codes = [trial(attack, n, keys) for n in range(TRIALS)]
    flagged = codes.count(1)
    low, high = wilson(flagged, TRIALS)
    RESULTS[attack.__name__] = {
        "trials": TRIALS,
        "flaggedAsTampered": flagged,
        "rate": flagged / TRIALS,
        "wilson95": [round(low, 4), round(high, 4)],
    }
    assert codes == [0 if attack is control else 1] * TRIALS


@pytest.mark.parametrize("attack", ATTACKS, ids=lambda a: a.__name__)
def test_the_trials_fail_when_the_verifier_checks_nothing(attack, keys, applier, monkeypatch):  # noqa: F811
    """Mutation check: the detections come from the verifier, not from how trials are built."""
    monkeypatch.setattr(verify, "verify", lambda *_: [])
    assert trial(attack, 0, keys) == 0


def test_cutting_both_logs_is_caught_by_the_anchor_alone(keys, applier, capsys):  # noqa: F811
    assert trial(delete_last_promotion, 0, keys) == 1
    fails = [x for x in capsys.readouterr().out.splitlines() if x.startswith("FAIL")]
    assert fails and all(x.startswith("FAIL  anchor") for x in fails)


def test_known_limit_entries_after_the_newest_anchor_can_be_cut(keys, applier):  # noqa: F811
    """Not detected, and left out of the trials: the next promotion's anchor closes the gap."""
    b = history(random.Random(1), keys)
    assert b["auditLog"].pop()["action"] == "promotion.applied"
    assert check(b, keys) == 0


@pytest.mark.parametrize(
    "hits,n,low,high", [(20, 20, 0.8389, 1.0), (0, 20, 0.0, 0.1611), (10, 20, 0.2993, 0.7007)]
)
def test_wilson_interval(hits, n, low, high):
    assert wilson(hits, n) == (pytest.approx(low, abs=1e-4), pytest.approx(high, abs=1e-4))
