import os
import unittest
from unittest.mock import MagicMock, patch

from app import db, match, system_one

PROFILE = {"preferences": {"desired_titles": ["AI Strategist"], "focus_note": "AI deployment roles",
                           "triage_model": "harness", "triage_reject_confidence": 0.9}}


def answers(fit=3.0, code=0.0, license_=0.0, senior=0.0):
    return {"role_fit": {"type": "score", "score": fit, "confidence": 0.95},
            "writes_production_code": {"type": "noul", "noul": code},
            "license_at_hire": {"type": "noul", "noul": license_},
            "far_too_senior": {"type": "noul", "noul": senior}}


class SystemOneTest(unittest.TestCase):
    def test_only_confident_misfits_reject(self):
        self.assertIsNone(system_one.verdict(answers(fit=1.5, code=0.85), 0.9, 1.4))
        self.assertIn("role fit 1.20/4", system_one.verdict(answers(fit=1.2), 0.9, 1.4))
        low_confidence = answers(fit=0.2)
        low_confidence["role_fit"]["confidence"] = 0.4
        self.assertIsNone(system_one.verdict(low_confidence, 0.9, 1.4))
        missing_confidence = answers(fit=0.2)
        missing_confidence["role_fit"].pop("confidence")
        self.assertIsNone(system_one.verdict(missing_confidence, 0.9, 1.4))
        self.assertIsNone(system_one.verdict(answers(fit=0.5), 0.9, 0))
        self.assertIn("production coding", system_one.verdict(answers(code=0.97), 0.9))
        self.assertIn("license", system_one.verdict(answers(license_=0.92), 0.9))

    def test_typed_checks_use_codex_with_bounded_answers(self):
        with patch.object(system_one.llm, "json_call", return_value=answers()) as call:
            self.assertEqual(system_one.ask({"title": "Analyst"}, PROFILE), answers())
        _, state, schema = call.call_args.args
        self.assertIn("Analyst", state)
        self.assertEqual(set(schema["required"]), set(system_one.questions()))
        self.assertEqual(schema["properties"]["role_fit"]["properties"]["score"]["maximum"], 4)

    def _conn_with_job(self):
        conn = db.connect(":memory:")
        conn.execute("INSERT INTO jobs (id, ats, url, company, title, location, description, status, dedup_key) "
                     "VALUES ('j', 'greenhouse', 'u', 'Co', 'Backend Engineer', 'Remote', 'Write Go services.', "
                     "'pending', 'co|backend engineer')")
        conn.commit()
        return conn

    def test_match_rejects_without_full_scoring(self):
        conn = self._conn_with_job()
        with patch.object(match.llm, "unavailable_reason", return_value=None), \
                patch.object(match.discover, "prefilter", return_value=(True, "")), \
                patch.object(system_one, "triage", return_value="System 1 triage: needs production coding"), \
                patch.object(match, "score") as score:
            tally = match.run(conn, PROFILE, log=lambda _: None)
        score.assert_not_called()
        self.assertEqual(tally["triaged"], 1)
        self.assertEqual(db.get_job(conn, "j")["status"], "rejected")

    def test_triage_failure_falls_through_to_scoring(self):
        conn = self._conn_with_job()
        with patch.object(match.llm, "unavailable_reason", return_value=None), \
                patch.object(match.discover, "prefilter", return_value=(True, "")), \
                patch.object(system_one, "triage", side_effect=system_one.TriageError("down")), \
                patch.object(match, "score", side_effect=match.llm.LLMError("stop")) as score:
            match.run(conn, PROFILE, log=lambda _: None)
        score.assert_called_once()



