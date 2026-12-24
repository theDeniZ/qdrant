"""Log of MCP tool calls: who called what, when, how it ended.

One row per call in the key store's SQLite file, written by ``app/server.py``
and shown on the admin UI's Usage page. The key's name is copied into the row,
so the log outlives a deleted key. Rate-limited calls of one key and tool share
one row per minute (``n`` counts them): a client that keeps hammering must not
be able to fill the disk through its own refusals.

``CALL_LOG_DAYS`` (default 90) is the retention; ``0`` keeps everything.
"""

from __future__ import annotations

import json
import logging
import os
import time
from contextlib import closing
from typing import Any

from . import keystore

log = logging.getLogger("calllog")

RETENTION_DAYS = int(os.environ.get("CALL_LOG_DAYS") or "90")
OUTCOMES = ("ok", "error", "limited")
_PRUNE_EVERY_S = 3600
_TEXT_MAX = 200
_ARGS_MAX = 1500
_ITEMS_MAX = 10

_last_prune = 0.0
_limited_rows: dict[tuple, tuple[int, int]] = {}    # (key, endpoint, tool) -> (minute, row id)


def init() -> None:
    with keystore._lock, closing(keystore._conn()) as c, c:
        c.execute("""
            CREATE TABLE IF NOT EXISTS mcp_calls (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                at          REAL NOT NULL,
                key_id      INTEGER,
                key_name    TEXT NOT NULL,
                endpoint    TEXT NOT NULL,
                tool        TEXT NOT NULL,
                outcome     TEXT NOT NULL,          -- 'ok' | 'error' | 'limited'
                n           INTEGER NOT NULL DEFAULT 1,
                searches    INTEGER NOT NULL DEFAULT 0,
                duration_ms INTEGER NOT NULL DEFAULT 0,
                error       TEXT NOT NULL DEFAULT '',
                args        TEXT NOT NULL DEFAULT ''
            )""")
        c.execute("CREATE INDEX IF NOT EXISTS ix_mcp_calls_at ON mcp_calls (at)")
        c.execute("CREATE INDEX IF NOT EXISTS ix_mcp_calls_key_at ON mcp_calls (key_id, at)")


def _short(value: Any, depth: int = 0) -> Any:
    if isinstance(value, str):
        return value if len(value) <= _TEXT_MAX else f"{value[:_TEXT_MAX]}… ({len(value)} chars)"
    if isinstance(value, (list, dict)) and depth >= 3:
        return f"<{len(value)} items>"
    if isinstance(value, list):
        out = [_short(v, depth + 1) for v in value[:_ITEMS_MAX]]
        return out + [f"… {len(value) - _ITEMS_MAX} more"] if len(value) > _ITEMS_MAX else out
    if isinstance(value, dict):
        return {str(k)[:64]: _short(v, depth + 1) for k, v in list(value.items())[:20]}
    return value


def shorten_args(args: dict | None) -> str:
    text = json.dumps(_short(args or {}), ensure_ascii=False, default=str)
    return text if len(text) <= _ARGS_MAX else text[:_ARGS_MAX] + "…"


def record(*, key_id: int | None, key_name: str, endpoint: str, tool: str, outcome: str,
           searches: int = 0, duration_ms: int = 0, error: str = "",
           args: dict | None = None) -> None:
    """Append one call. Never raises: logging must not fail a tool."""
    global _last_prune
    try:
        now = time.time()
        tool = str(tool)[:64]
        slot, minute = (key_id, endpoint, tool), int(now // 60)
        with keystore._lock, closing(keystore._conn()) as c, c:
            if outcome == "limited":
                seen = _limited_rows.get(slot)
                if seen and seen[0] == minute and c.execute(
                        "UPDATE mcp_calls SET n=n+1 WHERE id=?", (seen[1],)).rowcount:
                    return
            cur = c.execute(
                "INSERT INTO mcp_calls (at, key_id, key_name, endpoint, tool, outcome, searches, "
                "duration_ms, error, args) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (now, key_id, key_name, endpoint, tool, outcome, searches, int(duration_ms),
                 (error or "")[:500], shorten_args(args)))
            if outcome == "limited":
                if len(_limited_rows) > 1000:       # tool names come from the client
                    _limited_rows.clear()
                _limited_rows[slot] = (minute, cur.lastrowid)
            if RETENTION_DAYS > 0 and now - _last_prune > _PRUNE_EVERY_S:
                _last_prune = now
                c.execute("DELETE FROM mcp_calls WHERE at<?", (now - RETENTION_DAYS * 86400,))
    except Exception:
        log.exception("MCP call not logged")


