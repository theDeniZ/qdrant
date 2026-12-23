"""The MCP endpoints over HTTP: tools, the served skills, old and new protocol clients.

Standalone ``unittest``, no Qdrant or model needed::

    python -m app.tests.test_server
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_TMP = tempfile.mkdtemp(prefix="qdrant-server-test-")
os.environ["KEYS_DB"] = str(Path(_TMP) / "keys.db")
os.environ["WARM_EMBEDDER"] = "0"
os.environ["QDRANT_URL"] = "http://127.0.0.1:9"       # nothing listens: no test may reach a real store
os.environ.pop("PUBLIC_URL", None)
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from starlette.testclient import TestClient  # noqa: E402

from app import bible_tools, keystore, seed, server, skills, sop_tools  # noqa: E402

NEW = "2026-07-28"
EXT = "io.modelcontextprotocol/skills"
SKILLS = {"corpus-lookup", "corpus-research", "quote-translate", "quote-verify"}


class ServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        keystore.init()
        cls.key = keystore.create("test")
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

    def rpc(self, method, params=None, path="/mcp", new=True, key=None):
        params = dict(params or {})
        headers = {"Accept": "application/json, text/event-stream",
                   "Authorization": f"Bearer {key or self.key}"}
        if new:
            headers |= {"MCP-Protocol-Version": NEW, "Mcp-Method": method}
            name = params.get("name") or params.get("uri")
            if name:
                headers["Mcp-Name"] = name
            params["_meta"] = {"io.modelcontextprotocol/protocolVersion": NEW,
                               "io.modelcontextprotocol/clientInfo": {"name": "t", "version": "1"},
                               "io.modelcontextprotocol/clientCapabilities": {}}
        return self.client.post(path, headers=headers, json={
            "jsonrpc": "2.0", "id": 1, "method": method, "params": params})

    def ok(self, *a, **kw):
        r = self.rpc(*a, **kw)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertNotIn("error", r.json(), r.text)
        return r.json()["result"]

    def test_key_needed(self):
        self.assertEqual(self.rpc("skills/list", key="qd_wrong").status_code, 401)

    def test_skills_are_declared_and_listed(self):
        self.assertIn(EXT, self.ok("server/discover")["capabilities"]["extensions"])
        listed = {s["frontmatter"]["name"]: s for s in self.ok("skills/list")["skills"]}
        self.assertEqual(set(listed), SKILLS)
        for name, s in listed.items():
            self.assertEqual(self.ok("skills/get", {"uri": s["uri"]})["skill"], s)
            for f in s["resources"]:
                text = self.ok("resources/read", {"uri": f["uri"]})["contents"][0]["text"].encode()
                self.assertEqual("sha256:" + hashlib.sha256(text).hexdigest(), f["digest"], f["uri"])
                path = f["uri"].removeprefix(f"skill://{name}/")
                on_disk = ROOT / "skills" / (path if path.startswith("references/") else f"{name}/{path}")
                self.assertEqual(text, on_disk.read_bytes())
            main = (ROOT / "skills" / name / "SKILL.md").read_text(encoding="utf-8")
            served = {f["uri"].removeprefix(f"skill://{name}/") for f in s["resources"]}
            links = set(re.findall(r"\]\((references/[^)#]+)", main))
            self.assertLessEqual(links, served, name)
            self.assertLessEqual(len(s["frontmatter"]["description"]), 1024, name)

    def test_scoped_endpoints_have_no_skills(self):
        for path, count in (("/sop/mcp", 6), ("/bible/mcp", 3)):
            self.assertNotIn(EXT, self.ok("server/discover", path=path)["capabilities"].get("extensions", {}))
            self.assertEqual(len(self.ok("tools/list", path=path)["tools"]), count)

    def test_older_clients_keep_working(self):
        """The claude.ai and CLI handshake before 2026-07-28."""
        init = self.ok("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                      "clientInfo": {"name": "old", "version": "1"}}, new=False)
        self.assertEqual(init["protocolVersion"], "2025-06-18")
        self.assertIn("skill_get", init["instructions"])
        tools = {t["name"]: t for t in self.ok("tools/list", new=False)["tools"]}
        self.assertEqual(len(tools), 10)
        self.assertTrue(all(t["annotations"]["readOnlyHint"] for t in tools.values()))
        res = self.ok("tools/call", {"name": "skill_get", "arguments": {}}, new=False)
        self.assertEqual({s["name"] for s in json.loads(res["content"][0]["text"])["skills"]}, SKILLS)

    def test_skill_get(self):
        out = skills.skill_get("quote-verify", "references/TOOLS.md")
        self.assertIn("references/TOOLS.md", out["files"])
        self.assertEqual(out["text"], (ROOT / "skills" / "references" / "TOOLS.md").read_text(encoding="utf-8"))
        for args in ({"name": "nope"}, {"name": "quote-verify", "file": "../../../requirements.txt"}):
            res = self.ok("tools/call", {"name": "skill_get", "arguments": args})
            self.assertTrue(res["isError"])
            self.assertIn("available:", res["content"][0]["text"])

    def test_error_text_reaches_the_client(self):
        def boom():
            raise ValueError("unknown translation xyz")
        with mock.patch.object(bible_tools, "_facet_bibles", boom):
            res = self.ok("tools/call", {"name": "bible_list_translations", "arguments": {}})
        self.assertTrue(res["isError"])
        self.assertIn("unknown translation xyz", res["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
