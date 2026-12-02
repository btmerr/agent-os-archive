"""Identifiers, canonical serialization, digests, and time."""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import threading
import time
from collections.abc import Mapping

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_last = threading.Lock()
_state = {"ts": 0, "rand": 0}


def ulid() -> str:
    """26-char Crockford-base32 ULID: time-ordered, unique, no deps."""
    with _last:
        ts = int(time.time() * 1000)
        if ts == _state["ts"]:
            _state["rand"] += 1
        else:
            _state["ts"] = ts
            _state["rand"] = int.from_bytes(os.urandom(10), "big")
        rand = _state["rand"] & ((1 << 80) - 1)
    value = (ts << 80) | rand
    chars = []
    for _ in range(26):
        chars.append(_CROCKFORD[value & 0x1F])
        value >>= 5
    return "".join(reversed(chars))


def ulid_time_prefix(ms: int) -> str:
    """First 10 ULID chars for a millisecond timestamp — the smallest ULID
    at that instant. Lets time windows ride the id ordering as PK ranges."""
    value = max(0, int(ms)) << 80
    chars = []
    for _ in range(26):
        chars.append(_CROCKFORD[value & 0x1F])
        value >>= 5
    return "".join(reversed(chars))[:10]


def utc_now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def without_nul(value):
    """``value`` with U+0000 in every string and key replaced by U+FFFD.

    PostgreSQL JSON cannot hold U+0000. A test printed a NUL byte, its output
    was stored, and every database read of that record then failed
    (2026-11-29).
    """
    if isinstance(value, str):
        return value.replace("\x00", "�")
    if isinstance(value, Mapping):
        return {without_nul(key): without_nul(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [without_nul(item) for item in value]
    return value


def content_digest(value: object) -> str:
    return "sha256:" + hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()