# ── reading (admin UI) ───────────────────────────────────────────────────────

_SUMS = ("SUM(n) AS total, SUM(CASE WHEN outcome='ok' THEN n ELSE 0 END) AS ok, "
         "SUM(CASE WHEN outcome='error' THEN n ELSE 0 END) AS error, "
         "SUM(CASE WHEN outcome='limited' THEN n ELSE 0 END) AS limited, "
         "SUM(CASE WHEN outcome!='limited' THEN searches ELSE 0 END) AS searches, "
         "MAX(at) AS last_at, "
         "AVG(CASE WHEN outcome='ok' THEN duration_ms END) AS avg_ms")


def _where(since: float | None = None, key_id: int | None = None, tool: str = "",
           outcome: str = "", before_id: int | None = None) -> tuple[str, list]:
    parts, params = ["1=1"], []
    for sql, value in (("at>=?", since), ("key_id=?", key_id), ("tool=?", tool or None),
                       ("outcome=?", outcome or None), ("id<?", before_id)):
        if value is not None:
            parts.append(sql)
            params.append(value)
    return " AND ".join(parts), params


def totals_by_key(since: float) -> dict[int, int]:
    with closing(keystore._conn()) as c:
        return {r["key_id"]: r["n"] for r in c.execute(
            "SELECT key_id, SUM(n) AS n FROM mcp_calls WHERE at>=? GROUP BY key_id", (since,))}


def usage(since: float, bucket_s: int, now: float | None = None, **flt) -> dict:
    """Totals, per key, per tool and per time bucket (UTC, gaps filled with zeros)."""
    now = now or time.time()
    where, params = _where(since, **flt)
    with closing(keystore._conn()) as c:
        def rows(select: str, tail: str = "") -> list[dict]:
            return [dict(r) for r in c.execute(
                f"SELECT {select} {_SUMS} FROM mcp_calls WHERE {where} {tail}", params)]

        total = {k: v or 0 for k, v in rows("")[0].items()}
        keys = rows("key_id, MAX(key_name) AS name,", "GROUP BY key_id ORDER BY total DESC")
        tools = rows("tool,", "GROUP BY tool ORDER BY total DESC LIMIT 50")
        found = {r["b"]: r for r in rows(f"CAST(at/{int(bucket_s)} AS INTEGER) AS b,", "GROUP BY b")}
    zero = {"total": 0, "ok": 0, "error": 0, "limited": 0}
    buckets = [{"at": b * bucket_s, **{k: found.get(b, zero)[k] for k in zero}}
               for b in range(int(since // bucket_s), int(now // bucket_s) + 1)]
    return {"total": total, "keys": keys, "tools": tools, "buckets": buckets}


def calls(limit: int = 50, **flt) -> tuple[list[dict], int | None]:
    """The log, newest first, and the ``before_id`` of the next page (None at the end)."""
    where, params = _where(**flt)
    with closing(keystore._conn()) as c:
        rows = [dict(r) for r in c.execute(
            f"SELECT * FROM mcp_calls WHERE {where} ORDER BY id DESC LIMIT ?", [*params, limit + 1])]
    more = len(rows) > limit
    rows = rows[:limit]
    return rows, rows[-1]["id"] if more else None


def known_names() -> dict[str, list]:
    """Filter choices: every key and tool that appears in the log."""
    with closing(keystore._conn()) as c:
        return {
            "keys": [(r["key_id"], r["name"]) for r in c.execute(
                "SELECT key_id, MAX(key_name) AS name FROM mcp_calls WHERE key_id IS NOT NULL "
                "GROUP BY key_id ORDER BY name")],
            "tools": [r["tool"] for r in c.execute(
                "SELECT DISTINCT tool FROM mcp_calls ORDER BY tool LIMIT 100")]}
