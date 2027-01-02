"""HTML of the admin UI. Pure functions: data in, page out; routes are in ``admin.py``.

Everything that comes from a key name or an MCP client goes through ``_e``.
"""

from __future__ import annotations

import html
import math
from datetime import datetime, timezone
from urllib.parse import urlencode

from . import calllog, ratelimit

# value: (label, span in seconds, bar width in seconds)
RANGES = {
    "24h": ("Last 24 hours", 86400, 3600),
    "7d": ("Last 7 days", 7 * 86400, 86400),
    "30d": ("Last 30 days", 30 * 86400, 86400),
    "90d": ("Last 90 days", 90 * 86400, 86400),
}
_OUTCOME_LABELS = {"ok": "OK", "error": "Failed", "limited": "Rate-limited"}
_NAV = (("/", "Keys"), ("/usage", "Usage"), ("/import", "Corpus"))


def _e(value) -> str:
    return html.escape(str(value))


def _n(value) -> str:
    return f"{int(value or 0):,}"


def _utc(ts: float, fmt: str) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime(fmt)


def _time(ts: float | None) -> str:
    return f'<time data-ts="{ts:.0f}">{_utc(ts, "%Y-%m-%d %H:%M UTC")}</time>' if ts else "–"


def _options(choices, selected) -> str:
    return "".join(f'<option value="{_e(v)}"{" selected" if str(v) == str(selected) else ""}>{_e(label)}</option>'
                   for v, label in choices)


def _layout(title: str, path: str, body: str, scripts: str = "") -> str:
    nav = "".join(f'<a href="{href}"{" aria-current=page" if href == path else ""}>{label}</a>'
                  for href, label in _NAV)
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_e(title)} · bible-sop admin</title>
<link rel="stylesheet" href="/static/admin.css"><script src="/static/admin.js"></script>{scripts}</head>
<body><header class="top"><div><span class="brand">bible-sop</span><nav>{nav}</nav>
<span id="store" role="status">Checking Qdrant…</span></div></header>
<main>{body}</main></body></html>"""


# ── keys ─────────────────────────────────────────────────────────────────────

def _level_text(level: str) -> str:
    lim = ratelimit.limits(level)
    parts = [f"{_n(lim[b])} {what}" for b, what in (("calls", "calls"), ("searches", "search queries")) if lim[b]]
    return f"<b>{level.capitalize()}</b>: {' and '.join(parts) + ' per minute' if parts else 'no limit'}"


def _copy(label: str, value: str) -> str:
    return (f'<div class="field">{label}</div><div class="copy"><code>{_e(value)}</code>'
            f'<button type="button" data-copy>Copy</button></div>')


def keys_page(keys: list[dict], sessions: dict[int, int], calls_24h: dict[int, int], public_url: str,
              new_key: tuple[str, str] | None = None, error: str = "") -> str:
    levels = [(lv, lv.capitalize()) for lv in ratelimit.LEVELS]
    rows = []
    for k in keys:
        kid, off = k["id"], k["revoked_at"] is not None
        if off:
            limit = f'<span class="badge">Revoked</span> {_time(k["revoked_at"])}'
            action = (f'<form class="inline" method="post" action="/keys/{kid}/delete" '
                      f'data-confirm="Delete this key from the list? Its call log stays.">'
                      f'<button class="danger">Delete</button></form>')
        else:
            limit = (f'<form class="inline" method="post" action="/keys/{kid}/limit">'
                     f'<select name="level" data-autosubmit aria-label="Rate limit of {_e(k["name"])}">'
                     f'{_options(levels, k["limit_level"])}</select> <button>Save</button></form>')
            action = (f'<form class="inline" method="post" action="/keys/{kid}/revoke" '
                      f'data-confirm="Revoke this key? Its clients lose access on their next request.">'
                      f'<button class="danger">Revoke</button></form>')
        rows.append(
            f'<tr class="{"off" if off else ""}"><td class="name"><b>{_e(k["name"])}</b>'
            f'<code>{_e(k["prefix"])}…</code></td><td>{limit}</td>'
            f'<td class="num"><a href="/usage?range=24h&amp;key={kid}">{_n(calls_24h.get(kid))}</a></td>'
            f'<td>{_time(k["last_used_at"])}</td><td class="num">{sessions.get(kid, 0) or "–"}</td>'
            f'<td>{_time(k["created_at"])}</td><td>{action}</td></tr>')
    banner = ""
    if new_key:
        name, key = new_key
        banner = (
            f'<section class="card new"><h2>Key “{_e(name)}” created</h2>'
            f'<p>Copy it now. It is stored only as a hash and is not shown again.</p>'
            + _copy("Key", key)
            + _copy("Connector URL (or <code>/sop/mcp</code>, <code>/bible/mcp</code>)", f"{public_url}/mcp")
            + _copy("Header for Claude Code and other clients", f"Authorization: Bearer {key}")
            + '<p class="muted">claude.ai custom connector: under Advanced settings enter any OAuth Client ID '
              'and this key as the OAuth Client Secret. Or leave both empty and paste the key on the '
              'sign-in page.</p></section>')
    err = f'<div class="notice bad" role="alert">{_e(error)}</div>' if error else ""
    table = (f'<div class="scroll"><table><thead><tr><th>Key</th><th>Rate limit</th>'
             f'<th class="num">Calls, 24 h</th><th>Last used</th><th class="num">OAuth sessions</th>'
             f'<th>Created</th><th></th></tr></thead><tbody>{"".join(rows)}</tbody></table></div>'
             f'<div class="row muted"><span>{". ".join(map(_level_text, ratelimit.LEVELS))}. '
             f'A batched search counts once per query.</span></div>'
             if rows else '<div class="empty">No keys yet. Create one above for each person or program.</div>')
    return _layout("Keys", "/", f"""<h1>API keys</h1>
