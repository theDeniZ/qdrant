"""Rate limit, call log, the Qdrant API key and the admin pages that show them.

Standalone ``unittest``, no Qdrant or model needed::

    python -m app.tests.test_usage
"""

from __future__ import annotations

import base64
import os
import re
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

_TMP = tempfile.mkdtemp(prefix="qdrant-usage-test-")
os.environ["KEYS_DB"] = str(Path(_TMP) / "keys.db")
os.environ["ADMIN_PASSWORD"] = "test-secret"
os.environ["WARM_EMBEDDER"] = "0"
for _k in ("QDRANT_API_KEY", "RATE_LIMIT_CALLS", "RATE_LIMIT_SEARCHES", "CALL_LOG_DAYS", "PUBLIC_URL"):
    os.environ.pop(_k, None)
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from starlette.testclient import TestClient  # noqa: E402

from app import (admin, bible_tools, calllog, keystore, qdrant_auth, ratelimit, seed, server,  # noqa: E402
                 snapshots, sop_tools)
from app.tests.fake_qdrant import FakeQdrant  # noqa: E402

AUTH = {"Authorization": "Basic " + base64.b64encode(b"op:test-secret").decode()}


def _wipe() -> None:
    keystore.init()
    calllog.init()
    with keystore._conn() as c:
        c.execute("DELETE FROM mcp_calls")
    calllog._limited_rows.clear()
    ratelimit._buckets.clear()


class RateLimitTest(unittest.TestCase):
    def setUp(self):
        ratelimit._buckets.clear()

    def test_budget_refills_and_keys_are_independent(self):
        for _ in range(ratelimit.CALLS_PER_MIN):
            self.assertIsNone(ratelimit.check(1, "standard", now=0))
        self.assertIn("rate limit reached", ratelimit.check(1, "standard", now=0))
        self.assertIsNone(ratelimit.check(2, "standard", now=0))
        self.assertIsNone(ratelimit.check(1, "standard", now=1))

    def test_batches_count_per_query(self):
        full = ratelimit.SEARCHES_PER_MIN // 50
        for _ in range(full):
            self.assertIsNone(ratelimit.check(1, "standard", 50, now=0))
        msg = ratelimit.check(1, "standard", 50, now=0)
        self.assertIn("search queries per minute. Wait 10 seconds", msg)
        # The refused search took nothing: plain calls go on.
        self.assertIsNone(ratelimit.check(1, "standard", 0, now=0))

    def test_levels(self):
        for _ in range(ratelimit.CALLS_PER_MIN * 5):
            self.assertIsNone(ratelimit.check(1, "high", now=0))
            self.assertIsNone(ratelimit.check(2, "unlimited", 50, now=0))
        self.assertIsNotNone(ratelimit.check(1, "high", now=0))

    def test_a_batch_above_the_budget_can_still_pass(self):
        with mock.patch.object(ratelimit, "SEARCHES_PER_MIN", 10):
            self.assertIsNone(ratelimit.check(1, "standard", 50, now=0))
            self.assertIsNotNone(ratelimit.check(1, "standard", 50, now=30))
            self.assertIsNone(ratelimit.check(1, "standard", 50, now=60))

    def test_searches_in(self):
        for args, n in (({"query": "a"}, 1), ({"queries": ["a", "b"]}, 2), ({"queries": '["a","b","c"]'}, 3),
                        ({"queries": "x"}, 1), ({"queries": []}, 1), (None, 1)):
            self.assertEqual(ratelimit.searches_in("sop_lookup", args), n, args)
        self.assertEqual(ratelimit.searches_in("bible_lookup", {"ref": "x"}), 0)


