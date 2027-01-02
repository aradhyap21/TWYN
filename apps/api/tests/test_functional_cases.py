"""The 53 functional test cases of Sprint 1, one test each, in the order of the workbook.

``test_tc07_...`` is case TC-07 in "Twyn Functional Test Cases.xlsx". The Postgres cases are
skipped unless ``TWYN_TEST_DATABASE_URL`` points at a Postgres database.
"""

# ruff: noqa: F811  (fixtures imported from other test files)
from __future__ import annotations

import asyncio
import copy
import json
import threading
import uuid

import pytest
import sqlalchemy as sa
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from starlette.websockets import WebSocketDisconnect

from app import verify
from app.cli import main as cli
from app.core.chain import GENESIS, canonical, digest, without
from app.db.base import AuditWriteError
from app.db.sql import SqlStore
from app.db.store import store
from app.models.audit import AuditEntityType
from app.models.decision import DecidedBy
from app.models.dry_run import DryRunOutcome
from app.models.promotion import PromotionStatus
from app.services import attestation, promotion
from app.services.audit import write_audit
from app.services.promotion import PromotionRefused
from tests.test_agent_bom import (  # noqa: F401  (fixtures)
    applier,
    bundle,
    keys,
    new_decision,
    problems,
    promote,
    run,
)
from tests.test_sql_store import URLS, _bom, _docs, _entry, sql  # noqa: F401
from tests.trials import test_gate_bypass_trials as gate
from tests.trials import test_tamper_trials as tamper
from tests.trials.test_gate_bypass_trials import production  # noqa: F401
from tests.utils import auth, client, get_token

postgres = pytest.mark.parametrize(
    "sql",
    [pytest.param(URLS[-1], marks=pytest.mark.skipif(len(URLS) == 1, reason="needs Postgres"))],
    indirect=True,
)


def refused(decision_id: str, status: int, words: str) -> None:
    """The promotion is refused, for this reason, and nothing is stored."""
    before = len(store.list_promotions())
    with pytest.raises(PromotionRefused) as e:
        asyncio.run(promotion.promote(decision_id))
    assert e.value.status_code == status and words in e.value.detail, e.value.detail
    assert len(store.list_promotions()) == before


def changed(d, **values):
    d = d.model_copy(update=values)
    store.update_decision(d)
    return d


# ── Gate enforcement (Promotion Service) ──


def test_tc01_unknown_decision_is_refused(applier):
    refused("dec-missing", 404, "not found")


def test_tc02_rejected_decision_is_refused(applier):
    refused(new_decision(verdict="rejected").id, 409, "rejected, not promoted")


def test_tc03_pending_escalation_is_refused(applier):
    refused(new_decision(verdict="escalated").id, 409, "escalated, not promoted")


def test_tc04_missing_dry_run_is_refused(applier):
    refused(changed(new_decision(), dry_run_result_id="dr-gone").id, 409, "no dry-run")


def test_tc05_dry_run_for_another_proposal_is_refused(applier):
    new_decision(2)
    refused(changed(new_decision(1), dry_run_result_id="dr-t2").id, 409, "no dry-run of this")


def test_tc06_system_decision_without_confirmed_fix_is_refused(applier):
    d = new_decision()
    store.add_dry_run(
        store.get_dry_run("dr-t1").model_copy(update={"outcome": DryRunOutcome.NO_EFFECT})
    )
    refused(d.id, 409, "no_effect")


def test_tc07_system_decision_below_threshold_is_refused(applier):
    refused(changed(new_decision(), tfs_at_decision=0.79).id, 409, "Gate no longer passes")


def test_tc08_non_twinnable_system_decision_is_refused(applier):
    d = new_decision()
    store.add_proposal(store.get_proposal("prop-t1").model_copy(update={"twinnable": False}))
    refused(d.id, 409, "Gate no longer passes")


def test_tc09_duplicate_promotion_is_refused(applier):
    promote()
    refused("dec-t1", 409, "already been promoted")
    assert len(store.list_promotions("dec-t1")) == 1


def test_tc10_human_approved_decision_promotes(applier):
    d = changed(new_decision(), decided_by=DecidedBy(userId="user-approver-1"))
    store.add_dry_run(
        store.get_dry_run("dr-t1").model_copy(update={"outcome": DryRunOutcome.NO_EFFECT})
    )
    assert asyncio.run(promotion.promote(d.id)).status == PromotionStatus.APPLIED


