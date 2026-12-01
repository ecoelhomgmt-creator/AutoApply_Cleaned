import copy
import os
import tempfile
import unittest
from unittest.mock import patch

from app import materials, profile, resume_template

TEMPLATE = resume_template.load(os.path.join(os.path.dirname(os.path.dirname(__file__)),
                                             "resume", "template.example.yaml"))
REAL = "Coordinated 5 customer onboarding projects. " + str(TEMPLATE)
PROFILE = {"contact": {"full_name": "Alex Morgan"}, "address": {},
           "experience": [], "preferences": {"resume_mode": "template"}}


def edits(tailor=True, **kw):
    e = {"tailor": tailor, "reason": "job wants partner sales", "headline": TEMPLATE["headline"],
         "summary": "Coordinated 5 customer onboarding projects.",
         "skills": TEMPLATE["skills"],
         "experience": [{"bullets": r["bullets"]} for r in TEMPLATE["experience"]],
         "cover_letter": "Dear Hiring Team,\n\nI coordinated 5 customer onboarding projects.\n\nAlex Morgan"}
    e.update(kw)
    return e


class ResumeTemplateTest(unittest.TestCase):
    def setUp(self):
        fixture = patch.object(resume_template, "load", return_value=copy.deepcopy(TEMPLATE))
        fixture.start()
        self.addCleanup(fixture.stop)

    def test_template_renders_on_one_page(self):
        import pymupdf
        with tempfile.TemporaryDirectory() as temp:
            path = resume_template.render(TEMPLATE, os.path.join(temp, "r.pdf"))
            with pymupdf.open(path) as doc:
                self.assertEqual(doc.page_count, 1)
                self.assertIn("Example Systems", doc[0].get_text())

    def test_promotion_parses_as_two_positions_with_a_docx(self):
        import docx
        with tempfile.TemporaryDirectory() as temp:
            path = resume_template.render(TEMPLATE, os.path.join(temp, "r.pdf"))
            lines = [p.text for p in docx.Document(path[:-4] + ".docx").paragraphs]
        first = TEMPLATE["experience"][0]
        for title, dates in [(p["title"], p["dates"]) for p in first.get("later", [])] + [(first["title"], first["dates"])]:
            i = lines.index(title)          # title alone on its line, then company, then dates
            self.assertTrue(lines[i + 1].startswith(first["company"]))
            self.assertEqual(lines[i + 2], dates)

    def test_long_version_shrinks_or_refuses(self):
        long = copy.deepcopy(TEMPLATE)
        long["experience"][0]["bullets"] *= 12
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(ValueError):
                resume_template.render(long, os.path.join(temp, "r.pdf"))

    def test_apply_keeps_fixed_fields_and_limits_bullets(self):
        e = edits(experience=[{"bullets": ["x"] * 30}, {"bullets": ["y"]}, {"bullets": []}, {"bullets": ["z"]}])
        d = materials.apply_template(TEMPLATE, e)
        self.assertEqual(len(d["experience"][0]["bullets"]), len(TEMPLATE["experience"][0]["bullets"]) + 1)
        self.assertEqual(d["experience"][2]["bullets"], TEMPLATE["experience"][2]["bullets"])
        self.assertEqual([r["dates"] for r in d["experience"]], [r["dates"] for r in TEMPLATE["experience"]])

    def test_invented_number_is_refused(self):
        with patch.object(profile, "resume_text", return_value=REAL):
            self.assertEqual(materials.check_template(edits(), PROFILE, TEMPLATE), [])
            bad = edits(summary="Moved $9 billion across 40 transitions.")
            self.assertTrue(materials.check_template(bad, PROFILE, TEMPLATE))

    def test_prepare_sends_original_unless_tailoring_helps(self):
        with tempfile.TemporaryDirectory() as temp:
            pdf = os.path.join(temp, "mine.pdf")
            with open(pdf, "wb") as f:
                f.write(b"%PDF-1.4")
            prof = {**PROFILE, "preferences": {"resume_mode": "template", "resume_file": pdf}}
            job = {"company": "Acme", "title": "Partner Account Manager"}
            with patch.object(materials, "OUT_DIR", temp), \
                    patch.object(profile, "resume_text", return_value=REAL):
                with patch.object(materials, "tailor_template", return_value=edits(tailor=False)):
                    m = materials.prepare(job, prof)
                self.assertEqual((m["resume_path"], m["resume_source"]), (pdf, "uploaded"))
                with patch.object(materials, "tailor_template", return_value=edits(tailor=True)):
                    m = materials.prepare(job, prof)
                self.assertEqual(m["resume_source"], "template")
                self.assertNotEqual(m["resume_path"], pdf)
                self.assertTrue(os.path.exists(m["resume_path"]))


if __name__ == "__main__":
    unittest.main()
