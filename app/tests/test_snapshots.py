"""Time limits of ``app/snapshots.py``: a slow snapshot must not fail the import.

    python -m app.tests.test_snapshots
"""

from __future__ import annotations

import unittest
from unittest import mock

import requests

from app import snapshots
from app.tests.fake_qdrant import FakeQdrant


class SnapshotTimeoutTest(unittest.TestCase):
    def test_create_and_restore_allow_a_large_collection(self):
        reply = mock.Mock(status_code=200)
        reply.json.return_value = {"result": {"name": "s1"}}
        with mock.patch.object(snapshots.requests, "post", return_value=reply) as post, \
                mock.patch.object(snapshots.requests, "put", return_value=reply) as put:
            snapshots.create("sop", "http://q")
            snapshots.restore("sop", "s1", "http://q")
        for call, at_least in ((post, 1800), (put, 3600)):
            connect, read = call.call_args.kwargs["timeout"]
            self.assertLessEqual(connect, 30)
            self.assertGreaterEqual(read, at_least)

    def test_read_timeout_says_what_to_check(self):
        with mock.patch.object(snapshots.requests, "post",
                               side_effect=requests.ReadTimeout("Read timed out.")):
            with self.assertRaisesRegex(snapshots.SnapshotError,
                                        "SNAPSHOT_TIMEOUT_S.*may still be writing"):
                snapshots.create("sop", "http://q")

    def test_prune_keeps_the_newest_and_the_protected_one(self):
        q = FakeQdrant()
        self.addCleanup(q.stop)
        q.create_collection("sop", "dense")
        names = [snapshots.create("sop", q.url)["name"] for _ in range(7)]
        # names[0] is the oldest by time; protected, it counts as the newest
        gone = snapshots.prune("sop", 5, q.url, protect=names[0])
        self.assertEqual(sorted(gone), sorted(names[1:3]))
        left = [s["name"] for s in snapshots.list_snapshots("sop", q.url)]
        self.assertEqual(sorted(left), sorted([names[0], *names[3:]]))


if __name__ == "__main__":
    unittest.main()
