import unittest
from unittest.mock import patch

from app import applier, db, llm, workday_memory
from app.ats.base import Field, FormSchema, Option
from app.planner import Answer, Plan

HOST = "example.wd5.myworkdayjobs.com"
SPONSOR = Field(id="aa7", label="Will you require sponsorship?", type="select",
                options=[Option("Yes", "Yes"), Option("No", "No")], required=True)
WHY = Field(id="aa8", label="Why Example Systems?", type="textarea", required=True)


def schema(*fields):
    return FormSchema(ats="workday", url="u", apply_url="u", live=True, title="Role",
                      company="Example Systems", fields=list(fields))


class MemoryTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.asked = []

    def tearDown(self):
        self.conn.close()

    def plan_page(self, s):
        self.asked.append([f.label for f in s.fields])
        return Plan(answers=[Answer(f.id, f.label, f.type, "custom", "No" if f.type == "select" else "Because",
                                    "model", f.required) for f in s.fields])

    def test_second_application_answers_known_questions_before_the_browser(self):
        first = workday_memory.planner(self.conn, HOST, {}, self.plan_page)
        first(schema(SPONSOR, WHY))
        self.assertEqual(self.asked, [["Will you require sponsorship?", "Why Example Systems?"]])

        self.asked.clear()
        pre = workday_memory.preplan(self.conn, HOST, schema(), self.plan_page)
        self.assertEqual(len(pre), 2)                      # one call, before any browser
        live = workday_memory.planner(self.conn, HOST, pre, self.plan_page)
        new_ids = [Field(**{**SPONSOR.__dict__, "id": "aa31"}), Field(**{**WHY.__dict__, "id": "aa32"})]
        pl = live(schema(*new_ids))
        self.assertEqual(len(self.asked), 1)               # nothing asked live
        self.assertEqual({a.question_id: a.value for a in pl.answers}, {"aa31": "No", "aa32": "Because"})

    def test_changed_choices_count_as_a_new_question(self):
        workday_memory.remember(self.conn, HOST, [SPONSOR])
        changed = Field(id="x", label=SPONSOR.label, type="select", options=[Option("Yes", "Yes")])
        self.assertNotEqual(workday_memory.key(changed), workday_memory.key(SPONSOR))

    def test_other_sites_are_separate(self):
        workday_memory.remember(self.conn, HOST, [SPONSOR])
        self.assertEqual(workday_memory.known(self.conn, "other.wd1.myworkdayjobs.com"), [])


class HoldTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.conn.execute("INSERT INTO jobs (id, ats, url, company, title, status) "
                          "VALUES ('lever:1', 'lever', 'u', 'Co', 'Role', 'approved')")
        self.conn.commit()

    def tearDown(self):
        self.conn.close()

    def test_any_status_change_clears_the_hold(self):
        db.set_status(self.conn, "lever:1", "approved", "dry run ok: fine", hold="rehearsed")
        job = db.get_job(self.conn, "lever:1")
        self.assertTrue(db.held(job, dry_run=True))
        self.assertFalse(db.held(job, dry_run=False))      # a rehearsal goes for real once dry run is off
        db.set_status(self.conn, "lever:1", "approved", "retry requested")
        self.assertIsNone(db.get_job(self.conn, "lever:1")["hold"])

    def test_hold_only_on_approved_jobs(self):
        with self.assertRaises(ValueError):
            db.set_status(self.conn, "lever:1", "failed", "x", hold="you")

    def test_prepare_ahead_skips_held_jobs_and_tailors_free_ones(self):
        with patch.object(llm, "unavailable_reason", return_value=None), \
                patch.object(applier, "ensure_materials") as mats:
            db.set_status(self.conn, "lever:1", "approved", "waiting on 1 question(s)", hold="questions")
            self.assertFalse(applier.prepare_ahead(self.conn, {"id": "lever:1"}, {}))
            db.set_status(self.conn, "lever:1", "approved", "approved by you")
            self.assertTrue(applier.prepare_ahead(self.conn, {"id": "lever:1"}, {}))
        mats.assert_called_once()


if __name__ == "__main__":
    unittest.main()
