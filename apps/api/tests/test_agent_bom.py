"""The signed Agent-BOM, the hash-chained audit log behind it, and the offline verifier."""

from __future__ import annotations

import asyncio
import json
import threading
import uuid

import pytest

from app import verify
from app.cli import main as cli
from app.core.chain import GENESIS, canonical, digest
from app.core.config import settings
from app.db.store import store
from app.models.audit import AuditEntityType
from app.models.incident import IncidentStatus
from app.models.promotion import PromotionStatus
from app.services import attestation, promotion
from app.services.audit import now_iso, write_audit
from tests.utils import auth, client


@pytest.fixture
def keys(tmp_path, monkeypatch):
    """A signing key and an anchor file, set up the way an operator would."""
    assert cli(["new-signing-key", "--out", str(tmp_path)]) == 0
    monkeypatch.setattr(settings, "ATTESTATION_KEY_FILE", str(tmp_path / "attestation.key"))
    monkeypatch.setattr(settings, "ANCHOR_FILE", str(tmp_path / "anchor.jsonl"))
    attestation.reset()
    yield tmp_path
    attestation.reset()


class Applier:
    def __init__(self, error: Exception | None = None):
        self.error, self.records_seen = error, None

    async def apply(self, proposal, incident):
        self.records_seen = len(store.agent_boms())
        if self.error:
            raise self.error

    async def rollback(self, *_):
        pass


@pytest.fixture
def applier(monkeypatch):
    a = Applier()
    monkeypatch.setattr(promotion, "_applier", a)
    return a


def new_decision(n: int = 1, verdict="auto_promoted"):
    """A decision with its own incident, proposal and confirmed dry-run."""
    from app.models.decision import Decision
    from app.models.dry_run import DryRunResult
    from app.models.incident import Incident
    from app.models.proposal import FixProposal

    now = now_iso()
    store.add_incident(
        Incident(
            id=f"inc-t{n}",
            createdAt=now,
            severity="P2",
            status="dry_running",
            service=f"svc-{n}",
            cluster="prod-eu-1",
            triggerSource="alert",
        )
    )
    store.add_proposal(
        FixProposal(
            id=f"prop-t{n}",
            incidentId=f"inc-t{n}",
            actionType="scale",
            actionPayload={"deployment": f"svc-{n}", "targetReplicas": 4},
            createdAt=now,
        )
    )
    store.add_dry_run(
        DryRunResult(
            id=f"dr-t{n}",
            proposalId=f"prop-t{n}",
            startedAt=now,
            completedAt=now,
            outcome="confirmed_fix",
            healthDelta={"errorRate": -0.1},
            tfsAtDecision=0.93,
        )
    )
    d = Decision(
        id=f"dec-t{n}",
        proposalId=f"prop-t{n}",
        dryRunResultId=f"dr-t{n}",
        verdict=verdict,
        tfsAtDecision=0.93,
        thresholdAtDecision=0.8,
        reason="ok",
        decidedAt=now,
        decidedBy="system",
    )
    store.add_decision(d)
    return d


def promote(n: int = 1):
    return asyncio.run(promotion.promote(new_decision(n).id))


def bundle() -> dict:
    return client.get("/api/v1/audit-log/bundle", headers=auth("viewer")).json()


def problems(b: dict, d) -> list[str]:
    return verify.verify(
        b, verify.load_public_key(d / "attestation.pub"), verify.load_anchors(d / "anchor.jsonl")
    )


# ── Canonical JSON and the chain ──


def test_canonical_json_is_one_exact_byte_string():
    assert canonical({"b": 1, "a": ["é", None, True]}) == '{"a":["é",null,true],"b":1}'.encode()
    assert digest({"a": 1}) == "015abd7f5cc57a2dd94b7590f04ad8084273905ee33ec5cebeae62276a97f862"
    assert GENESIS == "0" * 64


@pytest.mark.parametrize("x", [1e16, 1e23, -0.0, 1e-7, 5.0, 0.1, 2**60])
def test_hashes_survive_a_trip_through_postgres_numbers(x):
    """JSONB stores numbers as decimals: 1e+16 comes back as an integer and -0.0 as 0.0."""
    from decimal import Decimal

    back = json.loads(format(Decimal(repr(x)) if x else Decimal("0.0"), "f"))
    assert canonical({"x": x}) == canonical({"x": back})