<p class="lead">Give each person or program its own key, so that usage can be told apart and one key can be
revoked without touching the others.</p>{err}{banner}
<section class="card"><form method="post" action="/keys" class="row end">
<label class="stack">New key for<input name="name" placeholder="Name of the person or program" required maxlength="80" size="34"></label>
<button class="primary">Create key</button></form></section>
<section class="card">{table}</section>""")


# ── usage ────────────────────────────────────────────────────────────────────

def _nice_max(value: int) -> int:
    """The smallest 1/2/4/6/8·10ⁿ that holds *value*, so half of it is a round tick too."""
    if value <= 2:
        return 2
    base = 10 ** int(math.log10(value))
    return next(m * base for m in (1, 2, 4, 6, 8, 10) if m * base >= value and m * base % 2 == 0)


def _chart(buckets: list[dict], hourly: bool) -> str:
    top = _nice_max(max((b["total"] for b in buckets), default=0))
    every = max(1, math.ceil(len(buckets) / 8))
    slots = []
    for i, b in enumerate(buckets):
        when = _utc(b["at"], "%H:%M" if hourly else "%d %b")
        failed = "".join(f"<br>{_OUTCOME_LABELS[o]}: {_n(b[o])}" for o in ("error", "limited") if b[o])
        edge = " first" if i < 2 else " last" if i > len(buckets) - 3 else ""
        bar = f'<i style="height:{max(b["total"] / top * 100, 1.2):.1f}%"></i>' if b["total"] else ""
        tick = f'<span class="tick">{when}</span>' if i % every == 0 else ""
        slots.append(f'<div class="slot{edge}" tabindex="0" role="img" aria-label="{when}: {_n(b["total"])} calls">'
                     f'{bar}{tick}<div class="tip"><b>{_n(b["total"])}</b> calls, {when}{failed}</div></div>')
    grid = "".join(f'<div class="gridline" style="bottom:{pct}%"><span>{_n(top * pct // 100)}</span></div>'
                   for pct in (50, 100))
    return f'<div class="chart"><div class="plot">{grid}{"".join(slots)}</div></div>'


def _breakdown(title: str, first: str, rows: list[dict], cell) -> str:
    body = "".join(
        f'<tr><td>{cell(r)}</td><td class="num">{_n(r["total"])}</td><td class="num">{_n(r["searches"])}</td>'
        f'<td class="num">{_n(r["error"])}</td><td class="num">{_n(r["limited"])}</td>'
        f'<td class="num">{_n(r["avg_ms"])} ms</td><td>{_time(r["last_at"])}</td></tr>' for r in rows)
    return (f'<section class="card"><h2>{title}</h2><div class="scroll"><table><thead><tr><th>{first}</th>'
            f'<th class="num">Calls</th><th class="num">Searches</th><th class="num">Failed</th>'
            f'<th class="num">Rate-limited</th><th class="num">Average time</th><th>Last call</th></tr></thead>'
            f'<tbody>{body}</tbody></table></div></section>')


def _log_row(r: dict) -> str:
    outcome = _OUTCOME_LABELS.get(r["outcome"], r["outcome"]) + (f' ×{_n(r["n"])}' if r["n"] > 1 else "")
    err = f'<div class="err">{_e(r["error"])}</div>' if r["error"] else ""
    args = r["args"] if r["args"] not in ("", "{}") else ""
    if len(args) > 120:
        args = f'<details><summary>{_e(args[:110])}…</summary><code>{_e(args)}</code></details>'
    else:
        args = f"<code>{_e(args)}</code>" if args else ""
    return (f'<tr><td>{_time(r["at"])}</td><td>{_e(r["key_name"])}</td><td><code>{_e(r["tool"])}</code></td>'
            f'<td><span class="badge {_e(r["outcome"])}">{outcome}</span></td>'
            f'<td class="num nowrap">{_n(r["duration_ms"])} ms</td><td class="detail">{err}{args}</td></tr>')


def usage_page(usage: dict, calls: list[dict], next_before: int | None, names: dict, span: str,
               flt: dict) -> str:
    def link(**change) -> str:
        q = {"range": span, "key": flt["key_id"], "tool": flt["tool"], "outcome": flt["outcome"], **change}
        return "/usage?" + _e(urlencode({k: v for k, v in q.items() if v not in (None, "")}))

    total = usage["total"]
    filters = f"""<form class="row end" method="get" action="/usage">
