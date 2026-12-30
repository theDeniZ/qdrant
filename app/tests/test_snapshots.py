"""Time limits of ``app/snapshots.py``: a slow snapshot must not fail the import.

    python -m app.tests.test_snapshots
"""

from __future__ import annotations

import unittest
from unittest import mock

import requests

from app import snapshots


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


if __name__ == "__main__":
    unittest.main()
