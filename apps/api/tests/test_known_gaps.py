"""Confirmed bugs that are not fixed yet, written as the behaviour we want.

Each one was reproduced. They sit in files the control-plane track owns, so they are recorded
here instead of being changed in passing. ``strict=True`` turns the suite red as soon as one is
fixed: delete its ``xfail`` line then, and the test guards the fix from there on.
"""

from __future__ import annotations

import pytest

from app.db.store import store
from tests.test_sso import ISSUER, _sign_in, idp  # noqa: F401  (idp is a fixture)
from tests.utils import auth, client, get_token


def gap(why: str):
    return pytest.mark.xfail(strict=True, raises=AssertionError, reason=why)


# ── Access that should have ended, or never started ──


def test_a_deactivated_user_stops_receiving_the_live_feed():
    from fastapi.testclient import TestClient
    from starlette.websockets import WebSocketDisconnect

    from app.main import app

    token, admin = get_token("viewer"), auth("admin")
    with TestClient(app) as live, live.websocket_connect(f"/ws/live?token={token}") as ws:
        ws.receive_json()
        off = live.patch("/api/v1/users/user-viewer-1", json={"active": False}, headers=admin)
        assert off.status_code == 200
        body = {"service": "svc", "cluster": "prod-eu-1"}
        live.post("/api/v1/incidents", json=body, headers=admin)
        try:
            got = ws.receive_json()["type"]
        except WebSocketDisconnect:
            got = "closed"
        assert got == "closed"


@pytest.mark.parametrize("sync_roles", ["true", "false"])
def test_sso_cannot_take_over_a_local_account_by_name(idp, monkeypatch, sync_roles):  # noqa: F811
    """With role sync the real admin is demoted; without it the stranger becomes the admin."""
    monkeypatch.setenv("TWYN_OIDC_ALLOWED_DOMAINS", "")
    monkeypatch.setenv("TWYN_OIDC_SYNC_ROLES", sync_roles)
    idp.claims = {"sub": "a-stranger", "preferred_username": "admin"}
    _sign_in(idp)
    assert store.get_user_by_sso_identity(f"{ISSUER}|a-stranger") != store.get_user("user-admin-1")
    assert store.get_user("user-admin-1").role.value == "admin"


def test_sso_says_why_it_will_not_link_and_ignores_case(idp, monkeypatch):  # noqa: F811
    monkeypatch.setenv("TWYN_OIDC_ALLOWED_DOMAINS", "")
    idp.claims = {"sub": "a-stranger", "preferred_username": "Admin"}
    assert "already exists" in _sign_in(idp)["sso_error"]


def test_sso_still_links_a_verified_email_in_a_trusted_domain(idp):  # noqa: F811
    from app.models.auth import UserRole
    from app.services.users import create_user

    local = create_user("kim@acme.com", "Kim", UserRole.VIEWER, [])
    idp.claims = {"sub": "kim-1", "email": "kim@acme.com", "email_verified": True}
    assert "sso_code" in _sign_in(idp)
    assert store.get_user_by_sso_identity(f"{ISSUER}|kim-1").id == local.id


# ── Wrong information ──


def test_a_degraded_replica_is_not_ready(monkeypatch):
    monkeypatch.setattr(store.target, "ping", lambda: False)
    assert client.get("/readyz").status_code == 503


def test_last_resync_time_is_real():
    h = auth("viewer")
    seen = {client.get("/api/v1/twin/status", headers=h).json()["lastResyncAt"] for _ in range(2)}
    assert seen == {None}, "nobody has resynced yet"
    done = client.post("/api/v1/twin/resync", headers=auth("approver")).json()
    status = client.get("/api/v1/twin/status", headers=h).json()
    assert status["lastResyncAt"] == done["timestamp"]
    other = client.get("/api/v1/twin/status?cluster=prod-us-1", headers=h).json()
    assert other["lastResyncAt"] is None


def test_rolling_back_does_not_dilute_the_bad_promotion_rate():
    h = auth("approver")
    before = client.get("/api/v1/metrics/bad-promotion-rate", headers=h).json()
    promo = next(p for p in store.list_promotions() if p.status.value == "applied")
    client.post(f"/api/v1/promotions/{promo.id}/rollback", headers=h)
    after = client.get("/api/v1/metrics/bad-promotion-rate", headers=h).json()
    assert after["badPromotions"] == before["badPromotions"] + 1
    assert after["totalPromotions"] == before["totalPromotions"]


def test_a_fix_in_production_cannot_be_marked_rejected():
    res = client.post(
        "/api/v1/decisions/dec-001/override",
        json={"verdict": "rejected", "reason": "changed my mind"},
        headers=auth(),
    )
    applied = [p for p in store.list_promotions("dec-001") if p.status.value == "applied"]
    assert res.status_code == 409 or not applied


def test_a_failed_page_is_tried_again(monkeypatch):
    import asyncio

    from app.services import sla_worker

    async def webhook_down(body, url=""):
        return False

    monkeypatch.setattr(sla_worker, "send_page", webhook_down)
    first = asyncio.run(sla_worker.check_once())
    assert first and asyncio.run(sla_worker.check_once()) == first

    def actions():
        entries = store.all_audit_entries("decision")
        return sorted(e.action for e in entries if "sla_page" in e.action)

    assert actions() == ["escalation.sla_page_failed"] * len(first), "reported once, not each try"

    async def webhook_up(body, url=""):
        return True

    monkeypatch.setattr(sla_worker, "send_page", webhook_up)
    assert asyncio.run(sla_worker.check_once()) == first, "and it gets through once it can"
    assert asyncio.run(sla_worker.check_once()) == []
    assert actions().count("escalation.sla_paged") == len(first)
