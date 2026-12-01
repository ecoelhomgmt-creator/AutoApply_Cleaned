import unittest
from unittest.mock import MagicMock, patch

from app import planner
from app.ats import greenhouse
from app.ats.base import Field, FormSchema, Option

DEGREES = ["Associate's Degree", "Bachelor's Degree", "Doctor of Philosophy (Ph.D.)", "High School",
           "Master of Business Administration (M.B.A.)", "Master's Degree", "Other"]
PROFILE = {"education": [{"school": "Example University", "degree": "Bachelor of Science",
                          "year": "2023"}]}


def reply(payload):
    r = MagicMock(status_code=200)
    r.json.return_value = payload
    return r


class EducationReadTest(unittest.TestCase):
    def test_required_education_adds_school_and_degree(self):
        job = {"title": "PDM", "questions": [], "education": "education_required",
               "absolute_url": "https://job-boards.greenhouse.io/example/jobs/1"}
        degrees = {"items": [{"id": i, "text": t} for i, t in enumerate(DEGREES)]}
        with patch.object(greenhouse.requests, "get",
                          side_effect=lambda u, **k: reply(degrees if "degrees" in u else job)):
            s = greenhouse.fetch("https://job-boards.greenhouse.io/example/jobs/1")
        edu = {f.id: f for f in s.fields if f.kind == "education"}
        self.assertEqual(sorted(edu), ["degree--0", "school--0"])
        self.assertTrue(edu["school--0"].required and edu["degree--0"].required)
        self.assertEqual([o.label for o in edu["degree--0"].options], DEGREES)

    def test_no_education_section_adds_nothing(self):
        job = {"title": "PDM", "questions": [], "absolute_url": "https://job-boards.greenhouse.io/s/jobs/1"}
        with patch.object(greenhouse.requests, "get", return_value=reply(job)):
            s = greenhouse.fetch("https://job-boards.greenhouse.io/s/jobs/1")
        self.assertFalse([f for f in s.fields if f.kind == "education"])


class EducationPlanTest(unittest.TestCase):
    def schema(self, *fields):
        return FormSchema(ats="greenhouse", url="u", apply_url="u", live=True, fields=list(fields))

    def test_school_and_degree_come_from_the_profile(self):
        school = Field(id="school--0", label="School", type="select", required=True, kind="education")
        degree = Field(id="degree--0", label="Degree", type="select", required=True, kind="education",
                       options=[Option(d, d) for d in DEGREES])
        pl = planner.plan(self.schema(school, degree), PROFILE, {}, {})
        self.assertTrue(pl.complete)
        self.assertEqual({a.question_id: a.value for a in pl.answers},
                         {"school--0": "Example University", "degree--0": "Bachelor's Degree"})

    def test_degree_levels_map_without_guessing(self):
        f = Field(id="degree--0", label="Degree", type="select", kind="education",
                  options=[Option(d, d) for d in DEGREES])
        val = lambda d: planner._education_value(f, {"education": [{"degree": d}]})
        self.assertEqual(val("MBA"), "Master of Business Administration (M.B.A.)")
        self.assertEqual(val("Master of Science"), "Master's Degree")
        self.assertEqual(val("PhD"), "Doctor of Philosophy (Ph.D.)")
        self.assertIsNone(val("Certificate"))

    def test_no_education_on_file_parks_a_required_field(self):
        school = Field(id="school--0", label="School", type="select", required=True, kind="education")
        self.assertEqual([f.id for f in planner.plan(self.schema(school), {}, {}, {}).missing], ["school--0"])


if __name__ == "__main__":
    unittest.main()
