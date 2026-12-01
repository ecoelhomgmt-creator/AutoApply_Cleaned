import os
import tempfile
import unittest
from unittest.mock import patch

from app import applier, db, discover, profile
import server


class SearchPreferencesTest(unittest.TestCase):
    def test_commute_roles_obey_editable_radius(self):
        applicant = {"preferences": {"desired_titles": ["Account Manager"],
                                     "work_type": ["remote", "hybrid"],
                                     "commute_origin_zip": "80301",
                                     "search_radius_miles": 50}}
        base = {"title": "Account Manager", "company": "Example"}
        cases = [
            ({"remote_type": "Hybrid", "location": "New York, NY, Remote"}, False),
            ({"remote_type": "hybrid", "location": "Denver, CO"}, True),
            ({"remote_type": "hybrid", "location": "Aurora, CO"}, True),
            ({"remote_type": "on_site", "location": "Boulder, CO"}, False),
            ({"location": "Boulder, CO"}, False),
            ({"remote_type": "Remote", "location": "US Remote"}, True),
        ]
        for attributes, expected in cases:
            with self.subTest(attributes=attributes):
                accepted, _ = discover.prefilter({**base, **attributes}, applicant)
                self.assertEqual(accepted, expected)
        applicant["preferences"]["search_radius_miles"] = 1
        self.assertFalse(discover.prefilter({**base, "remote_type": "hybrid",
                                             "location": "Denver, CO"}, applicant)[0])

    def test_posting_text_overrides_a_remote_tag(self):
        applicant = {"preferences": {"work_type": ["remote", "hybrid"], "commute_origin_zip": "80301",
                                     "search_radius_miles": 50}}
        job = {"title": "Account Manager", "company": "Example", "location": "Remote, United States",
               "remote_type": "fully_remote"}
        hybrid_nyc = {**job, "description": "Title : Account Manager, Institutional Location : Hybrid, NYC About Us"}
        self.assertFalse(discover.prefilter(hybrid_nyc, applicant)[0])
        self.assertTrue(discover.prefilter({**job, "description": "Fully remote across the US."}, applicant)[0])

    def test_old_approved_job_cannot_submit_after_location_change(self):
        conn = db.connect(":memory:")
        try:
            conn.execute("INSERT INTO jobs (id, ats, url, company, title, location, status, enriched) "
                         "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                         ("ashby:nyc", "ashby", "https://example.com", "Example", "Account Manager",
                          "New York, NY, Remote", "approved", '{"remote_type":"hybrid"}'))
            conn.commit()
            applicant = {"preferences": {"desired_titles": ["Account Manager"],
                                         "work_type": ["remote", "hybrid"],
                                         "commute_origin_zip": "80301",
                                         "search_radius_miles": 50}}
            with patch.object(applier, "schema_for") as read_form:
                result = applier.apply_job(conn, db.get_job(conn, "ashby:nyc"), applicant,
                                           page=None, dry_run=False)
            self.assertEqual(result, "rejected")
            self.assertIn("exceeds", db.get_job(conn, "ashby:nyc")["status_reason"])
            read_form.assert_not_called()
        finally:
            conn.close()

    def test_saves_search_block_without_changing_applicant_facts(self):
        source = """contact:
  first_name: Alex
  last_name: Morgan
preferences:
  desired_titles: [Implementation Consultant]
  work_type: [remote]
  commute_origin_zip: "80301"
  search_radius_miles: 50
  salary_min: 100000
# Personal choice
eeo:
  gender: Decline to self-identify
"""
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "profile.yaml")
            with open(path, "w", encoding="utf-8") as file:
                file.write(source)
            saved = profile.save_preferences({"desired_titles": ["Account Manager"],
                                              "work_type": ["remote", "hybrid"]}, path)
            with open(path, encoding="utf-8") as file:
                updated = file.read()
            self.assertEqual(saved["desired_titles"], ["Account Manager"])
            self.assertEqual(saved["salary_min"], 100000)
            self.assertIn("# Personal choice", updated)
            self.assertEqual(profile.load(path)["eeo"]["gender"], "Decline to self-identify")

    def test_api_saves_titles_and_queues_fresh_search(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "profile.yaml")
            with open(path, "w", encoding="utf-8") as file:
                file.write("preferences:\n  desired_titles: [Old Role]\n  work_type: [remote]\n"
                           "  commute_origin_zip: '80301'\n  search_radius_miles: 50\n  salary_min: 100000\n")
            conn = db.connect(":memory:")
            try:
                db.update_queue(conn, searched_at=db.now())
                payload = server.SearchPreferencesPatch(desired_titles=["Account Manager"],
                                                        commute_origin_zip="80301",
                                                        search_radius_miles=30)
                with patch.object(profile, "PATH", path), patch.object(server, "conn", conn):
                    result = server.patch_search_preferences(payload)
                self.assertEqual(result["desired_titles"], ["Account Manager"])
                self.assertEqual(result["search_radius_miles"], 30)
                self.assertIsNone(db.queue(conn)["searched_at"])
            finally:
                conn.close()

    def test_applicant_form_saves_facts_without_changing_experience(self):
        source = """contact:
  first_name: Alex
  last_name: Morgan
  email: alex@example.com
address:
  city: Springfield
  state: CO
  zip: '80301'
work_authorization:
  authorized_us: true
  willing_to_relocate: true
eeo:
  gender: Decline to self-identify
experience:
  - company: Example
    title: Account Manager
    start: '2024'
    end: '2026'
    bullets: [Built relationships]
"""
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "profile.yaml")
            with open(path, "w", encoding="utf-8") as file:
                file.write(source)
            conn = db.connect(":memory:")
            try:
                payload = server.ApplicantPatch(contact={"first_name": "E.", "email": "e@example.com"},
                                                work_authorization={"willing_to_relocate": False})
                with patch.object(profile, "PATH", path), patch.object(server, "conn", conn):
                    server.patch_applicant(payload)
                updated = profile.load(path)
                self.assertEqual(updated["contact"]["first_name"], "E.")
                self.assertFalse(updated["work_authorization"]["willing_to_relocate"])
                self.assertEqual(updated["experience"][0]["bullets"], ["Built relationships"])
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
