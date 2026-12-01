import unittest
from unittest.mock import MagicMock, patch

from app import applier, db, executor, llm
import server
import worker


class ParkedJobTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        db.update_queue(self.conn, dry_run=0)
        self.conn.execute("INSERT INTO jobs (id, ats, url, company, title, status) "
                          "VALUES ('lever:1', 'lever', 'https://example.test/job', 'Example Labs', 'AM', 'approved')")
        self.conn.execute("INSERT INTO submissions (job_id) VALUES ('lever:1')")
        self.conn.commit()
        self.job = db.get_job(self.conn, "lever:1")

    def tearDown(self):
        self.conn.close()

    def park(self, detail="the employer emailed you a security code to finish submitting", hold="bot_check"):
        return applier._park_for_you(self.conn, self.job, executor.Result("handed_off", detail, hold=hold))

    def test_code_hand_off_records_the_person_step(self):
        self.assertEqual(self.park(), "approved")
        self.assertIn("security code", applier.person_step(self.conn, "lever:1"))

    def test_other_person_steps_do_not_block_reruns(self):
        self.park("the site's legal notice needs your acceptance", hold="you")
        self.assertIsNone(applier.person_step(self.conn, "lever:1"))

    def test_requeued_code_job_is_never_opened_again(self):
        self.park()
        db.set_status(self.conn, "lever:1", "approved", "questions answered - ready to retry")
        with patch.object(applier, "schema_for") as read:
            self.assertEqual(applier.apply_job(self.conn, db.get_job(self.conn, "lever:1"), {}, None,
                                               dry_run=False), "approved")
        read.assert_not_called()
        self.assertTrue(db.get_job(self.conn, "lever:1")["status_reason"].startswith("waiting on you"))

    def test_answered_question_leaves_a_code_job_waiting(self):
        self.park()
        self.conn.execute("INSERT INTO additional_questions (id, question_key, question_text, field_type, "
                          "job_ids, created_at) VALUES (1, 'k', 'Q', 'text', '[\"lever:1\"]', ?)", (db.now(),))
        self.conn.commit()
        with patch.object(server, "conn", self.conn):
            server.answer_question(1, server.QAnswer(answer="yes"))
        self.assertTrue(db.get_job(self.conn, "lever:1")["status_reason"].startswith("waiting on you"))

    def test_retry_clears_the_person_step(self):
        self.park()
        with patch.object(server, "conn", self.conn):
            server.retry("lever:1")
        self.assertIsNone(applier.person_step(self.conn, "lever:1"))
        self.assertEqual(db.get_job(self.conn, "lever:1")["status_reason"], "retry requested")

    def test_retry_requeues_a_workday_terms_hand_off(self):
        self.park("the site's legal notice needs your acceptance", hold="you")
        with patch.object(server, "conn", self.conn):
            server.retry("lever:1")
        self.assertEqual(db.get_job(self.conn, "lever:1")["status_reason"], "retry requested")


class BrowserTabsTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        db.update_queue(self.conn, dry_run=0)
        for jid in ("lever:1", "lever:2"):
            self.conn.execute("INSERT INTO jobs (id, ats, url, company, title, status) "
                              "VALUES (?, 'lever', 'u', 'Co', 'Role', 'approved')", (jid,))
            self.conn.execute("INSERT INTO submissions (job_id) VALUES (?)", (jid,))
        self.conn.commit()

    def tearDown(self):
        self.conn.close()

    def browser(self):
        b = worker.Browser()
        b.ctx, b.pw = MagicMock(), MagicMock()
        tabs = [MagicMock(name="tab0")]
        tabs[0].is_closed.return_value = False
        b.ctx.pages = tabs

        def new_page():
            tab = MagicMock(name=f"tab{len(tabs)}")
            tab.is_closed.return_value = False
            tabs.append(tab)
            return tab
        b.ctx.new_page.side_effect = new_page
        return b

    def test_parked_tab_is_kept_and_next_job_gets_a_fresh_one(self):
        b, pages = self.browser(), []

        def apply(conn, job, prof, page, dry_run):
            page = page.get()
            pages.append(page)
            if job["id"] == "lever:1":
                conn.execute("UPDATE submissions SET person_step='security code emailed' WHERE job_id='lever:1'")
                db.set_status(conn, "lever:1", "approved", "waiting on you: security code emailed")
            return "approved"
        with patch.object(llm, "unavailable_reason", return_value=None), \
                patch.object(applier, "apply_job", side_effect=apply), \
                patch("app.executor._confirmed", return_value=None):
            worker.apply_stage(self.conn, {}, log=lambda _: None, browser=b)
        self.assertEqual(len(pages), 2)
        self.assertIsNot(pages[0], pages[1])
        self.assertIs(b.parked["lever:1"], pages[0])
        b.ctx.close.assert_not_called()          # Chrome stays up for the parked tab

    def test_confirmation_in_a_parked_tab_records_the_application(self):
        b = self.browser()
        tab = b.ctx.pages[0]
        b.parked["lever:1"] = tab
        self.conn.execute("UPDATE submissions SET person_step='security code emailed' WHERE job_id='lever:1'")
        self.conn.commit()
        with patch("app.executor._confirmed", return_value="Thank you for applying"):
            b.prune(self.conn)
        self.assertEqual(db.get_job(self.conn, "lever:1")["status"], "applied")
        self.assertIsNone(applier.person_step(self.conn, "lever:1"))
        self.assertEqual(b.parked, {})
        tab.close.assert_called_once()

    def test_closed_tab_is_forgotten_and_chrome_closes(self):
        b = self.browser()
        tab = b.ctx.pages[0]
        tab.is_closed.return_value = True
        b.parked["lever:1"] = tab
        ctx = b.ctx
        b.prune(self.conn)
        b.release()
        self.assertEqual(b.parked, {})
        ctx.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()


class CaptchaMissRetryTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        db.update_queue(self.conn, dry_run=0)
        self.conn.execute("INSERT INTO jobs (id, ats, url, company, title, status) "
                          "VALUES ('ashby:1', 'ashby', 'https://example.test/job', 'Example Systems', 'CSM', 'approved')")
        self.conn.execute("INSERT INTO submissions (job_id, outcome, outcome_detail, captcha_miss) VALUES "
                          "('ashby:1', 'handed_off', 'Browserbase could not solve the captcha - not sent', 1)")
        self.conn.commit()

    def test_captcha_miss_does_not_retry_or_open_another_browser(self):
        browser = MagicMock(local=None, parked={})
        with patch.object(applier, "apply_job", return_value="approved") as apply, \
                patch.object(llm, "unavailable_reason", return_value=None):
            worker.apply_stage(self.conn, {}, log=lambda m: None, browser=browser)
        apply.assert_called_once()

    def test_sent_or_other_failures_are_not_retried(self):
        self.conn.execute("UPDATE submissions SET outcome_detail='form rejected submit', captcha_miss=0")
        self.assertFalse(worker._captcha_miss(self.conn, "ashby:1", "failed"))
        self.assertFalse(worker._captcha_miss(self.conn, "ashby:1", "applied"))
