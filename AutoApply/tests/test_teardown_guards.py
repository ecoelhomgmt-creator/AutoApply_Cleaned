import os
import unittest
from unittest.mock import patch

from app import applier, db, materials, planner
from app.ats.base import Field, FormSchema


def add_job(conn, jid, status="approved", reason=None, fit=80):
    conn.execute("INSERT INTO jobs (id, ats, url, company, title, location, status, status_reason, fit_score) "
                 "VALUES (?, 'lever', 'https://jobs.lever.co/x/1', 'Acme', 'Account Manager', 'Remote', ?, ?, ?)",
                 (jid, status, reason, fit))
    conn.commit()


class MaterialsCheckTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        add_job(self.conn, "lever:1")
        self.job = db.get_job(self.conn, "lever:1")
        self.tailored = {"resume_path": os.path.join(materials.OUT_DIR, "acme", "r.pdf")}
        self.conn.execute("INSERT INTO submissions (job_id, resume_path, prepared_at) VALUES (?,?,?)",
                          ("lever:1", self.tailored["resume_path"], db.now()))

    def tearDown(self):
        self.conn.close()

    def prof(self, mode):
        return {"preferences": {"check_materials": mode}}

    def test_off_never_holds(self):
        self.assertIsNone(applier._hold_for_check(self.conn, self.job, self.prof("off"), self.tailored))

    def test_tailored_holds_only_rewritten_resume(self):
        plain = {"resume_path": os.path.join(db.HOME, "resume", "mine.pdf")}
        self.assertIsNone(applier._hold_for_check(self.conn, self.job, self.prof("tailored"), plain))
        self.assertEqual(applier._hold_for_check(self.conn, self.job, self.prof("tailored"), self.tailored),
                         "approved")
        self.assertEqual(db.get_job(self.conn, "lever:1")["status_reason"], db.CHECK_MATERIALS)
        # Held jobs are skipped by the claim, so nothing is sent.
        self.assertFalse(db.claim_application(self.conn, "lever:1", dry_run=False))

    def test_ok_releases_until_rebuilt(self):
        self.conn.execute("UPDATE submissions SET materials_checked_at=? WHERE job_id='lever:1'",
                          ("9999-01-01T00:00:00",))
        self.assertIsNone(applier._hold_for_check(self.conn, self.job, self.prof("always"), self.tailored))
        self.conn.execute("UPDATE submissions SET materials_checked_at='2000-01-01T00:00:00'")
        self.assertEqual(applier._hold_for_check(self.conn, self.job, self.prof("always"), self.tailored),
                         "approved")


class RegateTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        add_job(self.conn, "lever:auto", reason="auto mode, fit 60", fit=60)
        add_job(self.conn, "lever:high", reason="fit 90 >= auto-approve 75", fit=90)
        add_job(self.conn, "lever:mine", reason="approved by you", fit=50)
        self.conn.execute("UPDATE jobs SET approved_by='you' WHERE id='lever:mine'")
        add_job(self.conn, "lever:sending", status="applying", reason="submitting", fit=40)

    def tearDown(self):
        self.conn.close()

    def status(self, jid):
        return db.get_job(self.conn, jid)["status"]

    def test_review_mode_pulls_back_auto_approvals(self):
        db.update_queue(self.conn, apply_mode="hitl")
        self.assertEqual(db.regate_auto_approved(self.conn), 2)
        self.assertEqual(self.status("lever:auto"), "waiting_for_approval")
        self.assertEqual(self.status("lever:high"), "waiting_for_approval")
        self.assertEqual(self.status("lever:mine"), "approved")
        self.assertEqual(self.status("lever:sending"), "applying")

    def test_hybrid_keeps_those_above_threshold(self):
        db.update_queue(self.conn, apply_mode="hybrid", auto_approve_min_fit_score=75)
        self.assertEqual(db.regate_auto_approved(self.conn), 1)
        self.assertEqual(self.status("lever:auto"), "waiting_for_approval")
        self.assertEqual(self.status("lever:high"), "approved")

    def test_your_approval_survives_a_cleared_activity_log(self):
        self.conn.execute("DELETE FROM events")
        db.update_queue(self.conn, apply_mode="hitl")
        db.regate_auto_approved(self.conn)
        self.assertEqual(self.status("lever:mine"), "approved")

    def test_approving_an_auto_job_marks_it_yours(self):
        db.set_status(self.conn, "lever:auto", "waiting_for_approval")
        self.assertTrue(db.set_status_if(self.conn, "lever:auto", "approved", "approved by you",
                                         by="you", expected=("waiting_for_approval",)))
        db.update_queue(self.conn, apply_mode="hitl")
        db.regate_auto_approved(self.conn)
        self.assertEqual(self.status("lever:auto"), "approved")


class HourlyCapTest(unittest.TestCase):
    def test_claim_refused_at_cap(self):
        conn = db.connect(":memory:")
        db.update_queue(conn, dry_run=0, daily_job_limit=50)
        add_job(conn, "lever:sent")
        db.set_status(conn, "lever:sent", "applied", "ok")
        add_job(conn, "lever:next")
        self.assertFalse(db.claim_application(conn, "lever:next", dry_run=False, hourly_cap=1))
        self.assertTrue(db.claim_application(conn, "lever:next", dry_run=False, hourly_cap=2))
        conn.close()


class PlaceholderTest(unittest.TestCase):
    def test_flags_template_filler(self):
        for bad in ("I admire [Company]'s mission.", "Lorem ipsum dolor", "Start date TBD", "{{name}}"):
            self.assertTrue(planner.has_placeholder(bad), bad)
        for ok in ("N/A", "I led a team of 6 at Demo Services.", ["Yes"]):
            self.assertFalse(planner.has_placeholder(ok), ok)

    def test_model_placeholder_parks_required_field(self):
        f = Field(id="why", label="Why do you want to work here?", type="textarea", required=True)
        s = FormSchema(ats="lever", url="u", apply_url="u", live=True, fields=[f])
        pl = planner.plan(s, {"preferences": {}}, {}, {}, job={"company": "Acme"},
                          model=lambda *a: {"why": {"answer": "I love [Company].", "reason": ""}})
        self.assertEqual([m.id for m in pl.missing], ["why"])


class SalaryAskTest(unittest.TestCase):
    """Fixed salary asks; sized asks are covered in test_comp."""
    def rule(self, label, job):
        p = {"preferences": {"salary_min": 85000, "salary_ask": 100000, "salary_ask_mode": "fixed"}}
        return planner._rule(Field(id="s", label=label, type="text"), p, job)

    def test_asks_posted_top_when_under_ask(self):
        self.assertEqual(self.rule("Desired salary", {"salary_max_k": 92}), "92000")

    def test_keeps_ask_when_range_reaches_it_or_unknown(self):
        self.assertEqual(self.rule("Desired salary", {"salary_max_k": 120}), "100000")
        self.assertEqual(self.rule("Desired salary", {}), "100000")

    def test_in_line_uses_minimum(self):
        self.assertIs(self.rule("The salary range is $80-$90K. Is that in line with your expectations?", {}), True)
        self.assertIsNone(self.rule("The salary range is $70-$80K. Is that in line with your expectations?", {}))


if __name__ == "__main__":
    unittest.main()
