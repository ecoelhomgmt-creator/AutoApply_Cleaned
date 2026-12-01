import tempfile
import unittest
from unittest.mock import patch

from fastapi import HTTPException

from app import db, profile
import server
import worker


class RunNowTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        home = patch.object(db, "HOME", folder.name)
        home.start()
        self.addCleanup(home.stop)
        fixture = patch.object(profile, "load", return_value={"preferences": {}})
        fixture.start()
        self.addCleanup(fixture.stop)
        self.conn = db.connect(":memory:")
        self.connection_patch = patch.object(server, "conn", self.conn)
        self.connection_patch.start()

    def tearDown(self):
        self.connection_patch.stop()
        self.conn.close()

    def test_paused_queue_refuses(self):
        db.update_queue(self.conn, status="paused")
        with patch("subprocess.Popen") as popen, self.assertRaises(HTTPException) as caught:
            server.run_now()
        self.assertEqual(caught.exception.status_code, 400)
        popen.assert_not_called()

    def test_online_worker_is_woken_not_duplicated(self):
        with patch.object(server.runtime, "snapshot", return_value={"state": "online"}), \
                patch("subprocess.Popen") as popen:
            result = server.run_now()
        self.assertEqual(result["started"], "woke_worker")
        self.assertTrue(db.queue(self.conn)["run_requested_at"])
        popen.assert_not_called()

    def test_offline_worker_starts_one_pass(self):
        with patch.object(server.runtime, "snapshot", return_value={"state": "offline"}), \
                patch("subprocess.Popen") as popen:
            result = server.run_now()
        self.assertEqual(result["started"], "one_pass")
        self.assertIn("--once", popen.call_args[0][0])

    def test_unresponsive_worker_refuses(self):
        with patch.object(server.runtime, "snapshot", return_value={"state": "unresponsive"}), \
                patch("subprocess.Popen") as popen, self.assertRaises(HTTPException) as caught:
            server.run_now()
        self.assertEqual(caught.exception.status_code, 409)
        popen.assert_not_called()

    def test_worker_wakes_early_on_request(self):
        db.update_queue(self.conn, run_requested_at=db.now())
        with patch.object(worker.time, "sleep") as sleep:
            worker.wait_for_next_pass(self.conn, 600)
        sleep.assert_not_called()


if __name__ == "__main__":
    unittest.main()
