import unittest
from unittest.mock import patch

from app import applier, ats, db


class ClosedBeforeSubmitTest(unittest.TestCase):
    def test_closed_posting_expires_without_attempt(self):
        conn = db.connect(":memory:")
        try:
            conn.execute(
                "INSERT INTO jobs (id, ats, url, company, title, status) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                ("greenhouse:1", "greenhouse", "https://example.com/?gh_jid=1",
                 "Example", "Example Role", "approved"),
            )
            conn.commit()
            job = db.get_job(conn, "greenhouse:1")
            with patch.object(ats, "read", side_effect=ats.Closed("closed")):
                result = applier.apply_job(conn, job, {}, page=None, dry_run=False)
            updated = db.get_job(conn, job["id"])
            self.assertEqual(result, "expired")
            self.assertEqual(updated["status"], "expired")
            self.assertEqual(updated["application_attempts"], 0)
            self.assertIsNone(conn.execute(
                "SELECT 1 FROM submissions WHERE job_id=?", (job["id"],)).fetchone())
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
