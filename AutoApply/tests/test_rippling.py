import datetime as dt
import json
import unittest
from unittest.mock import MagicMock, patch

from app import planner
from app.ats import Closed, detect, rippling
from app.ats.base import Field

URL = "https://ats.rippling.com/acme/jobs/00000000-0000-4000-8000-000000000001"


def page(job_post):
    data = {"props": {"pageProps": {"apiData": {"jobPost": job_post}}}}
    resp = MagicMock(status_code=200, text=f'<script id="__NEXT_DATA__" type="application/json">'
                                           f'{json.dumps(data)}</script>')
    resp.raise_for_status = lambda: None
    return resp


POST = {
    "name": "Implementation Specialist", "companyName": "Acme",
    "workLocations": ["Remote (United States)"],
    "description": {"company": "<p>About</p>", "role": "<p>Role</p>"},
    "eeocQuestionnaireEnabled": True, "eeocQuestionnaireEnabledForJobPost": True,
    "activeJobApplication": {
        "basicQuestions": [
            {"oid": "first_name", "fieldType": "SHORT_ANSWER", "title": "First name", "required": True},
            {"oid": "pronouns", "fieldType": "PRONOUN", "title": "Pronouns", "required": False},
            {"oid": "location", "fieldType": "SHORT_ANSWER", "title": "Location (city only)", "required": True},
            {"oid": "resume", "fieldType": "FILE", "title": "Resume", "required": True}],
        "additionalQuestions": [{"id": "form1", "form": {"questions": [
            {"uniqueKey": "q1", "title": "Authorized to work?", "questionType": "KNOCKOUT",
             "dataType": "select", "isRequired": True, "strChoices": ["Yes", "No"]},
            {"uniqueKey": "q2", "title": "Ops experience?", "questionType": "YES_NO_SCALE_4",
             "dataType": "Number", "isRequired": True, "intChoices": [1, 2, 3, 4]},
            {"uniqueKey": "q3", "title": "Start date", "questionType": "DATE",
             "dataType": "Date", "isRequired": True},
            {"uniqueKey": "q4", "title": "Video intro", "questionType": "VIDEO",
             "dataType": "File", "isRequired": True}]}}]}}


class RipplingReaderTest(unittest.TestCase):
    def test_detect(self):
        self.assertEqual(detect(URL), "rippling")
        self.assertEqual(rippling.parse_url("https://ats.rippling.com/en-GB/acme/jobs/"
                                            "00000000-0000-4000-8000-000000000001"),
                         ("acme", "00000000-0000-4000-8000-000000000001"))

    def test_reads_basic_custom_and_eeo_fields(self):
        with patch.object(rippling.requests, "get", return_value=page(POST)):
            s = rippling.fetch(URL)
        by_id = {f.id: f for f in s.fields}
        self.assertEqual(s.company, "Acme")
        self.assertNotIn("pronouns", by_id)
        self.assertEqual(by_id["location"].kind, "location")
        self.assertEqual(by_id["resume"].type, "file")
        self.assertEqual([o.label for o in by_id["customQuestions.form1.q2"].options], rippling.SCALE_4)
        self.assertEqual(by_id["customQuestions.form1.q3"].type, "date")
        self.assertEqual(by_id["customQuestions.form1.q4"].type, "unsupported")
        self.assertIn("eeoc.gender", by_id)

    def test_closed_posting(self):
        with patch.object(rippling.requests, "get", return_value=page(None)):
            with self.assertRaises(Closed):
                rippling.fetch(URL)


class PlannerAdditionsTest(unittest.TestCase):
    def test_unsupported_required_field_parks(self):
        from app.ats.base import FormSchema
        s = FormSchema(ats="rippling", url=URL, apply_url=URL, live=True, fields=[
            Field(id="v", label="Record a video intro", type="unsupported", required=True)])
        plan = planner.plan(s, {"contact": {}, "address": {}, "preferences": {}}, {}, {},
                            model=lambda *a: {"v": {"answer": "sure"}})
        self.assertEqual([f.id for f in plan.missing], ["v"])

    def test_start_date_iso(self):
        today = dt.date(2026, 10, 14)
        self.assertEqual(planner.start_date_iso("Two weeks from offer", today), "2026-10-28")
        self.assertEqual(planner.start_date_iso("Immediately", today), "2026-10-14")
        self.assertIsNone(planner.start_date_iso("Negotiable", today))

    def test_lawfully_authorized_matches_rule(self):
        f = Field(id="q", label="Are you authorized to lawfully work in the country where the job is available?",
                  type="boolean")
        self.assertTrue(planner._rule(f, {"work_authorization": {"authorized_us": True},
                                          "preferences": {}}, {}))


if __name__ == "__main__":
    unittest.main()