class ModelChecksTest(unittest.TestCase):
    """Each Harness hook acts only when on and sure, and falls back otherwise."""

    def setUp(self):
        on = patch.object(system_one, "enabled", return_value=True)
        sure = patch.object(system_one, "confidence", return_value=0.8)
        key = patch.object(system_one, "checks_on", return_value=True)
        for p in (on, sure, key):
            p.start()
            self.addCleanup(p.stop)
        self.conn = db.connect(":memory:")

    def add(self, jid, title, company="Co", location="Remote"):
        self.conn.execute("INSERT INTO jobs (id, ats, url, company, title, location, description, status, dedup_key) "
                          "VALUES (?, 'greenhouse', ?, ?, ?, ?, 'x', 'pending', ?)",
                          (jid, jid, company, title, location, f"{company.lower()}|{title.lower()}"))
        self.conn.commit()

    def test_duplicate_role_with_new_wording(self):
        from app import discover
        self.add("a", "Client Success Lead")
        with patch.object(system_one, "same_role", return_value=("a", 0.9)):
            self.assertTrue(discover._duplicate(self.conn, "Co", "Lead, Client Success", "Remote", {}))
        with patch.object(system_one, "same_role", return_value=("a", 0.5)):
            self.assertFalse(discover._duplicate(self.conn, "Co", "Lead, Client Success", "Remote", {}))

    def test_search_rescue_keeps_unusual_title(self):
        from app import discover
        prof = {"preferences": {"desired_titles": ["Customer Success Manager"], "title_match": "distinctive",
                                "work_type": ["remote"]}}
        job = {"title": "Outcomes Architect", "company": "Co", "location": "Remote", "description": "x"}
        with patch.object(system_one, "relevance", return_value=3.2):
            self.assertTrue(discover._screen(job, prof)[0])
        with patch.object(system_one, "relevance", return_value=1.0):
            self.assertFalse(discover._screen(job, prof)[0])

    def test_closed_and_fake_remote_postings_drop(self):
        job = {"title": "AM", "company": "Co", "location": "Remote", "description": "x"}
        with patch.object(system_one, "posting_closed", return_value=0.95):
            self.assertTrue(match.harness_screen(job, {}).startswith("Harness: posting closed"))
        with patch.object(system_one, "posting_closed", return_value=0.1), \
                patch.object(system_one, "work_arrangement", return_value=("hybrid", 0.9)), \
                patch.object(match.discover, "prefilter", return_value=(False, "office too far")) as pf:
            self.assertIn("posting says hybrid", match.harness_screen(job, {}))
        self.assertEqual(pf.call_args.args[0]["enriched"]["work_arrangement"], "hybrid")
        with patch.object(system_one, "posting_closed", side_effect=system_one.TriageError("down")):
            self.assertIsNone(match.harness_screen(job, {}, log=lambda _: None))

    def test_planner_flags_picks_and_reuses(self):
        from app import planner
        from app.ats.base import Field, FormSchema, Option
        f1 = Field("q1", "Which CRM have you used most?", "select", options=[Option("Salesforce", "1"), Option("HubSpot", "2")])
        f2 = Field("q2", "Why do you want to work here?", "textarea")
        schema = FormSchema("greenhouse", "u", "u", True, description_html="A normal posting.", fields=[f1, f2])
        with patch.object(system_one, "planted", return_value=0.9), \
                patch.object(system_one, "pick_many", return_value={"q1": ("Salesforce", 0.9)}), \
                patch.object(system_one, "library_match", return_value=("why do you want to work here", 0.9)):
            out = planner.plan(schema, {"preferences": {}}, {"why do you want to work here": "Because..."}, {},
                               job={"company": "Co"})
        self.assertIn("instructions to AI", out.flagged[0].label)
        got = {a.question_id: (a.value, a.source) for a in out.answers}
        self.assertEqual(got["q1"], ("Salesforce", "harness"))
        self.assertEqual(got["q2"], ("Because...", "library"))

    def _plan(self, fields, picks, model=None, profile=None):
        from app import planner
        from app.ats.base import FormSchema
        schema = FormSchema("workday", "u", "u", True, description_html="A normal posting.", fields=fields)
        with patch.object(system_one, "planted", return_value=0.0), \
                patch.object(system_one, "pick_many", return_value=picks) as many:
            out = planner.plan(schema, profile or {"preferences": {}}, {}, {}, job={"company": "Co"}, model=model)
        return out, many

    def test_lone_checkbox_is_a_yes_no(self):
        from app.ats.base import Field, Option
        past = Field("q1", "Work Experience 3 (Associate, Demo Services) - I currently work here", "checkbox",
                     options=[Option("I currently work here", "1")])
        now = Field("q2", "Work Experience 1 (Consultant, Example Systems) - I currently work here", "checkbox",
                    options=[Option("I currently work here", "1")])
        out, many = self._plan([past, now], {"q1": (None, 0.95), "q2": ("I currently work here", 0.9)})
        self.assertEqual(len(many.call_args.args[0]), 2)           # one call for the page
        self.assertEqual([f.id for f in out.skipped], ["q1"])        # left unticked
        self.assertEqual({a.question_id: a.source for a in out.answers}, {"q2": "harness"})

    def test_profile_rule_is_authoritative_and_harness_does_not_override_it(self):
        from app.ats.base import Field, Option
        f = Field("q1", "Will you require visa sponsorship?", "select", options=[Option("Yes", "y"), Option("No", "n")])
        prof = {"preferences": {}, "work_authorization": {"needs_sponsorship": False}}

        def model(*args):
            self.fail("a profile-backed factual answer should not be sent to the model")
        out, many = self._plan([f], {"q1": ("Yes", 0.99)}, model=model, profile=prof)
        self.assertEqual([(a.value, a.source) for a in out.answers], [("No", "rule")])
        many.assert_not_called()

    def test_confirmation_from_page_text_once_per_page(self):
        from app import executor
        page = MagicMock(url="https://x/apply")
        with patch.object(system_one, "confirms_submission", return_value=0.95) as c:
            self.assertIn("Harness", executor._confirmed(page, "All set, we have it. unique-1"))
            executor._confirmed(page, "All set, we have it. unique-1")
        self.assertEqual(c.call_count, 1)

    def test_click_by_choice_skips_unsafe_and_submit(self):
        from app import workday_flow
        page = MagicMock()
        page.evaluate.return_value = [{"i": 0, "text": "Withdraw application"}, {"i": 1, "text": "Submit"},
                                      {"i": 2, "text": "Save and Continue"}]
        page.inner_text.return_value = "My Experience"
        with patch.object(system_one, "next_control", return_value=(0, 0.95)) as pick:
            self.assertTrue(workday_flow.click_by_choice(page, "next page"))
        self.assertEqual(pick.call_args.args[1], ["Save and Continue"])
        page.locator.assert_called_with('[data-harness-pick="2"]')
        with patch.object(system_one, "next_control", return_value=(0, 0.5)):
            self.assertFalse(workday_flow.click_by_choice(page, "next page"))

    def test_click_by_sight(self):
        from app import workday_flow
        page = MagicMock(viewport_size={"width": 1000, "height": 800})
        with patch.object(system_one, "locate", return_value=({"left": 0.4, "right": 0.6, "top": 0.9, "bottom": 1.0}, 0.9)):
            self.assertTrue(workday_flow.click_by_sight(page, "the Next button"))
        page.mouse.click.assert_called_once_with(500.0, 760.0)

    def test_email_sorting_keeps_codes_on_patterns(self):
        from app import mailbox
        with patch.object(system_one, "email_category", return_value=("interview", 0.9)):
            self.assertEqual(mailbox.classify("Next steps", "Are you free Thursday?", {})[0], "interview")
            self.assertEqual(mailbox.classify("Your verification code", "123456", {})[0], "otp")

    def test_resume_second_fact_check(self):
        from app import materials
        with patch.object(system_one, "unsupported", return_value={"Led 40 onboarding projects": 0.05}):
            self.assertEqual(len(materials._harness_unsupported(["Led 40 onboarding projects"], "Led 5 onboarding projects", {})), 1)

    def test_salary_scope_moves_the_ask(self):
        from app import comp
        job = {"title": "Implementation Consultant", "description": "Base $100,000 - $140,000.", "fit_score": 60}
        with patch.object(system_one, "scope", return_value=(3.0, 0.9)):
            self.assertGreater(comp.ask(job, {"preferences": {}})["base"], 120000)

    def test_image_check_uses_the_same_cli(self):
        with patch.object(system_one.llm, "json_call", return_value={"where": {"box": None, "confidence": 0}}) as call:
            self.assertEqual(system_one.locate(b"png", "button"), (None, 0))
        self.assertEqual(call.call_args.kwargs["image"], b"png")

    def test_mock_grades_are_0_to_1(self):
        answers = {k: {"score": len(v) - 1} for k, v in system_one.ANSWER_RUBRIC.items()}
        with patch.object(system_one, "call", return_value=answers):
            self.assertTrue(all(v == 1.0 for v in system_one.grade_answer("Q", "A").values()))


if __name__ == "__main__":
    unittest.main()
