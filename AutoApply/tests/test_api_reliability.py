import json
import os
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from fastapi import HTTPException
from pydantic import ValidationError

from app import accounts, db, profile
import server


class ApiReliabilityTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.connection_patch = patch.object(server, "conn", self.conn)
        self.connection_patch.start()

    def tearDown(self):
        self.connection_patch.stop()
        self.conn.close()

    def job(self, status):
        self.conn.execute("INSERT OR REPLACE INTO jobs (id, ats, url, company, title, status) "
                          "VALUES ('test', 'ashby', 'https://example.com', 'Example', 'Role', ?)",
                          (status,))
        self.conn.commit()

    def test_sent_jobs_cannot_be_rejected_or_marked_manually(self):
        for status in ("applying", "applied", "unconfirmed", "applied_manually"):
            for action in (lambda: server.reject("test", server.Reject(label="Other")),
                           lambda: server.mark_applied("test")):
                with self.subTest(status=status):
                    self.job(status)
                    with self.assertRaises(HTTPException) as caught:
                        action()
                    self.assertEqual(caught.exception.status_code, 409)
                    self.assertEqual(db.get_job(self.conn, "test")["status"], status)

    def test_approval_cannot_overwrite_worker_claim_after_read(self):
        self.job("pending")
        original_read = server._job_or_404

        def claimed_during_read(job_id):
            snapshot = original_read(job_id)
            db.set_status(self.conn, job_id, "applying")
            return snapshot

        with patch.object(server, "_job_or_404", side_effect=claimed_during_read):
            with self.assertRaises(HTTPException):
                server.approve("test")
        self.assertEqual(db.get_job(self.conn, "test")["status"], "applying")

    def test_question_requires_one_valid_answer_for_single_select(self):
        self.conn.execute("INSERT INTO additional_questions (question_key, question_text, field_type, options) "
                          "VALUES ('q', 'Choose one', 'select', ?)",
                          (json.dumps([{"label": "Yes"}, {"label": "No"}]),))
        self.conn.commit()
        for answer in (" ", "Yes,No"):
            with self.subTest(answer=answer), self.assertRaises(HTTPException):
                server.answer_question(1, server.QAnswer(answer=answer))
        self.assertEqual(server.get_library(), [])
        server.answer_question(1, server.QAnswer(answer=" Yes "))
        self.assertEqual(server.get_library()[0]["answer"], "Yes")

    def test_account_reset_requires_password_and_preserves_exact_credential(self):
        host = "example.wd1.myworkdayjobs.com"
        accounts.create(self.conn, host, "workday", "Example", "old@example.com")
        accounts.update(self.conn, host, status="needs_you", note="Reset needed")
        with self.assertRaises(HTTPException):
            server.patch_account(host, server.AccountPatch())
        saved = server.patch_account(host, server.AccountPatch(email="new@example.com"))
        self.assertEqual(saved["status"], "needs_you")
        saved = server.patch_account(host, server.AccountPatch(password=" exact password "))
        self.assertEqual(saved["password"], " exact password ")
        self.assertEqual(saved["status"], "verified")

    def test_invalid_settings_are_not_silently_ignored(self):
        with self.assertRaises(ValidationError):
            server.QueuePatch(daily_job_limt=3)
        with self.assertRaises(HTTPException):
            server.patch_search_preferences(server.SearchPreferencesPatch(allow_account_creation=None))
        with self.assertRaises(HTTPException):
            server.list_jobs(limit=-1)


class RequestConnectionTest(unittest.TestCase):
    def test_requests_get_separate_connections_and_close_them(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "scratch.db")
            connections = []
            connect = db.connect

            def scratch_connection():
                conn = connect(path)
                connections.append(conn)
                return conn

            async def direct_thread_call(function):
                return function()

            def request(_):
                # Drive the dependency without an ASGI event loop or network;
                # its thread-pool connector is exercised synchronously here.
                dependency = server.request_connection()
                with self.assertRaises(StopIteration):
                    dependency.__anext__().send(None)
                try:
                    return server.get_queue()
                finally:
                    with self.assertRaises(StopAsyncIteration):
                        dependency.__anext__().send(None)

            with patch.object(db, "connect", side_effect=scratch_connection), \
                    patch.object(profile, "load", return_value={"preferences": {}}), \
                    patch.object(server, "run_in_threadpool", side_effect=direct_thread_call):
                with ThreadPoolExecutor(max_workers=4) as pool:
                    responses = list(pool.map(request, range(4)))
            self.assertTrue(all(response["dry_run"] == 1 for response in responses))
            self.assertEqual(len({id(c) for c in connections}), 4)
            for conn in connections:
                with self.assertRaises(sqlite3.ProgrammingError):
                    conn.execute("SELECT 1")


class ProfilePersistenceTest(unittest.TestCase):
    def test_comments_and_inline_section_headers_do_not_duplicate_old_values(self):
        source = ("contact: # applicant\n  first_name: Before\n# contact detail\n  last_name: Example\n"
                  "preferences: # search\n  desired_titles: [Old Role]\n# tuning detail\n"
                  "  submit_gap_min_seconds: 90\n  submit_gap_max_seconds: 300\n"
                  "# preserve this education comment\neducation:\n  - school: Example\n")
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "profile.yaml")
            with open(path, "w", encoding="utf-8") as output:
                output.write(source)
            profile.save_preferences({"desired_titles": ["New Role"], "submit_gap_max_seconds": 180}, path)
            profile.save_applicant({"contact": {"first_name": "After"}}, path)
            saved = profile.load(path)
            self.assertEqual(saved["preferences"]["desired_titles"], ["New Role"])
            self.assertEqual(saved["preferences"]["submit_gap_max_seconds"], 180)
            self.assertEqual(saved["contact"]["full_name"], "After Example")
            with open(path, encoding="utf-8") as output:
                self.assertIn("# preserve this education comment\neducation:\n  - school: Example\n", output.read())

    def test_validation_uses_latest_saved_settings_without_partial_write(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "profile.yaml")
            with open(path, "w", encoding="utf-8") as output:
                output.write("preferences:\n  submit_gap_min_seconds: 90\n  submit_gap_max_seconds: 100\n")

            def validate(values):
                if values["submit_gap_min_seconds"] > values["submit_gap_max_seconds"]:
                    raise ValueError("gap reversed")

            before = profile.signature(path)
            with self.assertRaises(ValueError):
                profile.save_preferences({"submit_gap_min_seconds": 200}, path, validate=validate)
            self.assertEqual(profile.signature(path), before)
            self.assertEqual(profile.load(path)["preferences"]["submit_gap_min_seconds"], 90)


if __name__ == "__main__":
    unittest.main()