class CallLogTest(unittest.TestCase):
    def setUp(self):
        _wipe()

    def rec(self, outcome="ok", tool="bible_lookup", **kw):
        calllog.record(**{"key_id": 1, "key_name": "a", "endpoint": "e", "tool": tool,
                          "outcome": outcome, **kw})

    def test_counts(self):
        self.rec()
        self.rec("error", error="x")
        self.rec(tool="sop_lookup", searches=7, key_id=2, key_name="b")
        now = time.time()
        u = calllog.usage(now - 3 * 86400, 86400)
        self.assertEqual([u["total"][k] for k in ("total", "ok", "error", "limited", "searches")], [3, 2, 1, 0, 7])
        self.assertEqual({r["name"]: r["total"] for r in u["keys"]}, {"a": 2, "b": 1})
        self.assertEqual(sum(b["total"] for b in u["buckets"]), 3)
        self.assertEqual(len(u["buckets"]), 4)
        self.assertEqual(calllog.usage(now - 60, 86400, key_id=2)["total"]["total"], 1)

    def test_refusals_share_a_row(self):
        with mock.patch.object(calllog.time, "time", return_value=1_000_000.0):
            for _ in range(50):
                self.rec("limited")
        rows, _ = calllog.calls()
        self.assertEqual([(r["n"], r["outcome"]) for r in rows], [(50, "limited")])

    def test_retention(self):
        with mock.patch.object(calllog.time, "time", return_value=time.time() - 91 * 86400):
            self.rec()
        calllog._last_prune = 0
        self.rec()
        self.assertEqual(len(calllog.calls()[0]), 1)

    def test_paging(self):
        for i in range(5):
            self.rec(args={"i": i})
        page, more = calllog.calls(limit=3)
        rest, end = calllog.calls(limit=3, before_id=more)
        self.assertEqual([r["args"] for r in page + rest], [f'{{"i": {i}}}' for i in (4, 3, 2, 1, 0)])
        self.assertIsNone(end)

    def test_long_arguments_are_cut(self):
        text = calllog.shorten_args({"queries": ["x" * 5000] * 50})
        self.assertLessEqual(len(text), calllog._ARGS_MAX + 1)

    def test_a_broken_log_never_fails_a_call(self):
        with mock.patch.object(keystore, "_conn", side_effect=sqlite3.OperationalError("disk full")), \
                self.assertLogs("calllog", "ERROR"):
            self.rec()


class ServedCallsTest(unittest.TestCase):
    """Limit and log on the real endpoints."""

    @classmethod
    def setUpClass(cls):
        keystore.init()
        cls.key = keystore.create("Served <b>")
        cls.key_id = keystore.key_id(cls.key)
        cls.patches = [mock.patch.object(seed, "ensure_data_dirs"),
                       mock.patch.object(seed, "remove_legacy_files"),
                       mock.patch.object(sop_tools, "warm_books")]
        for p in cls.patches:
            p.start()
        cls.cm = TestClient(server.app)
        cls.client = cls.cm.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.cm.__exit__(None, None, None)
        for p in cls.patches:
            p.stop()

    def setUp(self):
        _wipe()
        keystore.set_limit(self.key_id, "standard")

    def call(self, tool, args=None, path="/mcp"):
        r = self.client.post(path, headers={"Accept": "application/json, text/event-stream",
                                            "Authorization": f"Bearer {self.key}"},
                             json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                   "params": {"name": tool, "arguments": args or {}}})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def test_every_outcome_is_logged_under_the_key(self):
        self.call("skill_get")
        self.call("skill_get", {"name": "nope"})
        self.call("sop_lookup", {}, path="/sop/mcp")        # returns {"error": …}
        self.call("no_such_tool")
        rows = calllog.calls()[0][::-1]
        self.assertEqual([(r["tool"], r["outcome"], r["endpoint"]) for r in rows], [
            ("skill_get", "ok", "qdrant-tools"), ("skill_get", "error", "qdrant-tools"),
            ("sop_lookup", "error", "sop-tools"), ("no_such_tool", "error", "qdrant-tools")])
        self.assertEqual({(r["key_id"], r["key_name"]) for r in rows}, {(self.key_id, "Served <b>")})
        self.assertIn("pass `query`", rows[2]["error"])

    def test_limit_reaches_the_client_and_the_level_lifts_it(self):
        with mock.patch.object(ratelimit, "CALLS_PER_MIN", 2):
            self.call("skill_get")
            self.call("skill_get")
            res = self.call("skill_get")["result"]
            self.assertTrue(res["isError"])
            self.assertIn("rate limit reached", res["content"][0]["text"])
            self.assertEqual(calllog.calls()[0][0]["outcome"], "limited")
            keystore.set_limit(self.key_id, "unlimited")
            self.assertFalse(self.call("skill_get")["result"].get("isError"))


