import datetime as dt
import unittest
from unittest.mock import MagicMock, patch

from app import applier, db, executor, llm, workday_flow
from app.ats.base import Field, FormSchema, Option
from app.planner import Plan
import worker


class PipelineGuardsTest(unittest.TestCase):
    def test_ashby_location_must_select_a_real_suggestion(self):
        from app.planner import Answer
        answer=Answer('country','Country','location','location','United States','profile',True)
        with patch.object(executor,'_type'), patch.object(executor,'_pick_from_listbox',return_value=False):
            with self.assertRaisesRegex(RuntimeError,'no location suggestion'):
                executor._fill_ashby(MagicMock(),answer)

    def setUp(self):
        backup = patch.object(db, "backup", return_value=None)
        backup.start()
        self.addCleanup(backup.stop)
        self.conn = db.connect(":memory:")
        db.update_queue(self.conn, dry_run=0)
        self.add("lever:1")

    def tearDown(self):
        self.conn.close()

    def add(self, jid):
        self.conn.execute("INSERT INTO jobs (id, ats, url, company, title, status) "
                          "VALUES (?, 'lever', 'https://example.test/job', 'Example', 'Role', 'approved')", (jid,))
        self.conn.execute("INSERT INTO submissions (job_id) VALUES (?)", (jid,))
        self.conn.commit()

    def test_stale_approval_cannot_replace_rejection(self):
        old = db.get_job(self.conn, "lever:1")
        db.set_status(self.conn, "lever:1", "rejected")
        with patch.object(applier, "schema_for") as read:
            self.assertEqual(applier.apply_job(self.conn, old, {}, None), "rejected")
        read.assert_not_called()
        self.assertFalse(db.set_status_if(self.conn, "lever:1", "approved", expected=("pending",)))

    def test_claim_checks_live_pause_rehearsal_and_capacity(self):
        db.update_queue(self.conn, status="paused")
        self.assertFalse(db.claim_application(self.conn, "lever:1", dry_run=False))
        db.update_queue(self.conn, status="active", dry_run=1)
        self.assertFalse(db.claim_application(self.conn, "lever:1", dry_run=False))
        db.update_queue(self.conn, dry_run=0, daily_job_limit=1)
        self.assertTrue(db.claim_application(self.conn, "lever:1", dry_run=False))
        self.assertFalse(db.claim_application(self.conn, "lever:1", dry_run=False))
        self.add("lever:2")
        self.assertFalse(db.claim_application(self.conn, "lever:2", dry_run=False))
        self.assertEqual(db.get_job(self.conn, "lever:1")["application_attempts"], 1)
        self.assertEqual(db.get_job(self.conn, "lever:2")["application_attempts"], 0)

    def test_recovery_keeps_uncertain_submission_locked(self):
        self.assertTrue(db.claim_application(self.conn, "lever:1", dry_run=False))
        db.recover_interrupted(self.conn)
        sub = dict(self.conn.execute("SELECT * FROM submissions WHERE job_id='lever:1'").fetchone())
        self.assertEqual((sub["locked"], sub["outcome"]), (1, "unconfirmed"))

    def test_confirmation_preserves_original_application_date(self):
        original = (dt.datetime.now() - dt.timedelta(days=2)).isoformat(timespec="seconds")
        self.conn.execute("UPDATE jobs SET status='unconfirmed', applied_at=? WHERE id='lever:1'", (original,))
        self.conn.commit()
        db.set_status(self.conn, "lever:1", "applied")
        self.assertEqual(db.get_job(self.conn, "lever:1")["applied_at"], original)
        self.assertEqual(db.applied_today(self.conn), 0)

    def test_manual_application_counts_against_daily_limit(self):
        db.set_status(self.conn, "lever:1", "applied_manually")
        self.assertEqual(db.applied_today(self.conn), 1)

    def test_pause_during_discovery_is_preserved_and_stops_later_stages(self):
        def discovery(*args, **kwargs):
            db.update_queue(self.conn, status="paused")
            return dict(boards=0, boards_failed=0, hits_initial=0, passed_filter=0,
                        jobs_added=0, index_found=0, index_unsupported=0)
        with patch.object(worker.profile, "load", return_value={}), \
                patch.object(worker.discover, "run", side_effect=discovery), \
                patch.object(worker.match, "run") as score, \
                patch.object(worker, "apply_stage") as apply, patch("app.mailbox.run") as mailbox:
            worker.one_pass(self.conn)
        self.assertEqual(db.queue(self.conn)["status"], "paused")
        score.assert_not_called()
        apply.assert_not_called()
        mailbox.assert_not_called()

    def test_reduced_limit_stops_next_application_in_batch(self):
        self.add("lever:2")
        def applied(conn, job, *args, **kwargs):
            db.set_status(conn, job["id"], "applied")
            db.update_queue(conn, daily_job_limit=1)
            return "applied"
        with patch.object(llm, "unavailable_reason", return_value=None), \
                patch("playwright.sync_api.sync_playwright"), \
                patch.object(applier, "apply_job", side_effect=applied) as apply, \
                patch.object(worker.random, "randint", return_value=0):
            self.assertEqual(worker.apply_stage(self.conn, {"preferences": {"browser": "local"}}, log=lambda _: None), 1)
        self.assertEqual(apply.call_count, 1)

    def test_pause_after_planning_prevents_browser_execution(self):
        schema = FormSchema(ats="lever", url="u", apply_url="u", live=True)
        def plan(*args, **kwargs):
            db.update_queue(self.conn, status="paused")
            return Plan()
        with patch.object(applier.discover, "prefilter", return_value=(True, "")), \
                patch.object(applier, "schema_for", return_value=schema), \
                patch.object(llm, "unavailable_reason", return_value=None), \
                patch.object(llm, "available", return_value=False), \
                patch.object(applier, "ensure_materials", return_value={}), \
                patch.object(applier.planner, "plan", side_effect=plan), \
                patch.object(executor, "run") as run:
            applier.apply_job(self.conn, db.get_job(self.conn, "lever:1"), {}, None, dry_run=False)
        run.assert_not_called()
        self.assertEqual(db.get_job(self.conn, "lever:1")["application_attempts"], 0)

    def test_your_approval_is_not_undone_by_search_filters(self):
        """Preserve explicit approval across the apply-time filter."""
        self.conn.execute("UPDATE jobs SET approved_by='you' WHERE id='lever:1'")
        self.conn.commit()
        schema = FormSchema(ats="lever", url="u", apply_url="u", live=True)
        with patch.object(applier.discover, "prefilter", return_value=(False, "title contains excluded term 'lead'")),                 patch.object(applier, "schema_for", side_effect=applier.ats.Closed("gone")) as read:
            status = applier.apply_job(self.conn, db.get_job(self.conn, "lever:1"), {}, None, dry_run=False)
        read.assert_called_once()
        self.assertEqual(status, "expired")

    def test_executor_guard_runs_after_fill_before_click(self):
        page = MagicMock()
        schema = FormSchema(ats="lever", url="u", apply_url="u", live=True)
        with patch.object(executor, "_open"), \
                patch.dict(executor.SUBMIT, {"lever": ["button"]}):
            result = executor.run(page, schema, Plan(), dry_run=False, before_submit=lambda: "queue paused")
        self.assertEqual(result.outcome, "cancelled")
        page.locator.return_value.first.click.assert_not_called()

    def test_workday_guard_stops_review_submit(self):
        page = MagicMock()
        schema = FormSchema(ats="workday", url="u", apply_url="u", live=True,
                            meta={"posting_url": "https://example.test/job"})
        ctx = workday_flow.Context(self.conn, {}, lambda _: Plan(), "resume.pdf", dry_run=False,
                                   before_submit=lambda: "queue paused")
        with patch.object(workday_flow, "_state", return_value="applyFlowReviewPage"):
            result = workday_flow.run(page, schema, ctx)
        self.assertEqual(result.outcome, "cancelled")
        page.locator.return_value.first.click.assert_not_called()

    def test_workday_model_outage_restores_approval(self):
        schema = FormSchema(ats="workday", url="u", apply_url="u", live=True,
                            meta={"posting_url": "https://example.test/job"})
        with patch.object(applier.discover, "prefilter", return_value=(True, "")), \
                patch.object(applier, "schema_for", return_value=schema), \
                patch.object(llm, "unavailable_reason", return_value=None), \
                patch.object(llm, "available", return_value=False), \
                patch.object(applier, "ensure_materials", return_value={"resume_path": "resume.pdf"}), \
                patch.object(workday_flow, "_state", return_value="applyFlowMyInfoPage"), \
                patch.object(workday_flow, "fill_page", side_effect=llm.LLMUnavailable("usage limit")):
            result = applier.apply_job(self.conn, db.get_job(self.conn, "lever:1"), {}, MagicMock(), dry_run=False)
        self.assertEqual(result, "model_unavailable")
        self.assertEqual(db.get_job(self.conn, "lever:1")["status"], "approved")
        self.assertEqual(self.conn.execute("SELECT locked FROM submissions").fetchone()[0], 0)

    def test_required_question_reopens_when_previous_answer_no_longer_works(self):
        field = Field(id="q", label="Choose an option", type="select", required=True,
                      options=[Option(value="new", label="New choice")])
        applier.record_questions(self.conn, "lever:1", [field])
        self.conn.execute("UPDATE additional_questions SET status='answered', answered_at=?", (db.now(),))
        self.conn.commit()
        applier.record_questions(self.conn, "lever:1", [field])
        question = db.row(self.conn.execute("SELECT * FROM additional_questions").fetchone())
        self.assertEqual(question["status"], "open")
        self.assertIsNone(question["answered_at"])


if __name__ == "__main__":
    unittest.main()
