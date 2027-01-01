"""Canonical JSON and the hash chain shared by the audit log and the Agent-BOM records.

Each record stores the hash of the one before it, so changing, removing or reordering one breaks
the chain. Standard library only: the offline verifier (``app.verify``) uses it too.
"""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from typing import Any

GENESIS = "0" * 64  # what the first record points back to


def _stable(v: Any) -> Any:
    """Numbers as Postgres JSONB gives them back: it keeps decimals, not floats."""
    if isinstance(v, dict):
        return {k: _stable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_stable(x) for x in v]
    if isinstance(v, float):
        if v == 0:
            return 0.0  # JSONB has no -0.0
        if 1e16 <= abs(v) < float("inf"):
            return int(Decimal(repr(v)))  # 1e+16 comes back as 10000000000000000
    return v


def canonical(obj: Any) -> bytes:
    """The one byte string an object hashes and signs as."""
    return json.dumps(
        _stable(obj), sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode()


def digest(obj: Any) -> str:
    return hashlib.sha256(canonical(obj)).hexdigest()


def without(record: dict[str, Any], key: str) -> dict[str, Any]:
    return {k: v for k, v in record.items() if k != key}