def test_tc11_audit_write_failure_blocks_promotion(applier, monkeypatch):
    def broken(*_):
        raise AuditWriteError("disk full")

    d = new_decision()
    monkeypatch.setattr(store.target, "add_audit_entry", broken)
    refused(d.id, 503, "audit log unavailable")
    assert applier.records_seen is None, "production was not touched"


def test_tc12_approve_twice_over_the_api(applier):
    d = new_decision(verdict="escalated")
    url = f"/api/v1/decisions/{d.id}/approve"
    codes = [client.post(url, headers=auth("approver")).status_code for _ in range(2)]
    assert codes == [200, 400], "the second is no longer waiting for approval"
    assert len(store.list_promotions(d.id)) == 1


def test_tc13_admin_override_without_dry_run(applier):
    d = changed(new_decision(verdict="escalated"), dry_run_result_id="dr-gone")
    r = client.post(
        f"/api/v1/decisions/{d.id}/override",
        json={"verdict": "auto_promoted", "reason": "skip it this once"},
        headers=auth("admin"),
    )
    assert r.status_code == 409
    assert store.list_promotions(d.id) == []


# ── Hash-chained audit log ──


def log(n: int) -> list[dict]:
    for i in range(n):
        write_audit(AuditEntityType.USER, f"u{i}", "user.updated", after={"step": i})
    return [e.model_dump(by_alias=True, mode="json") for e in store.audit_chain()]


def broken_at(entries: list[dict]) -> set[int]:
    """The entries the verifier complains about, counted from 1."""
    found = verify.verify({"auditLog": entries, "agentBoms": []}, None, [])
    return {int(p.split()[2]) for p in found if p.startswith("audit entry")}


def test_tc14_canonical_json_ignores_key_order():
    assert canonical({"b": 1, "a": 2}) == b'{"a":2,"b":1}'


def test_tc15_entries_link_to_the_previous_entry():
    chain = log(2)
    assert chain[0]["prevHash"] == GENESIS == "0" * 64
    assert chain[-1]["prevHash"] == chain[-2]["entryHash"]


def test_tc16_seeded_store_verifies():
    chain = log(0)
    assert chain and broken_at(chain) == set()


def test_tc17_edited_entry_is_detected():
    chain = log(4)
    chain[2]["action"] = "user.deleted"
    assert broken_at(chain) == {3}


def test_tc18_deleted_middle_entry_is_detected():
    chain = log(4)
    del chain[2]
    assert broken_at(chain) == {3}, "the entry after the gap"


def test_tc19_reordered_entries_are_detected():
    chain = log(4)
    chain[1], chain[2] = chain[2], chain[1]
    assert min(broken_at(chain)) == 2


def test_tc20_concurrent_appends_keep_one_chain():
    before = len(log(0))
    threads = [
        threading.Thread(target=write_audit, args=(AuditEntityType.USER, f"u{i}", "user.updated"))
        for i in range(50)
    ]
    [t.start() for t in threads], [t.join() for t in threads]
    chain = log(0)
    assert len(chain) == before + 50 and broken_at(chain) == set()
    # No two entries of one tenant's chain follow the same entry
    links = {(e.get("tenant", ""), e["prevHash"]) for e in chain}
    assert len(links) == len(chain)


def test_tc21_any_role_can_download_and_check_the_log(keys, applier):
    promote()
    for role in ("viewer", "approver", "admin"):
        r = client.get("/api/v1/audit-log/bundle", headers=auth(role))
        assert r.status_code == 200 and len(r.json()["auditLog"]) == len(store.audit_chain())
        assert problems(r.json(), keys) == []


# ── Postgres persistence ──


def rejected_by_the_database(sql, statement):  # noqa: F811
    sql.add_audit_entry(_entry("a1"))
    with pytest.raises(sa.exc.DBAPIError, match="append-only"):
        with sql.engine.begin() as c:
            c.execute(sa.text(statement))
    assert sql.get_audit_entry("a1").action == "promotion.applied"


@postgres
def test_tc22_round_trip_preserves_the_chain(sql):  # noqa: F811
    for i in range(5):
        sql.add_audit_entry(_entry(f"a{i}"))
    chain = _docs(sql.audit_chain())
    assert len(chain) == 5 and broken_at(chain) == set()


@postgres
def test_tc23_update_is_blocked(sql):  # noqa: F811
    rejected_by_the_database(sql, "UPDATE audit_entries SET entity_id = 'x'")


@postgres
def test_tc24_delete_is_blocked(sql):  # noqa: F811
    rejected_by_the_database(sql, "DELETE FROM audit_entries")


@postgres
def test_tc25_truncate_is_blocked(sql):  # noqa: F811
    rejected_by_the_database(sql, "TRUNCATE audit_entries")


