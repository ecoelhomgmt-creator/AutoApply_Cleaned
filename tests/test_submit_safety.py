import unittest
from unittest.mock import MagicMock, patch

from app import applier, db, executor, mailbox
from app.ats.base import FormSchema
from app.planner import Plan


def add_job(conn, jid="lever:1", company="Example", status="approved", reason=None):
    conn.execute("INSERT INTO jobs (id, ats, url, company, title, location, status, status_reason) "
                 "VALUES (?, 'lever', 'https://jobs.lever.co/x/1', ?, 'Account Manager', 'Remote', ?, ?)",
                 (jid, company, status, reason))
    conn.commit()


class SubmitSafetyTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")

    def tearDown(self):
        self.conn.close()

    def _run_submit(self, page):
        schema = FormSchema(ats="lever", url="u", apply_url="u", live=True)
        with patch.object(executor, "_open"), \
                patch.dict(executor.SUBMIT, {"lever": ["button"]}):
            return executor.run(page, schema, Plan(), dry_run=False)

    def test_error_after_click_is_unconfirmed_not_failed(self):
        page = MagicMock()
        page.locator.return_value.count.return_value = 1
        page.inner_text.side_effect = TimeoutError("page closed")
        self.assertEqual(self._run_submit(page).outcome, "unconfirmed")

    def test_no_submit_button_is_still_failed(self):
        page = MagicMock()
        page.locator.return_value.count.return_value = 0
        self.assertEqual(self._run_submit(page).outcome, "failed")

    def test_interrupted_real_submit_becomes_unconfirmed(self):
        add_job(self.conn, "lever:real", status="applying", reason="submitting")
        add_job(self.conn, "lever:rehearsal", status="applying", reason="dry run")
        self.assertEqual(db.recover_interrupted(self.conn), 2)
        self.assertEqual(db.get_job(self.conn, "lever:real")["status"], "unconfirmed")
        self.assertEqual(db.get_job(self.conn, "lever:rehearsal")["status"], "approved")

    def test_unconfirmed_counts_toward_daily_limit(self):
        add_job(self.conn)
        db.set_status(self.conn, "lever:1", "unconfirmed", "x")
        self.assertEqual(db.applied_today(self.conn), 1)

    def test_company_cap_stops_extra_applications(self):
        for i in range(2):
            add_job(self.conn, f"lever:sent{i}", company="Acme")
            db.set_status(self.conn, f"lever:sent{i}", "applied", "ok")
        add_job(self.conn, "lever:next", company="acme")
        job = db.get_job(self.conn, "lever:next")
        prof = {"preferences": {"max_applications_per_company": 2}}
        with patch.object(applier.discover, "prefilter", return_value=(True, "")), \
                patch.object(applier, "schema_for") as read:
            self.assertEqual(applier.apply_job(self.conn, job, prof, page=None, dry_run=False), "rejected")
            read.assert_not_called()
        self.assertIn("already 2", db.get_job(self.conn, "lever:next")["status_reason"])

    def test_confirmation_email_settles_unconfirmed(self):
        add_job(self.conn, company="Example Systems")
        db.set_status(self.conn, "lever:1", "unconfirmed", "x")
        mail = {"msg_id": "<m1>", "from_addr": "no-reply@hire.lever.co", "from_name": "Example Systems",
                "subject": "Thank you for applying to Example Systems", "body": "We received your application.",
                "date": db.now()}
        with patch.object(mailbox, "fetch", return_value=[mail]), \
                patch.object(mailbox.profile, "load", return_value={"contact": {"email": "alex@example.com"}}):
            mailbox.run(self.conn, log=lambda _: None)
        self.assertEqual(db.get_job(self.conn, "lever:1")["status"], "applied")


if __name__ == "__main__":
    unittest.main()
