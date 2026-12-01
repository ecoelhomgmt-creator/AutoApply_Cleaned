import os
import tempfile
import unittest
from unittest.mock import patch

from app import discover, materials, profile

PROFILE = {"contact": {"full_name": "Test Person"}, "address": {},
           "experience": [{"company": "Acme", "title": "Analyst", "start": "2020", "end": "2021",
                           "bullets": ["Reviewed 5 records"]}],
           "preferences": {"desired_titles": ["Implementation Specialist"], "work_type": ["remote"]}}


class ResumeSourceTest(unittest.TestCase):
    def test_excluded_title_terms_block_postings(self):
        prof = {**PROFILE, "preferences": {**PROFILE["preferences"],
                                           "title_match": "off",
                                           "excluded_title_terms": ["client experience"]}}
        ok, why = discover.prefilter({"title": "Client Experience Transition Lead",
                                      "company": "X", "location": "Remote"}, prof)
        self.assertFalse(ok)
        self.assertIn("client experience", why)

    def test_excluded_title_terms_match_at_word_start_only(self):
        prof = {**PROFILE, "preferences": {**PROFILE["preferences"], "title_match": "off",
                                           "excluded_title_terms": ["erp", "trust administrat"]}}
        job = lambda t: {"title": t, "company": "X", "location": "Remote"}
        self.assertTrue(discover.prefilter(job("Enterprise Account Manager"), prof)[0])
        self.assertFalse(discover.prefilter(job("ERP Implementation Consultant"), prof)[0])
        self.assertFalse(discover.prefilter(job("Trust Administrator"), prof)[0])

    def test_interviewing_companies_block_longer_names_only_at_word_start(self):
        prof = {**PROFILE, "preferences": {**PROFILE["preferences"], "title_match": "off",
                                           "interviewing_companies": ["AB", "Sample"]}}
        job = {"title": "Implementation Specialist", "location": "Remote"}
        for company in ("AB Studio", "ab", "Sample Equipment"):
            ok, why = discover.prefilter({**job, "company": company}, prof)
            self.assertFalse(ok, company)
            self.assertEqual(why, "already interviewing")
        ok, why = discover.prefilter({**job, "company": "ABC Supplies"}, prof)
        self.assertNotEqual(why, "already interviewing")

    def test_always_tailor_drops_the_skip_decision(self):
        template = {"headline": "H", "summary": "S", "skills": [],
                    "experience": [{"title": "T", "company": "C", "dates": "2024", "bullets": ["b"]}]}
        prof = {**PROFILE, "preferences": {}}
        seen = []
        fake = lambda instructions, *a, **k: seen.append(instructions) or {"cover_letter": ""}
        with patch.object(materials.llm, "json_call", side_effect=fake), \
             patch.object(materials, "_clean_letter", side_effect=lambda out, p: out):
            materials.tailor_template({"title": "X", "company": "Y"}, prof, template)
            materials.tailor_template({"title": "X", "company": "Y"}, prof, template, always=True)
        self.assertIn("First decide:", seen[0])
        self.assertNotIn("First decide:", seen[1])
        self.assertIn("Always tailor", seen[1])
        self.assertIn("When tailoring,", seen[1])

    def test_fact_base_uses_resume_when_uploaded(self):
        prof = {**PROFILE, "preferences": {"resume_mode": "uploaded"}}
        with patch.object(profile, "resume_text", return_value="RESUME TEXT"):
            self.assertIn("RESUME TEXT", profile.fact_base(prof))
            self.assertNotIn("RESUME TEXT", profile.fact_base(prof, "master"))
        prof["preferences"]["resume_mode"] = "tailored"
        with patch.object(profile, "resume_text", return_value="RESUME TEXT"):
            self.assertNotIn("RESUME TEXT", profile.fact_base(prof))

    def test_uploaded_mode_sends_the_resume_as_is(self):
        with tempfile.TemporaryDirectory() as temp:
            pdf = os.path.join(temp, "mine.pdf")
            with open(pdf, "wb") as f:
                f.write(b"%PDF-1.4")
            prof = {**PROFILE, "preferences": {"resume_mode": "uploaded", "resume_file": pdf}}
            with patch.object(materials, "OUT_DIR", temp), \
                    patch.object(profile, "resume_text", return_value="Reviewed 5 records"), \
                    patch.object(materials, "write_letter",
                                 return_value={"cover_letter": "I reviewed 5 records."}), \
                    patch.object(materials, "tailor") as tailor:
                m = materials.prepare({"company": "X", "title": "Role"}, prof)
            self.assertEqual(m["resume_path"], pdf)
            self.assertEqual(m["resume_source"], "uploaded")
            tailor.assert_not_called()

    def test_uploaded_letter_with_invented_number_is_refused(self):
        with tempfile.TemporaryDirectory() as temp:
            pdf = os.path.join(temp, "mine.pdf")
            with open(pdf, "wb") as f:
                f.write(b"%PDF-1.4")
            prof = {**PROFILE, "preferences": {"resume_mode": "uploaded", "resume_file": pdf}}
            with patch.object(materials, "OUT_DIR", temp), \
                    patch.object(profile, "resume_text", return_value="Reviewed 5 records"), \
                    patch.object(materials, "write_letter",
                                 return_value={"cover_letter": "I moved 900 accounts."}):
                with self.assertRaises(ValueError):
                    materials.prepare({"company": "X", "title": "Role"}, prof)


if __name__ == "__main__":
    unittest.main()
