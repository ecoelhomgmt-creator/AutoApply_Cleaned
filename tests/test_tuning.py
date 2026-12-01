import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from fastapi import HTTPException

from app import db, discover, llm, match, profile
from app.ats.base import Field, FormSchema
from app import planner
import server


def applicant(**prefs):
    base = {"desired_titles": ["Account Manager"], "work_type": ["remote", "hybrid", "onsite"],
            "commute_origin_zip": "80301", "search_radius_miles": 50, "salary_min": 100000}
    return {"preferences": {**base, **prefs}}


class TuningTest(unittest.TestCase):
    def test_title_match_strictness_is_a_setting(self):
        job = {"title": "Product Manager", "company": "X", "location": "Remote"}
        self.assertFalse(discover.prefilter(job, applicant())[0])
        self.assertTrue(discover.prefilter(job, applicant(title_match="any_word"))[0])
        job["title"] = "Software Engineer"
        self.assertFalse(discover.prefilter(job, applicant(title_match="any_word"))[0])
        self.assertTrue(discover.prefilter(job, applicant(title_match="off"))[0])

    def test_unlocatable_office_can_be_kept(self):
        job = {"title": "Account Manager", "company": "X", "location": "Headquarters"}
        self.assertFalse(discover.prefilter(job, applicant())[0])
        self.assertTrue(discover.prefilter(job, applicant(unlocatable_office="keep"))[0])

    def test_salary_written_in_description_is_enforced(self):
        job = {"title": "Account Manager", "company": "X", "location": "Remote",
               "description": "<p>Estimated annual salary: $60,000 - $80,000 plus equity</p>"}
        ok, why = discover.prefilter(job, applicant())
        self.assertFalse(ok)
        self.assertIn("80,000", why)

    def test_unknown_salary_rule_is_a_setting(self):
        scored = {"fit_score": 90, "key_matches": [], "key_gaps": [], "reasons": "",
                  "seniority": "mid", "requirements_summary": "", "skills": [],
                  "visa_sponsorship": "unknown", "work_arrangement": "remote"}
        for setting, expected in (("review", "waiting_for_approval"), ("allow", "approved")):
            conn = db.connect(":memory:")
            try:
                discover._insert(conn, {"id": "ashby:t", "ats": "ashby", "url": "https://x",
                                        "company": "X", "title": "Account Manager",
                                        "location": "Remote", "description": ""},
                                 source="test", why="test")
                conn.commit()
                with patch.object(match, "score", return_value=scored), \
                        patch.object(llm, "unavailable_reason", return_value=None):
                    match.run(conn, applicant(unknown_salary=setting), log=lambda _: None)
                self.assertEqual(db.get_job(conn, "ashby:t")["status"], expected)
            finally:
                conn.close()

    def test_full_review_pool_does_not_stop_scoring(self):
        scored = {"fit_score": 60, "key_matches": [], "key_gaps": [], "reasons": "",
                  "seniority": "mid", "requirements_summary": "", "skills": [],
                  "visa_sponsorship": "unknown", "work_arrangement": "remote"}

        def setup():
            conn = db.connect(":memory:")
            for n in ("a", "b", "c"):
                discover._insert(conn, {"id": f"ashby:{n}", "ats": "ashby", "url": "https://x/" + n,
                                        "company": n.upper(), "title": "Account Manager",
                                        "location": "Remote", "description": ""},
                                 source="test", why="test")
            conn.commit()
            db.set_status(conn, "ashby:a", "waiting_for_approval", "fit 50, needs your review")
            return conn

        def run(conn, **prefs):
            with patch.object(match, "score", return_value=scored) as s,                     patch.object(llm, "unavailable_reason", return_value=None):
                tally = match.run(conn, applicant(**prefs), log=lambda _: None)
            return tally, s.call_count

        conn = setup()
        try:
            conn.execute("UPDATE queue SET max_waiting_pool_size=1")
            conn.commit()
            tally, calls = run(conn)
            self.assertEqual((calls, tally["held"], tally["waiting"]), (2, 2, 0))
            for n in ("b", "c"):
                job = db.get_job(conn, f"ashby:{n}")
                self.assertEqual((job["status"], job["hold"], job["fit_score"]), ("pending", db.ROOM, 60))
            # Scored jobs are not scored again, and move in once there is room.
            db.set_status(conn, "ashby:a", "rejected", "you: no")
            tally, calls = run(conn)
            self.assertEqual(calls, 0)
            statuses = sorted(db.get_job(conn, f"ashby:{n}")["status"] for n in ("b", "c"))
            self.assertEqual(statuses, ["pending", "waiting_for_approval"])
            moved = [n for n in ("b", "c") if db.get_job(conn, f"ashby:{n}")["status"] != "pending"][0]
            self.assertIsNone(db.get_job(conn, f"ashby:{moved}")["hold"])
        finally:
            conn.close()

        conn = setup()
        try:
            conn.execute("UPDATE queue SET max_waiting_pool_size=1")
            conn.commit()
            tally, calls = run(conn, score_when_pool_full=False)
            self.assertEqual((calls, tally["held"]), (0, 0))
        finally:
            conn.close()

    def test_index_freshness_and_pages_come_from_settings(self):
        conn = db.connect(":memory:")
        try:
            empty = {"hits": [], "found": 0, "calls": 1, "remaining": None}
            with patch("app.index_search.search", return_value=empty) as search:
                discover.run_index(conn, applicant(posted_within_days=7, index_pages_per_title=4),
                                   {"hits_initial": 0}, log=lambda _: None)
            self.assertEqual(search.call_args.kwargs["days"], 7)
            self.assertEqual(search.call_args.kwargs["max_pages"], 4)
        finally:
            conn.close()

    def test_sources_setting_with_env_override(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AUTOAPPLY_SOURCES", None)
            self.assertEqual(discover.sources(applicant(sources=["boards"])), ["boards"])
            self.assertEqual(discover.sources({}), ["index", "boards"])
        with patch.dict(os.environ, {"AUTOAPPLY_SOURCES": "index"}):
            self.assertEqual(discover.sources(applicant(sources=["boards"])), ["index"])

    def test_optional_cover_letter_can_be_turned_off(self):
        schema = FormSchema(ats="lever", url="u", apply_url="u", live=True, fields=[
            Field(id="comments", label="Additional information", type="textarea",
                  kind="cover_letter", required=False)])
        mats = {"resume_path": "r.pdf", "cover_letter": "Dear Hiring Team,", "cover_letter_path": "c.pdf"}
        on = planner.plan(schema, applicant(), {}, mats)
        off = planner.plan(schema, applicant(include_optional_cover_letter=False), {}, mats)
        self.assertEqual([a.kind for a in on.answers], ["cover_letter"])
        self.assertEqual(off.answers, [])
        self.assertEqual([f.id for f in off.skipped], ["comments"])

    def test_api_validates_and_saves_tuning(self):
        folder = tempfile.mkdtemp()
        try:
            path = os.path.join(folder, "profile.yaml")
            shutil.copy(os.path.join(db.ROOT, "profile.example.yaml"), path)
            conn = db.connect(":memory:")
            with patch.object(profile, "PATH", path), patch.object(server, "conn", conn):
                bad = [{"posted_within_days": 0}, {"title_match": "fuzzy"}, {"sources": []},
                       {"submit_gap_min_seconds": 600, "submit_gap_max_seconds": 60}]
                for body in bad:
                    with self.subTest(body=body), self.assertRaises(HTTPException):
                        server.patch_search_preferences(server.SearchPreferencesPatch(**body))
                db.update_queue(conn, searched_at=db.now())
                saved = server.patch_search_preferences(
                    server.SearchPreferencesPatch(cover_letter_max_words=180))
                self.assertEqual(saved["cover_letter_max_words"], 180)
                self.assertIsNotNone(db.queue(conn)["searched_at"])   # not a search setting
                saved = server.patch_search_preferences(
                    server.SearchPreferencesPatch(posted_within_days=7))
                self.assertEqual(saved["posted_within_days"], 7)
                self.assertIsNone(db.queue(conn)["searched_at"])      # fresh search queued
            conn.close()
        finally:
            shutil.rmtree(folder, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