<label class="stack">Period<select name="range" data-autosubmit>{_options([(k, v[0]) for k, v in RANGES.items()], span)}</select></label>
<label class="stack">Key<select name="key" data-autosubmit>{_options([("", "All keys"), *names["keys"]], flt["key_id"] or "")}</select></label>
<label class="stack">Tool<select name="tool" data-autosubmit>{_options([("", "All tools"), *((t, t) for t in names["tools"])], flt["tool"])}</select></label>
<label class="stack">Result<select name="outcome" data-autosubmit>{_options([("", "All results"), *_OUTCOME_LABELS.items()], flt["outcome"])}</select></label>
<button>Apply</button></form>"""
    keep = (f"Calls are kept for {calllog.RETENTION_DAYS} days." if calllog.RETENTION_DAYS > 0
            else "Calls are kept forever.")
    head = f"""<h1>Usage</h1><p class="lead">Every tool call, by key. {keep}</p>{filters}"""
    if not total["total"]:
        return _layout("Usage", "/usage", head + '<section class="card"><div class="empty">No calls match. '
                                                 'Choose a longer period or fewer filters.</div></section>')
    tiles = "".join(f'<div class="tile"><b>{_n(total[k])}</b><span>{label}</span></div>' for k, label in (
        ("total", "Tool calls"), ("searches", "Search queries"), ("error", "Failed"), ("limited", "Rate-limited")))
    hourly = RANGES[span][2] < 86400
    more = (f'<div class="pager"><a class="button" href="{link(before=next_before)}">Older calls</a></div>'
            if next_before else "")
    return _layout("Usage", "/usage", f"""{head}