def test_every_audit_entry_is_linked_to_the_one_before():
    write_audit(AuditEntityType.USER, "u1", "user.created", after={"n": 1.0})
    write_audit(AuditEntityType.USER, "u1", "user.updated", timestamp="2001-01-01T00:00:00+00:00")
    chain = [e.model_dump(by_alias=True, mode="json") for e in store.audit_chain()]
    assert [e["action"] for e in chain[-2:]] == ["user.created", "user.updated"], "written order"
    heads: dict = {}  # one chain per tenant; entries without one are the global chain
    for e in chain:
        tenant = e.get("tenant", "")
        assert e["prevHash"] == heads.get(tenant, GENESIS)
        heads[tenant] = e["entryHash"]
        assert e["entryHash"] == digest({k: v for k, v in e.items() if k != "entryHash"})
    assert "tenant" not in chain[-1], "global entries are hashed exactly as before tenants"
    assert store.audit_heads()[""] == chain[-1]["entryHash"]


def test_parallel_writers_never_fork_the_chain():
    def work(n):
        for i in range(10):
            write_audit(AuditEntityType.USER, f"u{n}", f"step.{i}")

    before = len(store.audit_chain())
    threads = [threading.Thread(target=work, args=(n,)) for n in range(5)]
    [t.start() for t in threads], [t.join() for t in threads]
    chain = [e for e in store.audit_chain() if e.tenant is None]
    assert len(store.audit_chain()) == before + 50
    assert [e.prev_hash for e in chain[1:]] == [e.entry_hash for e in chain[:-1]]


def us_incident():
    """A copy of a seeded incident on the second cluster (the seed has only prod-eu-1)."""
    inc = store.all_incidents()[0].model_copy(update={"id": f"inc-us-{uuid.uuid4().hex[:6]}"})
    inc.cluster = "prod-us-1"
    store.add_incident(inc)
    return inc


def test_each_cluster_has_its_own_chain():
    """A cluster's entries, direct or through what they point at, chain together."""
    incident = us_incident()
    a = write_audit(AuditEntityType.INCIDENT, incident.id, "incident.noted")
    b = write_audit(AuditEntityType.USER, "u1", "user.noted")
    c = write_audit(AuditEntityType.DECISION, "dec-new", "x", after={"incidentId": incident.id})
    d = write_audit(AuditEntityType.POLICY_CHANGE, "p", "y", after={"cluster": "prod-eu-1"})
    assert (a.tenant, b.tenant, c.tenant, d.tenant) == ("prod-us-1", None, "prod-us-1", "prod-eu-1")
    assert c.prev_hash == a.entry_hash, "the user entry between them is in another chain"
    heads = store.audit_heads()
    assert heads["prod-us-1"] == c.entry_hash and heads[""] == b.entry_hash
    assert heads["prod-eu-1"] == d.entry_hash


def test_parallel_writers_of_different_clusters_keep_every_chain_whole():
    incidents = {i.cluster: i.id for i in [*store.all_incidents(), us_incident()]}
    assert len(incidents) == 2

    def work(cluster):
        for i in range(10):
            write_audit(AuditEntityType.INCIDENT, incidents[cluster], f"step.{i}")

    threads = [threading.Thread(target=work, args=(c,)) for c in incidents for _ in range(3)]
    [t.start() for t in threads], [t.join() for t in threads]
    for cluster in incidents:
        chain = [e for e in store.audit_chain() if e.tenant == cluster]
        assert len(chain) >= 30
        assert chain[0].prev_hash == GENESIS
        assert [e.prev_hash for e in chain[1:]] == [e.entry_hash for e in chain[:-1]]


def test_moving_an_entry_to_another_tenant_shows(keys, applier):
    promote()
    b = bundle()
    moved = next(e for e in b["auditLog"] if e.get("tenant"))
    moved["tenant"] = "prod-us-1" if moved["tenant"] != "prod-us-1" else "prod-eu-1"
    assert any("does not match its hash" in p for p in problems(b, keys))


def test_cutting_the_end_of_a_tenants_chain_shows(keys, applier):
    """An anchor remembers every tenant's head, not only the promotion's own entry."""
    incident = us_incident()
    noted = write_audit(AuditEntityType.INCIDENT, incident.id, "incident.noted")
    promote()  # on prod-eu-1: its anchor also records prod-us-1's head, ``noted``
    (point,) = verify.load_anchors(keys / "anchor.jsonl")
    assert point["auditHeads"]["prod-us-1"] == noted.entry_hash
    b = bundle()
    b["auditLog"] = [e for e in b["auditLog"] if e["id"] != noted.id]  # the end of that chain
    assert any("end of prod-us-1's chain is gone" in p for p in problems(b, keys))