@postgres
def test_tc26_concurrent_appends_in_postgres(sql):  # noqa: F811
    threads = [
        threading.Thread(target=sql.add_audit_entry, args=(_entry(f"a{i}"),)) for i in range(20)
    ]
    [t.start() for t in threads], [t.join() for t in threads]
    chain = _docs(sql.audit_chain())
    assert len(chain) == 20 and broken_at(chain) == set()


@pytest.mark.skipif(len(URLS) == 1, reason="needs Postgres")
def test_tc27_promotion_works_against_postgres(applier):
    assert isinstance(store.target, SqlStore)
    assert store.target.engine.dialect.name == "postgresql"
    promo = promote()
    assert store.get_promotion(promo.id).status == PromotionStatus.APPLIED


# ── Agent-BOM attestation ──


def record(n: int = 1) -> dict:
    promote(n)
    return bundle()["agentBoms"][-1]


def test_tc28_signing_key_is_kept(tmp_path):
    assert cli(["new-signing-key", "--out", str(tmp_path)]) == 0
    key = tmp_path / "attestation.key"
    first = key.read_bytes()
    with pytest.raises(SystemExit):
        cli(["new-signing-key", "--out", str(tmp_path)])
    assert key.read_bytes() == first, "never overwritten"
    assert key.stat().st_mode & 0o777 == 0o600


def test_tc29_record_has_the_required_fields(keys, applier):
    r, d = record(), store.get_decision("dec-t1")
    assert r["agent"] == attestation.AGENT and r["model"] == attestation.MODEL
    assert r["toolPermissions"] == attestation.TOOL_PERMISSIONS
    assert r["change"]["actionPayload"] == store.get_proposal("prop-t1").action_payload
    assert r["twinEvidence"]["id"] == d.dry_run_result_id
    assert r["tfs"] == {"score": d.tfs_at_decision, "threshold": d.threshold_at_decision}
    assert r["decision"]["verdict"] == "auto_promoted"
    assert r["auditHead"] in {e.entry_hash for e in store.audit_chain()}


def test_tc30_any_field_change_alters_the_hash(keys, applier):
    r = record()
    seen = {digest(r)}
    for path in (("tfs", "score"), ("change", "actionPayload"), ("auditHead",)):
        other = copy.deepcopy(r)
        at = other
        for k in path[:-1]:
            at = at[k]
        at[path[-1]] = "changed"
        seen.add(digest(other))
    assert len(seen) == 4


def test_tc31_signature_verifies(keys, applier):
    r, key = record(), verify.load_public_key(keys / "attestation.pub")
    key.verify(bytes.fromhex(r["signature"]), canonical(without(r, "signature")))  # or raises


def test_tc32_one_record_per_promotion_linked(keys, applier):
    first, second = record(1), record(2)
    assert len(store.agent_boms()) == 2
    assert first["prevRecordHash"] == GENESIS and second["prevRecordHash"] == digest(first)


def test_tc33_record_names_its_own_audit_entry(keys, applier):
    r = record()
    started = next(e for e in store.audit_chain() if e.action == "promotion.started")
    assert r["auditHead"] == started.entry_hash and r["promotionId"] == started.entity_id


def test_tc34_no_record_for_a_refused_promotion(keys, applier):
    refused(new_decision(verdict="rejected").id, 409, "rejected")
    assert store.agent_boms() == []


def test_tc35_records_need_a_login(keys, applier):
    r = record()
    assert client.get("/api/v1/audit-log/bundle").status_code == 401
    assert {"decisionId", "prevRecordHash", "toolPermissions"} <= set(r)


# ── Verifier and command line ──


@pytest.fixture
def three(keys, applier):
    """A bundle with three promotions, and a check that says what is wrong with it."""
    for n in (1, 2, 3):
        promote(n)
    b = bundle()
    return b, lambda: " / ".join(problems(b, keys))


def test_tc36_untouched_bundle_verifies(three):
    assert three[1]() == ""


def test_tc37_edited_record_is_caught(three):
    b, check = three
    b["agentBoms"][1]["tfs"]["score"] = 0.99
    assert "record 2" in check() and "signature is not valid" in check()


def test_tc38_forged_signature_is_caught(three):
    b, check = three
    r = b["agentBoms"][1]
    r["signature"] = Ed25519PrivateKey.generate().sign(canonical(without(r, "signature"))).hex()
    assert "signature is not valid" in check()


def test_tc39_deleted_middle_record_is_caught(three):
    b, check = three
    del b["agentBoms"][1]
    assert "record 2" in check() and "does not follow the record before it" in check()


