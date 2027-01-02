"""SLA worker: pages on-call when an escalation waits longer than the policy allows.

The same loop also frees incidents whose dry-run was cut off by an API restart
(``remediation.recover_abandoned_dry_runs``).

Every ``TWYN_SLA_CHECK_SECONDS`` it looks for escalated decisions older than the policy's
``escalationSlaMinutes``. Delivery uses an expiring claim and a stable idempotency key. Receivers can deduplicate retries.

``TWYN_PAGER_WEBHOOK_URL`` takes a Slack incoming-webhook URL, or any URL that accepts a
JSON POST (the body has Slack's ``text`` plus structured fields). Without it the page is
reported as unconfigured.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

import httpx

from app.core.config import settings
from app.core.events import event_bus
from app.db.store import store
from app.models.audit import AuditEntityType
from app.models.decision import Decision, Verdict
from app.services.audit import now_iso, try_write_audit

logger = logging.getLogger(__name__)


def _age_minutes(decision: Decision, now: datetime) -> float:
    try:
        decided = datetime.fromisoformat(decision.decided_at)
    except ValueError:
        return 0.0
    if decided.tzinfo is None:
        decided = decided.replace(tzinfo=timezone.utc)
    return (now - decided).total_seconds() / 60


def overdue_escalations(now: Optional[datetime] = None) -> list[tuple[Decision, float]]:
    policy = store.get_policy()
    if not policy:
        return []
    now = now or datetime.now(timezone.utc)
    out = []
    for d in store.list_decisions(verdict=Verdict.ESCALATED.value, page=1, page_size=10**6)[0]:
        age = _age_minutes(d, now)
        if age >= policy.escalation_sla_minutes:
            out.append((d, age))
    return out


def _page_body(decision: Decision, age: float, sla: int) -> dict[str, Any]:
    proposal = store.get_proposal(decision.proposal_id)
    incident = store.get_incident(proposal.incident_id) if proposal else None
    where = (
        f"{incident.service} on {incident.cluster} ({incident.severity.value})"
        if incident
        else decision.proposal_id
    )
    text = (
        f":rotating_light: Twyn escalation {decision.id} for {where} has waited "
        f"{age:.0f} min, past the {sla} min SLA. Reason: {decision.reason}"
    )
    return {
        "text": text,
        "decisionId": decision.id,
        "incidentId": incident.id if incident else None,
        "cluster": incident.cluster if incident else None,
        "service": incident.service if incident else None,
        "waitingMinutes": round(age, 1),
        "slaMinutes": sla,
    }


async def send_page(body: dict[str, Any], url: str = "") -> bool:
    url = url or settings.PAGER_WEBHOOK_URL
    if not url:
        logger.warning("PAGE (no TWYN_PAGER_WEBHOOK_URL set): %s", body["text"])
        return False
    key = body.get("decisionId") or body.get("promotionId")
    headers = {"Idempotency-Key": f"twyn:{key}"} if key else {}
    async with httpx.AsyncClient(timeout=10) as client:
        for attempt in range(3):
            try:
                r = await client.post(url, json=body, headers=headers)
                if r.status_code < 300:
                    return True
                logger.warning("Pager webhook answered %s", r.status_code)
            except httpx.HTTPError as e:
                logger.warning("Pager webhook failed (%s)", type(e).__name__)
            await asyncio.sleep(2**attempt)
    return False


_failing: set[str] = set()  # pages this process has already reported as not getting through


async def check_once(now: Optional[datetime] = None) -> list[str]:
    """Page every overdue escalation nobody was paged for. Returns the decision ids delivered."""
    policy = store.get_policy()
    paged: list[str] = []
    for decision, age in overdue_escalations(now):
        key = f"sla-page:{decision.id}"
        owner = uuid.uuid4().hex
        if store.page_delivered(decision.id) or not store.acquire_lock(key, owner, 60):
            continue
        try:
            current = store.get_decision(decision.id)
            if (
                not current
                or current.verdict != Verdict.ESCALATED
                or store.page_delivered(decision.id)
            ):
                continue
            body = _page_body(current, age, policy.escalation_sla_minutes)
            ok = await send_page(body)
            if ok:
                _failing.discard(decision.id)
                if store.mark_paged(decision.id, now_iso()):
                    paged.append(decision.id)
            elif decision.id in _failing:
                continue
            else:
                _failing.add(decision.id)
            try_write_audit(
                AuditEntityType.DECISION,
                decision.id,
                "escalation.sla_paged" if ok else "escalation.sla_page_failed",
                "system",
                after=body,
            )
            await event_bus.publish("escalation.sla_breached", {**body, "paged": ok})
        finally:
            store.release_lock(key, owner)
    return paged


class SlaWorker:
    def __init__(self) -> None:
        self._task: Optional[asyncio.Task] = None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run())

    async def _run(self) -> None:
        while True:
            try:
                await check_once()
                from app.services.remediation import recover_abandoned_dry_runs

                await recover_abandoned_dry_runs()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("SLA check failed")
            await asyncio.sleep(settings.SLA_CHECK_SECONDS)

    def stop(self) -> None:
        if self._task:
            self._task.cancel()
            self._task = None


sla_worker = SlaWorker()