def test_an_entry_that_cannot_be_hashed_is_refused_not_stored():
    from app.db.base import AuditWriteError

    before = len(store.audit_chain())
    with pytest.raises(AuditWriteError):
        write_audit(AuditEntityType.USER, "u", "x", after={"text": "\ud800"})
    assert len(store.audit_chain()) == before


# ── Attesting a promotion ──


def test_a_promotion_leaves_a_signed_record_of_what_was_decided_and_why(keys, applier):
    promo = promote()
    (bom,) = store.agent_boms()
    started = next(e for e in store.audit_chain() if e.entity_id == promo.id)
    assert started.action == "promotion.started"
    assert (bom.decision_id, bom.promotion_id) == ("dec-t1", promo.id)
    assert bom.agent["simulated"] is True and bom.model is None, "no model is claimed"
    assert bom.change["actionPayload"]["targetReplicas"] == 4
    assert bom.change["deployment"] == "prod-eu-1/production/svc-1"
    assert bom.twin_evidence["outcome"] == "confirmed_fix"
    assert bom.tfs == {"score": 0.93, "threshold": 0.8}
    assert bom.decision["verdict"] == "auto_promoted" and bom.decision["decidedBy"] == "system"
    assert bom.audit_head == started.entry_hash
    assert bom.prev_record_hash == GENESIS
    assert problems(bundle(), keys) == []


def test_records_are_chained_to_each_other(keys, applier):
    promote(1), promote(2)
    first, second = store.agent_boms()
    assert second.prev_record_hash == digest(first.model_dump(by_alias=True, mode="json"))
    assert problems(bundle(), keys) == []


def test_the_record_exists_before_production_changes(keys, applier):
    promote()
    assert applier.records_seen == 1


def test_a_human_decision_without_a_dry_run_says_so(keys, applier):
    from app.models.decision import DecidedBy

    d = new_decision()
    d.decided_by, d.dry_run_result_id = DecidedBy(userId="user-admin-1"), "none"
    store.update_decision(d)
    asyncio.run(promotion.promote(d.id))
    (bom,) = store.agent_boms()
    assert bom.twin_evidence is None
    assert bom.decision["decidedBy"] == {"userId": "user-admin-1"}
    assert problems(bundle(), keys) == []


@pytest.mark.parametrize("broken", ["sign", "store", "anchor"])
def test_no_attestation_means_no_change(keys, applier, monkeypatch, broken):
    def fail(*a, **k):
        raise OSError("disk full")

    if broken == "sign":
        monkeypatch.setattr(attestation, "sign", fail)
    elif broken == "store":
        monkeypatch.setattr(store.target, "append_agent_bom", fail)
    else:
        monkeypatch.setattr(attestation.LocalAnchor, "publish", fail)
    d = new_decision()
    with pytest.raises(promotion.PromotionRefused) as e:
        asyncio.run(promotion.promote(d.id))
    assert e.value.status_code == 503 and "attest" in e.value.detail
    assert applier.records_seen is None, "production was not touched"
    assert store.list_promotions(d.id) == []
    assert store.audit_chain()[-1].action == "promotion.refused"
    assert store.get_lock_owner("deploy:prod-eu-1/production/svc-1") is None


def test_a_fix_that_failed_to_apply_keeps_its_record(keys, applier):
    applier.error = RuntimeError("cluster said no")
    with pytest.raises(promotion.PromotionRefused):
        promote()
    assert store.list_promotions("dec-t1")[0].status == PromotionStatus.FAILED
    assert len(store.agent_boms()) == 1 and problems(bundle(), keys) == []


def test_two_api_replicas_cannot_fork_the_records(keys, applier):
    """Each record signs the hash before it, so it must be made while the log is locked."""
    made = [new_decision(n) for n in range(1, 9)]
    threads = [
        threading.Thread(target=lambda d=d: asyncio.run(promotion.promote(d.id))) for d in made
    ]
    [t.start() for t in threads], [t.join() for t in threads]
    assert len(store.agent_boms()) == 8 and problems(bundle(), keys) == []


# ── The verifier ──


def run(d, b: dict | str, *extra, capsys=None) -> int:
    (d / "bundle.json").write_text(b if isinstance(b, str) else json.dumps(b))
    try:
        return verify.main(
            [
                str(d / "bundle.json"),
                "--public-key",
                str(d / "attestation.pub"),
                "--anchor",
                str(d / "anchor.jsonl"),
                *extra,
            ]
        )
    except SystemExit as e:
        return e.code