<div class="tiles">{tiles}</div>
<section class="card"><h2>Calls per {"hour" if hourly else "day"} (UTC)</h2>{_chart(usage["buckets"], hourly)}</section>
<div class="split">
{_breakdown("By key", "Key", usage["keys"], lambda r: f'<a href="{link(key=r["key_id"])}">{_e(r["name"])}</a>')}
{_breakdown("By tool", "Tool", usage["tools"], lambda r: f'<a href="{link(tool=r["tool"])}"><code>{_e(r["tool"])}</code></a>')}
</div>
<section class="card"><h2>Call log</h2><div class="scroll"><table><thead><tr><th>Time</th><th>Key</th><th>Tool</th>
<th>Result</th><th class="num">Took</th><th>Request</th></tr></thead>
<tbody>{"".join(map(_log_row, calls))}</tbody></table></div>{more}</section>""")


# ── corpus import (behaviour: static/import.js, which relies on these ids) ───

def import_page(stages: list[str]) -> str:
    stage_lis = "".join(f'<li id="stage-{s}" class="stage pending">{s}</li>' for s in stages)
    return _layout("Corpus", "/import", f"""<h1>Corpus</h1>
<p class="lead">Import a <code>.sopack</code> into Qdrant, follow the job, and undo it if needed. Start with a
dry run: it checks everything and writes nothing.</p>

<section class="card"><h2>Import packs</h2>
<div id="dropzone" class="dropzone" tabindex="0" role="button">Drop .sopack files here, or click to choose them.</div>
<input type="file" id="file-input" accept=".sopack" multiple class="hidden">
<div class="row"><progress id="upload-bar" value="0" max="100"></progress><span id="upload-label"></span></div>
<div id="pack-queue"></div>
<p class="muted">Several packs are imported as one job with one snapshot and the options below. If one fails,
all of them are rolled back.</p>
<div class="row"><label><input type="checkbox" id="allow-overwrite"> Allow overwrite</label>
<span class="muted">Replaces points that already exist in the collection.</span></div>
<div class="row"><label><input type="checkbox" id="allow-same-title"> Allow same title</label>
<span class="muted">For a separate volume or edition of a book that is already live.</span></div>
<div class="row"><button id="dry-run-btn" class="primary" disabled>Dry run</button>
<button id="import-btn" disabled>Import</button></div></section>

<section class="card" id="job-panel"><h2>Current job</h2>
<div id="job-status"><span class="muted">No job running.</span></div>
<ul id="stage-list" class="stagelist">{stage_lis}</ul>
<div class="row"><progress id="job-bar" value="0" max="100"></progress></div>
<div id="log-view"></div></section>

<section class="card"><h2>Jobs</h2><div class="scroll">
<table id="jobs-table"><thead><tr><th>Job</th><th>Pack</th><th>Mode</th><th>Status</th>
<th>Stage</th><th>Created</th><th>Operator</th><th></th></tr></thead>
<tbody><tr><td colspan="8" class="muted">Loading…</td></tr></tbody></table></div></section>

<section class="card"><h2>Packs</h2><div class="scroll">
<table id="packs-table"><thead><tr><th>Pack</th><th>Name</th><th>Profile</th><th>Points</th>
<th>Books</th><th>Size</th><th>Uploaded</th><th>Imported by</th><th></th></tr></thead>
<tbody><tr><td colspan="9" class="muted">Loading…</td></tr></tbody></table></div></section>

<section class="card"><h2>Delete books</h2>
<p class="muted">Removes every point of a book in one language. A snapshot and an undo ledger are taken first,
so the job’s Rollback puts the books back.</p>
<div class="row end">
<label class="stack">Language<input id="del-lang" value="en" size="4"></label>
<label class="stack">Book codes<input id="del-codes" placeholder="BAB, MON, MSp, SYPT" size="32"></label>
<button id="del-lookup-btn">Look up</button></div>
<div id="del-preview"></div>
<div class="row"><label><input type="checkbox" id="del-allow-paired"> Allow deleting the original of a live translation</label></div>
<div class="row"><button id="del-btn" class="danger" disabled>Delete books</button></div></section>""",
                   scripts='<script src="/static/import.js"></script>')
