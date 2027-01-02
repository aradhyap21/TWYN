"""twyn-verify: check an exported bundle offline, without trusting Twyn or its database.

    twyn-verify bundle.json --public-key attestation.pub --anchor anchor.jsonl

The bundle comes from ``GET /api/v1/audit-log/bundle``. The public key and the anchor must come
from somewhere else: whoever can edit the bundle could replace anything inside it. Copy the anchor
before downloading the bundle, or the newest anchor points may be ahead of it.

Exit codes: 0 valid, 1 tampered, 2 wrong usage or unreadable input.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import load_pem_public_key

from app.core.chain import GENESIS, canonical, digest, without

FORMAT = "twyn-bundle/1"


class InputError(Exception):
    pass


def load_public_key(path: Path | str) -> Ed25519PublicKey:
    try:
        key = load_pem_public_key(Path(path).read_bytes())
    except (OSError, ValueError) as e:
        raise InputError(f"public key {path}: {e}")
    if not isinstance(key, Ed25519PublicKey):
        raise InputError(f"public key {path}: not an Ed25519 key")
    return key


def load_anchors(path: Path | str) -> list[dict[str, str]]:
    try:
        points = [json.loads(x) for x in Path(path).read_text().splitlines() if x.strip()]
        heads = [(p["auditHead"], p["recordHead"]) for p in points]
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise InputError(f"anchor {path}: {e!r}")
    if not heads:
        raise InputError(f"anchor {path} is empty: nothing to check the ends of the logs against")
    return points


def load_bundle(path: Path | str) -> dict[str, Any]:
    try:
        b = json.loads(Path(path).read_text())
    except (OSError, ValueError) as e:
        raise InputError(f"bundle {path}: {e}")
    if not isinstance(b, dict) or b.get("format") != FORMAT:
        raise InputError(f"bundle {path}: not a {FORMAT} file")
    if not all(isinstance(b.get(k), list) for k in ("auditLog", "agentBoms")):
        raise InputError(f"bundle {path}: auditLog and agentBoms must be lists")
    return b


def _signed_by(key: Ed25519PublicKey, record: dict[str, Any]) -> bool:
    try:
        key.verify(bytes.fromhex(record["signature"]), canonical(without(record, "signature")))
        return True
    except (InvalidSignature, KeyError, TypeError, ValueError):
        return False


def verify(
    bundle: dict[str, Any], key: Ed25519PublicKey, anchors: list[dict[str, str]]
) -> list[str]:
    """Everything wrong with the bundle; empty when it is exactly what Twyn wrote."""
    found: list[str] = []
    audit = [e if isinstance(e, dict) else {} for e in bundle["auditLog"]]
    records = [r if isinstance(r, dict) else {} for r in bundle["agentBoms"]]

    # 1. The audit log: every entry unchanged, and following the one before it in its tenant's
    # chain (one chain per cluster; entries without a tenant form the global chain).
    heads: dict[str, str] = {}
    by_hash: dict[str, dict[str, Any]] = {}
    for i, e in enumerate(audit, 1):
        name = f"audit entry {i} ({e.get('id')})"
        tenant = str(e.get("tenant") or "")
        if digest(without(e, "entryHash")) != e.get("entryHash"):
            found.append(f"{name}: its content does not match its hash")
        if e.get("prevHash") != heads.get(tenant, GENESIS):
            where = f"in {tenant}'s chain" if tenant else "in the global chain"
            found.append(f"{name}: does not follow the entry before it {where}")
        heads[tenant] = str(e.get("entryHash"))
        by_hash[heads[tenant]] = e

    # 2. The records: signed by Twyn, in order, and each about the promotion it names.
    prev, record_heads = GENESIS, set()
    for i, r in enumerate(records, 1):
        name = f"record {i} ({r.get('id')})"
        if not _signed_by(key, r):
            found.append(f"{name}: signature is not valid")
        if r.get("prevRecordHash") != prev:
            found.append(f"{name}: does not follow the record before it")
        prev = digest(r)
        record_heads.add(prev)
        start = by_hash.get(str(r.get("auditHead")), {})
        about = (start.get("action"), start.get("entityId"), _after(start).get("decisionId"))
        if about != ("promotion.started", r.get("promotionId"), r.get("decisionId")):
            found.append(f"{name}: the audit log has no start of this promotion")

    # 3. Nothing the audit log says was attested is missing.
    for e in audit:
        want = _after(e).get("agentBomHash")
        if want and want not in record_heads:
            found.append(f"audit entry {e.get('id')}: {e.get('entityId')} has no record")

    # 4. Both logs still reach everything that was anchored outside the database, including
    # the head of every tenant's chain at that moment (anchors written since partitioning).
    for p in anchors:
        if p["auditHead"] not in by_hash:
            found.append(f"anchor {p.get('anchoredAt')}: its audit entry is gone")
        if p["recordHead"] not in record_heads:
            found.append(f"anchor {p.get('anchoredAt')}: its record is gone")
        tenant_heads = p.get("auditHeads")
        for tenant, head in (tenant_heads.items() if isinstance(tenant_heads, dict) else ()):
            if head not in by_hash:
                chain = f"{tenant}'s chain" if tenant else "the global chain"
                found.append(f"anchor {p.get('anchoredAt')}: the end of {chain} is gone")
    return found


def _after(entry: dict[str, Any]) -> dict[str, Any]:
    after = entry.get("after")
    return after if isinstance(after, dict) else {}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="twyn-verify", description="Check a Twyn bundle offline.")
    p.add_argument("bundle")
    p.add_argument("--public-key", required=True, help="attestation.pub, not from the bundle")
    p.add_argument("--anchor", required=True, help="the anchor file, not from the bundle")
    args = p.parse_args(argv)
    try:
        bundle = load_bundle(args.bundle)
        key, anchors = load_public_key(args.public_key), load_anchors(args.anchor)
    except InputError as e:
        print(f"ERROR {e}", file=sys.stderr)
        return 2
    found = verify(bundle, key, anchors)
    for problem in found:
        print(f"FAIL  {problem}")
    print(
        f"{'TAMPERED' if found else 'VALID'}: {len(bundle['auditLog'])} audit entries, "
        f"{len(bundle['agentBoms'])} signed records, {len(anchors)} anchor points"
    )
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())
