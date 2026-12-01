import unittest
from unittest.mock import patch

from app import applier, db, llm, match
import worker


class ModelWaitingTest(unittest.TestCase):
    def setUp(self):
        backup = patch.object(db, "backup", return_value=None)
        backup.start()
        self.addCleanup(backup.stop)
        self.conn = db.connect(":memory:")
        self.conn.execute(
            "INSERT INTO jobs (id, ats, url, company, title, status) "
            "VALUES ('greenhouse:1', 'greenhouse', 'https://example.com/?gh_jid=1', "
            "'Example', 'Example Role', 'pending')")
        self.conn.commit()

    def tearDown(self):
        self.conn.close()

    def test_scoring_limit_leaves_pending(self):
        with patch.object(llm, "unavailable_reason", return_value=None), \
                patch.object(match, "score", side_effect=llm.LLMUnavailable("Harness usage limit reached")):
            tally = match.run(self.conn, {}, log=lambda _: None)
        self.assertIn("usage limit", tally["blocked_reason"])
        self.assertEqual(db.get_job(self.conn, "greenhouse:1")["status"], "pending")

    def test_preparation_login_error_leaves_approved_and_sets_banner(self):
        db.set_status(self.conn, "greenhouse:1", "approved")
        job = db.get_job(self.conn, "greenhouse:1")
        with patch.object(applier, "schema_for"), \
                patch.object(llm, "unavailable_reason", return_value="Harness CLI is not logged in"):
            result = applier.apply_job(self.conn, job, {}, None, dry_run=False)
        self.assertEqual(result, "model_unavailable")
        self.assertEqual(db.get_job(self.conn, job["id"])["status"], "approved")
        self.assertIn("not logged in", db.queue(self.conn)["status_reason"])
        self.assertEqual(db.get_job(self.conn, job["id"])["application_attempts"], 0)

    def test_worker_surfaces_scoring_limit_and_skips_applying(self):
        with patch.object(worker, "due_search", return_value=False), \
                patch.object(worker.profile, "load", return_value={}), \
                patch.object(worker.match, "run", return_value={
                    "scored": 0, "errors": 0, "blocked_reason": "Scoring paused: Harness usage limit reached"}), \
                patch.object(worker, "apply_stage") as apply_stage, \
                patch("app.mailbox.run"):
            worker.one_pass(self.conn)
        self.assertIn("usage limit", db.queue(self.conn)["status_reason"])
        self.assertEqual(db.get_job(self.conn, "greenhouse:1")["status"], "pending")
        apply_stage.assert_not_called()


if __name__ == "__main__":
    unittest.main()