def test_exit_codes(keys, applier, capsys):
    promote(1), promote(2)
    good = bundle()
    assert run(keys, good) == 0 and "VALID" in capsys.readouterr().out
    bad = json.loads(json.dumps(good))
    bad["agentBoms"][0]["tfs"]["score"] = 0.99
    assert run(keys, bad) == 1
    assert "TAMPERED" in (out := capsys.readouterr().out) and "signature" in out
    assert run(keys, "not json") == 2
    assert run(keys, {"auditLog": []}) == 2
    assert run(keys, good, "--nonsense") == 2
    (keys / "anchor.jsonl").write_text("")
    assert run(keys, good) == 2, "nothing to check the ends of the logs against"
    (keys / "attestation.pub").unlink()
    assert run(keys, good) == 2


def test_the_key_and_anchor_never_come_from_the_bundle(keys, applier):
    """Whoever edits the bundle could put their own there."""
    promote()
    assert set(bundle()) == {"format", "auditLog", "agentBoms"}


def test_deleting_a_record_is_noticed_from_the_audit_log_too(keys, applier):
    promote(1), promote(2)
    b = bundle()
    b["agentBoms"].pop()
    found = problems(b, keys)
    assert any("anchor" in p for p in found) and any("has no record" in p for p in found)


def test_a_rebuilt_audit_chain_is_caught(keys, applier):
    """Editing an entry and recomputing every hash after it still breaks anchor and records."""
    promote()
    b = bundle()
    b["auditLog"][0]["action"] = "nothing.happened"
    prev = GENESIS
    for e in b["auditLog"]:
        e["prevHash"] = prev
        e["entryHash"] = prev = digest({k: v for k, v in e.items() if k != "entryHash"})
    assert any("anchor" in p for p in problems(b, keys))


@pytest.mark.parametrize("junk", [None, [], "x", {}, {"signature": 5}, {"signature": "zz"}])
def test_junk_in_the_logs_is_tampering_not_a_crash(keys, applier, junk):
    promote()
    for log in ("auditLog", "agentBoms"):
        b = bundle()
        b[log][-1] = junk
        assert problems(b, keys)


# The checks overlap, so most tampering trips several. These need one particular check each.


def test_an_edit_newer_than_the_last_anchor_is_caught(keys, applier):
    promote()
    b = bundle()
    b["auditLog"][-1]["timestamp"] = "2001-01-01T00:00:00+00:00"
    (found,) = problems(b, keys)
    assert "content does not match its hash" in found


def test_a_missing_audit_entry_is_caught(keys, applier):
    promote()
    b = bundle()
    del b["auditLog"][1]
    (found,) = problems(b, keys)
    assert "audit entry 2" in found and "does not follow" in found


def test_reordered_records_are_caught(keys, applier):
    promote(1), promote(2)
    b = bundle()
    b["agentBoms"].reverse()
    found = problems(b, keys)
    assert found and all("does not follow the record before it" in p for p in found)


def test_a_correctly_signed_record_about_another_decision_is_caught(keys, applier):
    """Even the key holder can't pass one promotion's record off as another's."""
    promote()
    b = bundle()
    r = b["agentBoms"][0]
    r["decisionId"] = "dec-001"
    r["signature"] = attestation.sign(r)
    assert any("no start of this promotion" in p for p in problems(b, keys))


# ── Keys and settings ──


def test_keys_are_private_and_never_overwritten(tmp_path, capsys):
    cli(["new-signing-key", "--out", str(tmp_path)])
    key = tmp_path / "attestation.key"
    before = key.read_bytes()
    assert key.stat().st_mode & 0o077 == 0
    with pytest.raises(SystemExit):
        cli(["new-signing-key", "--out", str(tmp_path)])
    assert key.read_bytes() == before


def test_a_configured_key_that_is_missing_is_an_error(keys):
    (keys / "attestation.key").unlink()
    with pytest.raises(OSError):
        attestation.get_signer()


def test_production_needs_a_key_and_an_anchor(monkeypatch):
    from app.core import config

    monkeypatch.setenv("TWYN_DATABASE_URL", "postgresql://example/test")
    monkeypatch.setenv("TWYN_REDIS_URL", "redis://example")
    monkeypatch.setenv("TWYN_TWIN_BACKEND", "kube")
    monkeypatch.setattr(config.settings, "ENV", "production")
    monkeypatch.setattr(config.settings, "SECRET_KEY", "x" * 40)
    monkeypatch.setattr(config.settings, "SEED_DEMO", False)
    with pytest.raises(RuntimeError, match="TWYN_ATTESTATION_KEY_FILE"):
        config.check_production_settings()
    monkeypatch.setattr(config.settings, "ATTESTATION_KEY_FILE", "/k")
    with pytest.raises(RuntimeError, match="TWYN_ANCHOR_FILE"):
        config.check_production_settings()


