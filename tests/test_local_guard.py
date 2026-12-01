import os
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import db, executor, profile
import server

PAGE = {"X-AutoApply": "1", "Origin": "http://127.0.0.1:8765"}


class LocalPageGuardTest(unittest.TestCase):
    def setUp(self):
        fixture = patch.object(profile, "load", return_value={"preferences": {}})
        fixture.start()
        self.addCleanup(fixture.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(db, "DB_PATH", os.path.join(self.temp.name, "t.db"))
        self.db_patch.start()
        conn = db.connect()
        conn.execute("INSERT INTO jobs (id, ats, url, company, title, status) "
                     "VALUES ('lever:1', 'lever', 'https://x', 'Acme', 'Role', 'waiting_for_approval')")
        conn.commit()
        conn.close()
        self.client = TestClient(server.app, base_url="http://127.0.0.1:8765")

    def tearDown(self):
        self.client.close()
        self.db_patch.stop()
        self.temp.cleanup()

    def status(self):
        conn = db.connect()
        try:
            return db.get_job(conn, "lever:1")["status"]
        finally:
            conn.close()

    def test_cross_site_post_cannot_approve(self):
        # What a plain <form method=post> on another site sends.
        r = self.client.post("/api/jobs/lever:1/approve", headers={"Origin": "https://evil.example"})
        self.assertEqual(r.status_code, 403)
        r = self.client.post("/api/jobs/lever:1/approve")
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self.status(), "waiting_for_approval")

    def test_header_from_foreign_origin_refused(self):
        r = self.client.post("/api/jobs/lever:1/approve",
                             headers={"X-AutoApply": "1", "Origin": "https://evil.example"})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self.status(), "waiting_for_approval")

    def test_page_request_allowed(self):
        r = self.client.post("/api/jobs/lever:1/approve", headers=PAGE)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.status(), "approved")

    def test_other_writes_guarded(self):
        for path in ("/api/run-now", "/api/emails/read", "/api/jobs/lever:1/mark-applied",
                     "/api/jobs/lever:1/materials/ok", "/api/jobs/lever:1/retry"):
            with self.subTest(path=path):
                self.assertEqual(self.client.post(path).status_code, 403)

    def test_rebound_host_refused_even_for_reads(self):
        r = self.client.get("/api/queue", headers={"Host": "evil.example:8765"})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self.client.get("/api/queue").status_code, 200)
        r = self.client.get("/api/queue", headers={"Host": "localhost:8765"})
        self.assertEqual(r.status_code, 200)


class ToastTest(unittest.TestCase):
    def test_scraped_text_never_enters_the_script(self):
        title = "Macy\u2019s'; Remove-Item -Recurse C:\\ ; '"
        message = "Account Manager <b>&</b> $(calc)"
        with patch("subprocess.Popen") as popen:
            executor.notify(title, message)
        args, kw = popen.call_args
        script = args[0][args[0].index("-Command") + 1]
        self.assertEqual(script, executor.TOAST_SCRIPT)
        self.assertNotIn("Remove-Item", script)
        self.assertEqual(kw["env"]["AUTOAPPLY_TOAST_TITLE"], title)
        self.assertEqual(kw["env"]["AUTOAPPLY_TOAST_MESSAGE"], message)


if __name__ == "__main__":
    unittest.main()