class QdrantKeyTest(unittest.TestCase):
    def setUp(self):
        self.q = FakeQdrant()
        self.q.api_key = "s3cret"
        for c in ("sop", "bibles"):
            self.q.create_collection(c, "v", 4)
        ps = [mock.patch.object(m, "_QDRANT_URL", self.q.url) for m in (sop_tools, bible_tools)]
        ps.append(mock.patch.dict(os.environ, {"QDRANT_URL": self.q.url}))
        for p in ps:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.q.stop)

    def test_no_key_no_header(self):
        self.assertEqual(qdrant_auth.headers(), {})
        with self.assertRaisesRegex(Exception, "401"):
            sop_tools._qdrant("points/scroll", {"limit": 1})

    def test_key_is_sent(self):
        with mock.patch.dict(os.environ, {"QDRANT_API_KEY": "s3cret"}):
            sop_tools._qdrant("points/scroll", {"limit": 1})
            bible_tools._scroll_all()
            snap = snapshots.create("sop")
            snapshots.restore("sop", snap["name"])

    def test_every_request_in_the_code_sends_it(self):
        for path in (ROOT / "app").glob("*.py"):
            code = path.read_text(encoding="utf-8")
            for m in re.finditer(r"requests\.(get|post|put|patch|delete)\(", code):
                self.assertIn("headers=qdrant_auth.headers()", code[m.start():m.start() + 260],
                              f"{path.name}: {code[m.start():m.start() + 80]}")


class AdminPagesTest(unittest.TestCase):
    def setUp(self):
        _wipe()
        self.client = TestClient(admin.app, follow_redirects=False)
        with keystore._conn() as c:
            c.execute("DELETE FROM api_keys WHERE name LIKE 'Admin%'")
        self.key_id = keystore.key_id(keystore.create("Admin <i>"))

    def test_password_is_needed(self):
        for path in ("/", "/usage", "/import", "/status", "/static/admin.css"):
            self.assertEqual(self.client.get(path).status_code, 401, path)
        self.assertEqual(self.client.post(f"/keys/{self.key_id}/limit", data={"level": "high"}).status_code, 401)

    def test_limit_level(self):
        url = f"/keys/{self.key_id}/limit"
        self.assertEqual(self.client.post(url, data={"level": "high"}, headers=AUTH).status_code, 303)
        level = {k["id"]: k["limit_level"] for k in keystore.list_keys()}[self.key_id]
        self.assertEqual(level, "high")
        self.assertEqual(self.client.post(url, data={"level": "x"}, headers=AUTH).status_code, 400)
        bad = {**AUTH, "Origin": "http://evil.example"}
        self.assertEqual(self.client.post(url, data={"level": "high"}, headers=bad).status_code, 403)

    def test_pages_escape_what_clients_send(self):
        calllog.record(key_id=self.key_id, key_name="Admin <i>", endpoint="e", tool="<script>x",
                       outcome="error", error="<img src=x>", args={"q": "<svg>" + "y" * 200})
        for path in ("/", "/usage", "/usage?range=24h&key=1", f"/usage?range=30d&key={self.key_id}&tool=<script>x",
                     "/usage?range=zz&key=-1&before=99999999999999999999999&outcome=<b>", "/import"):
            r = self.client.get(path, headers=AUTH)
            self.assertEqual(r.status_code, 200, path)
            for raw in ("<i>\"", "Admin <i>", "<script>x", "<img", "<svg>"):
                self.assertNotIn(raw, r.text, path)
        self.assertIn("&lt;script&gt;x", self.client.get("/usage", headers=AUTH).text)

    def test_static_files_are_a_fixed_list(self):
        for name, code in (("admin.css", 200), ("admin.js", 200), ("import.js", 200), ("keys.db", 404)):
            self.assertEqual(self.client.get(f"/static/{name}", headers=AUTH).status_code, code)

    def test_status(self):
        q = FakeQdrant()
        self.addCleanup(q.stop)
        q.api_key = "s3cret"
        with mock.patch.dict(os.environ, {"QDRANT_URL": q.url}):
            r = self.client.get("/status", headers=AUTH)
        self.assertEqual((r.json()["ok"], r.json()["api_key"]), (False, False))
        self.assertNotIn("s3cret", r.text)


class MigrationTest(unittest.TestCase):
    def test_an_existing_key_store_gets_the_new_column(self):
        path = str(Path(_TMP) / "old.db")
        with sqlite3.connect(path) as c:
            c.execute("CREATE TABLE api_keys (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE, "
                      "key_hash TEXT NOT NULL UNIQUE, prefix TEXT NOT NULL, created_at REAL NOT NULL, "
                      "revoked_at REAL, last_used_at REAL)")
            c.execute("INSERT INTO api_keys (name, key_hash, prefix, created_at) VALUES ('old', ?, 'qd_', 1)",
                      (keystore._hash("qd_old"),))
        with mock.patch.object(keystore, "_DB_PATH", path):
            keystore.init()
            keystore.init()
            self.assertEqual(keystore.resolve("qd_old"), {"id": 1, "name": "old", "limit_level": "standard"})


if __name__ == "__main__":
    unittest.main()