def test_tc40_deleted_last_record_is_caught(three):
    b, check = three
    b["agentBoms"].pop()
    assert "anchor" in check() and "its record is gone" in check()


def test_tc41_replayed_record_is_caught(three):
    """Even a correctly signed record can't stand in for another decision's."""
    b, check = three
    r = b["agentBoms"][1]
    r["decisionId"] = "dec-t3"
    r["signature"] = attestation.sign(r)
    assert "the audit log has no start of this promotion" in check()


def test_tc42_edited_audit_entry_is_caught(three):
    b, check = three
    b["auditLog"][1]["action"] = "nothing.happened"
    assert "its content does not match its hash" in check()


def test_tc43_unknown_signer_is_not_a_pass(three, keys, tmp_path_factory, capsys):
    other = tmp_path_factory.mktemp("other")
    cli(["new-signing-key", "--out", str(other)])
    (keys / "attestation.pub").write_bytes((other / "attestation.pub").read_bytes())
    assert run(keys, three[0]) == 1
    assert "signature is not valid" in capsys.readouterr().out


def test_tc44_exit_codes(three, keys, capsys):
    good = three[0]
    bad = copy.deepcopy(good)
    bad["agentBoms"][0]["promotionId"] = "prom-other"
    assert [run(keys, good), run(keys, bad)] == [0, 1]
    capsys.readouterr()
    for unreadable in ("", "not json"):
        assert run(keys, unreadable) == 2
        err = capsys.readouterr().err
        assert err.count("\n") == 1 and "Traceback" not in err
    run(keys, good)
    (keys / "attestation.pub").unlink()
    assert run(keys, good) == 2


# ── Trials (short runs; the recorded ones use 20 of each) ──


@pytest.mark.timeout(120)
def test_tc45_every_gate_bypass_is_blocked(production):
    for attack in gate.ATTACKS:
        assert all(gate.trial(attack, n, production) for n in range(5)), attack.__name__
    assert not any(gate.trial(gate.control, n, production) for n in range(5))


@pytest.mark.timeout(120)
def test_tc46_every_tampering_is_detected(keys, applier):
    for attack in tamper.ATTACKS:
        assert [tamper.trial(attack, n, keys) for n in range(5)] == [1] * 5, attack.__name__
    assert [tamper.trial(tamper.control, n, keys) for n in range(5)] == [0] * 5


def test_tc47_recorded_results_have_intervals():
    from tests.utils import REPO

    for name, count in (("tamper-trials", 9), ("gate-bypass-trials", 11)):
        out = json.loads((REPO / f"docs/evidence/{name}.json").read_text())
        assert out["interval"] == "Wilson score, 95%" and len(out["classes"]) == count
        for c in out["classes"].values():
            low, high = c["wilson95"]
            assert 0 <= low <= c["rate"] <= high <= 1


def test_tc48_trials_are_reproducible(production, monkeypatch):
    asked = []
    monkeypatch.setattr(
        gate,
        "ask",
        lambda decision_id: (
            asked.append(
                (decision_id, getattr(store.get_decision(decision_id), "tfs_at_decision", None))
            )
            or True
        ),
    )
    for _ in range(2):
        for attack in (gate.untrusted_twin, gate.rejected_decision, gate.control):
            gate.trial(attack, 3, production)
    assert asked[:3] == asked[3:]


# ── Sign-in and access ──


def test_tc49_wrong_password():
    r = client.post("/api/v1/auth/login", json={"username": "admin", "password": uuid.uuid4().hex})
    assert r.status_code == 401


def test_tc50_logout_ends_the_session():
    me = {"Authorization": f"Bearer {get_token('admin')}"}
    assert client.get("/api/v1/auth/me", headers=me).status_code == 200
    assert client.post("/api/v1/auth/logout", headers=me).status_code == 200
    assert client.get("/api/v1/auth/me", headers=me).status_code == 401


def test_tc51_live_feed_needs_a_token():
    with client.websocket_connect("/ws/live") as ws:
        with pytest.raises(WebSocketDisconnect) as e:
            ws.receive_json()
    assert e.value.code == 4401


def test_tc52_incident_creation_needs_a_token():
    assert client.post("/api/v1/incidents", json={}).status_code == 401


def test_tc53_viewer_cannot_resync_or_dry_run():
    viewer = auth("viewer")
    for url in ("/api/v1/twin/resync", "/api/v1/proposals/prop-009/dry-run"):
        assert client.post(url, headers=viewer).status_code == 403