# ── Which agent the record names ──


def proposed(monkeypatch, mode: str | None, headers: dict | None = None):
    """Submit a fix through the API, then promote it. Returns the signed record."""
    from app.models.decision import Decision

    agent_token = uuid.uuid4().hex
    monkeypatch.setenv("TWYN_AGENT_TOKEN", agent_token)
    monkeypatch.setenv("TWYN_AGENT_MODEL", "test-model:1b")
    monkeypatch.setenv("TWYN_AGENT_MODE", mode) if mode else monkeypatch.delenv(
        "TWYN_AGENT_MODE", raising=False
    )
    d = new_decision()
    incident = store.get_incident("inc-t1")
    incident.status = IncidentStatus.DIAGNOSING
    store.update_incident(incident)
    r = client.post(
        "/api/v1/incidents/inc-t1/proposals",
        json={
            "rootCause": "Containers fail during startup",
            "confidence": 0.8,
            "actionType": "scale",
            "actionPayload": {"deployment": "svc-1", "targetReplicas": 4},
        },
        headers=headers or {"X-Twyn-Agent-Token": agent_token},
    )
    assert r.status_code == 201, r.text
    fix = r.json()["id"]
    run = store.get_dry_run(d.dry_run_result_id)
    store.add_dry_run(run.model_copy(update={"id": "dr-new", "proposal_id": fix}))
    store.add_decision(
        Decision(
            **{
                **d.model_dump(by_alias=True),
                "id": "dec-new",
                "proposalId": fix,
                "dryRunResultId": "dr-new",
            }
        )
    )
    monkeypatch.setenv("TWYN_AGENT_MODEL", "changed-later")  # the record keeps what was used
    asyncio.run(promotion.promote("dec-new"))
    return store.agent_boms()[-1]


def test_the_record_names_the_model_that_proposed_the_fix(keys, applier, monkeypatch):
    from twyn_tools.contracts import Target
    from twyn_tools.servers import scoped_servers

    from agent.graph import INSTRUCTIONS, _builds

    monkeypatch.setitem(_builds, "test-model:1b", "sha256:feed")
    bom = proposed(monkeypatch, "ollama")
    assert bom.agent["name"] == "twyn-agent" and bom.agent["simulated"] is False
    assert bom.model == "test-model:1b"
    # The exact prompt and model build it ran with, not only the model's name.
    assert bom.agent["promptSha256"] == digest_of(INSTRUCTIONS)
    assert bom.agent["modelDigest"] == "sha256:feed"
    servers = scoped_servers(Target(service="svc-1", namespace="production", cluster="c"))
    tools = {t.name for s in servers for t in asyncio.run(s.list_tools())}
    assert set(bom.tool_permissions) == tools, "the tools it really had"
    assert problems(bundle(), keys) == []


def test_the_rule_based_agent_is_not_passed_off_as_a_model(keys, applier, monkeypatch):
    bom = proposed(monkeypatch, "fixture")
    assert bom.agent["name"] == "twyn-agent" and bom.agent["simulated"] is True
    assert bom.model is None
    assert len(bom.agent["rulesSha256"]) == 64


def test_records_signed_before_the_prompt_was_recorded_still_verify(keys, applier, monkeypatch):
    """A record shaped as before this change (no prompt or build) still verifies."""
    monkeypatch.setattr("agent.graph.provenance", lambda mode: {})
    old = proposed(monkeypatch, "ollama")
    assert old.agent == {"name": "twyn-agent", "version": "1.0.0", "simulated": False}
    assert problems(bundle(), keys) == []


def digest_of(text):
    import hashlib

    return hashlib.sha256(text.encode()).hexdigest()


def test_an_agent_outside_this_process_is_recorded_as_unidentified(keys, applier, monkeypatch):
    bom = proposed(monkeypatch, "off")
    assert bom.agent["name"] == "external-agent" and bom.agent["identified"] is False
    assert bom.model is None


def test_a_fix_typed_in_by_a_person_names_the_person(keys, applier, monkeypatch):
    bom = proposed(monkeypatch, "ollama", auth("admin"))
    assert bom.agent["name"] == "operator" and bom.agent["userId"]
    assert bom.model is None and bom.tool_permissions == []
