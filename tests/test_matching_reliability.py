import unittest
from unittest.mock import patch

from app import db, discover, llm, match, planner
from app.ats.base import Field, FormSchema, Option


class MatchingReliabilityTest(unittest.TestCase):
    def test_excluded_remote_does_not_pass_nearby_commute(self):
        job = {"title": "Account Manager", "company": "Example",
               "location": "Boulder, CO (Remote)", "remote_type": "remote"}
        profile = {"preferences": {"work_type": ["hybrid", "onsite"],
                                   "commute_origin_zip": "80301", "search_radius_miles": 50}}
        self.assertEqual(discover.prefilter(job, profile), (False, "remote work excluded"))

    def test_home_office_and_remote_title_count_as_remote(self):
        profile = {"preferences": {"work_type": ["remote"], "commute_origin_zip": "80301",
                                   "search_radius_miles": 50, "territory_roles_in_radius": True}}
        national = {"title": "Sales Consultant (Remote, USA)", "company": "Example Systems",
                    "location": "New York-Home Office"}
        self.assertEqual(discover.prefilter(national, profile), (True, "remote"))
        office_only = {"title": "Sales Consultant", "company": "X", "location": "Chicago, IL"}
        self.assertFalse(discover.prefilter(office_only, profile)[0])

    def test_hybrid_location_overrides_remote_index_label(self):
        job = {"title": "Account Manager", "company": "Example",
               "location": "Denver, CO (Hybrid)", "remote_type": "fully_remote"}
        self.assertFalse(discover.prefilter(job, {"preferences": {"work_type": ["remote"]}})[0])

    def test_boolean_options_are_unique_and_respect_negation(self):
        field = Field("q", "Question", "select", options=[
            Option("I am not authorized", "no"), Option("I am authorized", "yes")])
        self.assertEqual(planner.pick_option(field, True), "I am authorized")
        self.assertEqual(planner.pick_option(field, False), "I am not authorized")
        field.options = [Option("Yes, now", "now"), Option("Yes, later", "later")]
        self.assertIsNone(planner.pick_option(field, True))

    def test_multiselect_does_not_silently_drop_unmatched_answers(self):
        field = Field("q", "Languages", "multiselect", options=[Option("English", "en")])
        self.assertIsNone(planner.pick_option(field, ["English", "Spanish"]))
        self.assertIsNone(planner.pick_option(field, ""))

    def test_missing_required_resume_blocks_plan(self):
        schema = FormSchema("ashby", "", "", True, fields=[
            Field("resume", "Resume", "file", required=True, kind="resume")])
        result = planner.plan(schema, {}, {}, {})
        self.assertFalse(result.complete)
        self.assertEqual([field.id for field in result.missing], ["resume"])

    def _run_match(self, callback, profile=None):
        conn = db.connect(":memory:")
        self.addCleanup(conn.close)
        discover._insert(conn, {"id": "ashby:test", "ats": "ashby", "url": "https://example.com",
                               "company": "Example", "title": "Account Manager", "location": "Remote"},
                         source="test", why="test")
        conn.commit()
        scored = {"fit_score": 90, "key_matches": [], "key_gaps": [], "reasons": "Match",
                  "seniority": "mid", "requirements_summary": "", "skills": [],
                  "visa_sponsorship": "unknown", "work_arrangement": "remote"}

        def finish(*_):
            callback(conn, scored)
            return scored

        with patch.object(llm, "unavailable_reason", return_value=None), \
                patch.object(match, "score", side_effect=finish):
            tally = match.run(conn, profile or {}, log=lambda _: None)
        return conn, db.get_job(conn, "ashby:test"), tally

    def test_rejection_during_scoring_wins(self):
        _, job, tally = self._run_match(lambda conn, _: db.set_status(conn, "ashby:test", "rejected", "User declined"))
        self.assertEqual(job["status"], "rejected")
        self.assertEqual(job["status_reason"], "User declined")
        self.assertIsNone(job["fit_score"])
        self.assertEqual(tally["scored"], 0)

    def test_current_apply_mode_is_used_after_scoring(self):
        _, job, _ = self._run_match(lambda conn, _: db.update_queue(conn, apply_mode="hitl"))
        self.assertEqual(job["status"], "waiting_for_approval")

    def test_pause_during_scoring_leaves_job_pending(self):
        _, job, _ = self._run_match(lambda conn, _: db.update_queue(conn, status="paused"))
        self.assertEqual(job["status"], "pending")

    def test_changed_profile_discards_stale_score(self):
        with patch.object(match.profiles, "signature", side_effect=[(1, 1), (1, 1), (2, 1)]):
            _, job, tally = self._run_match(lambda *_: None)
        self.assertEqual(job["status"], "pending")
        self.assertIn("Profile changed", tally["blocked_reason"])

    def test_scored_work_arrangement_is_checked_again(self):
        _, job, _ = self._run_match(lambda _, result: result.update(work_arrangement="hybrid"),
                                   {"preferences": {"work_type": ["remote"]}})
        self.assertEqual(job["status"], "rejected")
        self.assertEqual(job["status_reason"], "hybrid work excluded")


if __name__ == "__main__":
    unittest.main()
