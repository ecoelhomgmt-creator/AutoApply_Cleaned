import unittest
from unittest.mock import patch

from app import llm, planner
from app.ats.base import Field, FormSchema, Option

SCHEMA = FormSchema(ats="greenhouse", url="u", apply_url="u", live=True, title="AM", company="Co")
YES_NO = [Option("Yes", "Yes"), Option("No", "No")]


class RoutingTest(unittest.TestCase):
    def run_model(self, fields, replies):
        """replies: purpose -> {field id: answer}; returns (answers, calls)."""
        calls = []

        def json_call(instructions, ctx, schema, facts=None, purpose="writing"):
            calls.append((purpose, [l.split(": ", 1)[1] for l in ctx.splitlines() if l.startswith("- id: ")]))
            ids = calls[-1][1]
            return {"answers": [{"id": i, "answer": replies.get(purpose, {}).get(i), "reason": ""} for i in ids]}
        models = {"answers": "gpt-6-luna", "writing": "gpt-6.1-sol"}
        with patch.object(llm, "json_call", json_call), patch.object(llm, "model_for", lambda p="writing": models[p]):
            got = planner.answer_model("facts")(fields, SCHEMA, [])
        return {k: v["answer"] for k, v in got.items()}, calls

    def test_written_to_writing_model_picks_to_answer_model(self):
        fields = [Field(id="q1", label="Sponsorship?", type="select", options=YES_NO, required=True),
                  Field(id="q2", label="Why us?", type="textarea", required=True)]
        got, calls = self.run_model(fields, {"answers": {"q1": "No"}, "writing": {"q2": "Because."}})
        self.assertEqual(got, {"q1": "No", "q2": "Because."})
        self.assertEqual(sorted(calls), [("answers", ["q1"]), ("writing", ["q2"])])

    def test_required_blank_from_answer_model_retries_on_writing_model(self):
        fields = [Field(id="q1", label="How familiar were you?", type="select",
                        options=[Option("A", "A"), Option("B", "B")], required=True),
                  Field(id="q3", label="Website", type="text")]
        got, calls = self.run_model(fields, {"answers": {}, "writing": {"q1": "B"}})
        self.assertEqual(got.get("q1"), "B")
        self.assertIn(("writing", ["q1"]), calls)            # only the required one is retried

    def test_same_model_is_one_call(self):
        fields = [Field(id="q1", label="x", type="select", options=YES_NO),
                  Field(id="q2", label="y", type="textarea")]
        calls = []

        def json_call(instructions, ctx, schema, facts=None, purpose="writing"):
            calls.append(purpose)
            return {"answers": []}
        with patch.object(llm, "json_call", json_call), patch.object(llm, "model_for", lambda p="writing": "gpt-6.1-sol"):
            planner.answer_model("facts")(fields, SCHEMA, [])
        self.assertEqual(calls, ["answers"])


class RuleFixesTest(unittest.TestCase):
    P = {"preferences": {"start_date": "Two weeks from offer", "heard_about": ["LinkedIn"]}}

    def test_notice_period_option(self):
        f = Field(id="n", label="What is your notice period, or when would you be available to start?",
                  type="multiselect", options=[Option(o, o) for o in ("1 Week", "2 Weeks", "3 Weeks", "Other")])
        self.assertEqual(planner._rule(f, self.P, {}), ["2 Weeks"])

    def test_linkedin_job_post_among_several(self):
        opts = ["A recruiter contacted me (LinkedIn message)", "LinkedIn job post", "LinkedIn company page", "Other"]
        f = Field(id="h", label="Before applying, how did you hear about Example Labs?", type="select",
                  options=[Option(o, o) for o in opts])
        self.assertEqual(planner._rule(f, self.P, {}), "LinkedIn job post")

    def test_model_other_for_heard_about_is_refused(self):
        f = Field(id="h", label="How did you hear about us?", type="select", required=True,
                  options=[Option(o, o) for o in ("Job board", "Event", "Other")])
        pl = planner.plan(FormSchema(ats="greenhouse", url="u", apply_url="u", live=True, fields=[f]),
                          self.P, {}, {}, model=lambda fs, s, a: {"h": {"answer": "Other", "reason": ""}})
        self.assertEqual([x.id for x in pl.missing], ["h"])


class AnswerFactsTest(unittest.TestCase):
    def test_answers_get_full_history_and_location(self):
        from app import profile
        p = {"contact": {"full_name": "Alex"}, "summary": "Ops.", "address": {"city": "Boulder", "state": "CO"},
             "experience": [{"title": "Trainer", "company": "Sample Systems", "start": "2025", "end": "2026", "bullets": ["5 onboarding projects"]}],
             "technical": ["Built a training tracker"],
             "work_authorization": {"willing_to_relocate": True},
             "preferences": {"resume_mode": "uploaded", "commute_origin_zip": "80301", "search_radius_miles": 50}}
        with patch.object(profile, "resume_text", return_value="RESUME TEXT"):
            self.assertNotIn("training tracker", profile.fact_base(p))
            facts = profile.fact_base(p, "answers")
        self.assertIn("RESUME TEXT", facts)
        self.assertIn("Built a training tracker", facts)
        self.assertIn("LOCATION: lives in Boulder, CO 80301", facts)
        self.assertIn("Denver", facts)
        self.assertIn("Willing to relocate: yes", facts)


if __name__ == "__main__":
    unittest.main()
