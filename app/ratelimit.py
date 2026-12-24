"""Rate limit per API key: token buckets, in memory (one process serves everything).

Two budgets, because the tools cost very different amounts:

* **calls** — every tool call;
* **searches** — queries that run the embedding model. A batched ``sop_lookup``
  counts once per query, so batching does not get around the limit.

``RATE_LIMIT_CALLS`` / ``RATE_LIMIT_SEARCHES`` are per minute for a key of the
``standard`` level; ``0`` switches that budget off. A key's level (admin UI)
multiplies both or lifts them. A quiet key may use a full minute's budget at once.
"""

from __future__ import annotations

import json
import math
import os
import threading
import time

CALLS_PER_MIN = int(os.environ.get("RATE_LIMIT_CALLS") or "120")
SEARCHES_PER_MIN = int(os.environ.get("RATE_LIMIT_SEARCHES") or "300")
LEVELS = {"standard": 1, "high": 5, "unlimited": 0}

_lock = threading.Lock()
_buckets: dict[tuple, tuple[float, float]] = {}     # (key id, budget) -> (tokens, updated)


def searches_in(tool: str, args: dict | None) -> int:
    """How many queries of this call get embedded."""
    if tool == "bible_search":
        return 1
    if tool != "sop_lookup":
        return 0
    queries = (args or {}).get("queries")
    if isinstance(queries, str):        # the SDK accepts a list sent as a JSON string
        try:
            queries = json.loads(queries)
        except ValueError:
            pass
    return max(1, len(queries)) if isinstance(queries, list) else 1


def limits(level: str) -> dict[str, int]:
    """Per-minute budgets of *level*; 0 = no limit."""
    factor = LEVELS.get(level, 1)
    return {"calls": CALLS_PER_MIN * factor, "searches": SEARCHES_PER_MIN * factor}


def check(key_id: int, level: str, searches: int = 0, now: float | None = None) -> str | None:
    """Take one call (and *searches*) from the key's budgets. None when allowed, else the
    message for the client; a refused call takes nothing."""
    now = time.monotonic() if now is None else now
    take, wait, over = [], 0.0, ""
    with _lock:
        for budget, per_min in limits(level).items():
            cost = 1 if budget == "calls" else searches
            if per_min <= 0 or cost <= 0:
                continue
            cost = min(cost, per_min)       # a batch above the whole budget must still be able to pass
            tokens, at = _buckets.get((key_id, budget), (per_min, now))
            tokens = min(per_min, tokens + (now - at) * per_min / 60)
            if tokens < cost:
                need = (cost - tokens) * 60 / per_min
                if need > wait:
                    wait, over = need, f"{per_min} {'tool calls' if budget == 'calls' else 'search queries'}"
            take.append(((key_id, budget), tokens - cost))
        if not over:
            for slot, tokens in take:
                _buckets[slot] = (tokens, now)
            return None
    return (f"rate limit reached: this key may use {over} per minute. "
            f"Wait {math.ceil(wait)} seconds, then retry.")
