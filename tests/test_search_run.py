import json
import os
import unittest
from unittest.mock import patch

from app import db, discover, llm, match


class SearchRunTest(unittest.TestCase):
    def test_unknown_salary_does_not_auto_approve(self):
        conn = db.connect(":memory:")
        try:
            discover._insert(conn, {"id": "ashby:salary-test", "ats": "ashby",
                                    "url": "https://jobs.ashbyhq.com/example/salary-test",
                                    "company": "Example", "title": "Account Manager",
                                    "location": "Remote", "description": "Client-facing role"},
                             source="test", why="test")
            conn.commit()
            scored = {"fit_score": 80, "key_matches": [], "key_gaps": [],
                      "reasons": "Strong match", "seniority": "mid",
                      "requirements_summary": "", "skills": [],
                      "visa_sponsorship": "unknown", "work_arrangement": "remote"}
            with patch.object(match, "score", return_value=scored), \
                    patch.object(llm, "unavailable_reason", return_value=None):
                match.run(conn, {"preferences": {"salary_min": 100000}}, limit=1,
                          log=lambda _: None)
            job = db.get_job(conn, "ashby:salary-test")
            self.assertEqual(job["status"], "waiting_for_approval")
            self.assertIn("salary not published", job["status_reason"])
        finally:
            conn.close()

    def test_known_salary_ceiling_below_floor_is_filtered(self):
        applicant = {"preferences": {"salary_min": 100000,
                                      "desired_titles": ["Implementation Consultant"],
                                      "work_type": ["remote"]}}
        job = {"title": "Implementation Consultant", "company": "Example",
               "location": "Remote, US", "salary_max_k": 75}
        self.assertFalse(discover.prefilter(job, applicant)[0])
        job["salary_max_k"] = 129000
        self.assertTrue(discover.prefilter(job, applicant)[0])

    def test_latest_funnel_and_free_calls_are_saved(self):
        conn = db.connect(":memory:")
        try:
            empty_search = {"hits": [], "found": 192, "calls": 7, "remaining": 412}
            with patch.dict(os.environ, {"AUTOAPPLY_SOURCES": "index"}), \
                    patch("app.index_search.search", return_value=empty_search):
                funnel = discover.run(conn, {"preferences": {"desired_titles": ["analyst"]}},
                                      log=lambda _: None)
            row = conn.execute("SELECT funnel FROM search_runs ORDER BY id DESC LIMIT 1").fetchone()
            self.assertEqual(json.loads(row["funnel"]), funnel)
            self.assertEqual(funnel["index_found"], 192)
            self.assertEqual(funnel["index_calls_left_today"], 412)
            self.assertEqual(funnel["index_added"], 0)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
