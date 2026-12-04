"""Cursor paging shared by the list tools.

A cursor is opaque to callers: base64url JSON holding an offset and a short
fingerprint of the query it belongs to, so a cursor replayed against another
query is rejected instead of returning a misaligned page.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from typing import Any

from .errors import invalid_argument

MAX_PAGE_SIZE = 100
DEFAULT_PAGE_SIZE = 20
MAX_READ_CHARS = 50_000
DEFAULT_READ_CHARS = 20_000


def page_size(limit: int | None, default: int = DEFAULT_PAGE_SIZE, maximum: int = MAX_PAGE_SIZE) -> int:
    if limit is None:
        return default
    if limit < 1:
        raise invalid_argument("limit must be 1 or more.")
    return min(limit, maximum)


def fingerprint(**params: Any) -> str:
    payload = json.dumps(params, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


def encode_cursor(offset: int, query_fingerprint: str, **extra: Any) -> str:
    payload = json.dumps({"o": offset, "f": query_fingerprint, **extra}, separators=(",", ":"))
    return base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")


def decode_cursor(cursor: str | None, query_fingerprint: str) -> dict[str, Any]:
    """Return the cursor's state ({"o": 0} without a cursor)."""
    if cursor is None:
        return {"o": 0}
    if not re.fullmatch(r"[A-Za-z0-9_-]+", cursor):
        raise invalid_argument("cursor is not one this provider issued.")
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        state = json.loads(base64.urlsafe_b64decode(padded.encode()).decode())
    except (ValueError, UnicodeDecodeError):
        raise invalid_argument("cursor is not one this provider issued.") from None
    if not isinstance(state, dict) or type(state.get("o")) is not int or state["o"] < 0:
        raise invalid_argument("cursor is not one this provider issued.")
    if state.get("f") != query_fingerprint:
        raise invalid_argument("cursor belongs to a different query; repeat the call with the same arguments.")
    return state
