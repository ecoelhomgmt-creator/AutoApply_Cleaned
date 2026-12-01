import unittest
from unittest.mock import MagicMock, patch

from app import executor


class FakePage:
    def __init__(self, clears_after):
        self.checks, self.clears_after = 0, clears_after
    def bring_to_front(self):
        pass
    def wait_for_timeout(self, ms):
        self.checks += 1


class VerifyRejectedTest(unittest.TestCase):
    def run_submit(self, bodies, resubmits=2):
        from app.ats.base import FormSchema
        from app.planner import Plan
        schema = FormSchema(ats="lever", url="u", apply_url="u", live=True)
        page = MagicMock(url="https://jobs.lever.co/x/apply")
        page.locator.return_value.count.return_value = 1
        page.inner_text.side_effect = bodies
        with patch.object(executor, "_open"), patch.dict(executor.SUBMIT, {"lever": ["button"]}):
            res = executor.run(page, schema, Plan(), dry_run=False, resubmits=resubmits)
        return res, page.locator.return_value.first.click.call_count

    def test_rejected_verification_is_submitted_again(self):
        res, clicks = self.run_submit(["There was an error verifying your application.", "Thank you for applying"])
        self.assertEqual((res.outcome, clicks), ("submitted", 2))

    def test_gives_up_after_the_resubmits(self):
        res, clicks = self.run_submit(["There was an error verifying your application."] * 3, resubmits=1)
        self.assertEqual(res.outcome, "failed")
        self.assertEqual(res.detail, "site rejected its verification after submit - not sent")
        self.assertEqual(clicks, 2)


class PlaceOptionsTest(unittest.TestCase):
    def test_city_state_never_falls_back_to_bare_city(self):
        self.assertEqual(executor._place_options("Boulder, CO"),
                         ["Boulder, Colorado", "Boulder, CO"])

    def test_location_autocomplete_gets_city_and_state(self):
        from app import planner
        from app.ats.base import Field
        p = {"address": {"city": "Boulder", "state": "CO", "city_state": "Boulder, CO"}}
        f = Field(id="candidate-location", label="Location (City)", type="location", kind="location")
        self.assertEqual(planner._location_value(f, p), "Boulder, CO")


class NoticePeriodTest(unittest.TestCase):
    def test_number_field_gets_notice_in_the_named_unit(self):
        from app import planner
        from app.ats.base import Field
        p = {"preferences": {"start_date": "Two weeks from offer"}, "work_authorization": {}}
        months = Field(id="n", label="What is your notice period (in months)?", type="number")
        weeks = Field(id="w", label="Notice period in weeks", type="number")
        self.assertEqual(planner._rule(months, p, {}), "0.5")
        self.assertEqual(planner._rule(weeks, p, {}), "2")


class AuthorizationWordingTest(unittest.TestCase):
    def test_authorized_without_sponsorship_is_yes(self):
        from app import planner
        from app.ats.base import Field
        p = {"preferences": {"salary_ask": 100000},
             "work_authorization": {"authorized_us": True, "needs_sponsorship": False}}
        rule = lambda label, t="select": planner._rule(Field(id="q", label=label, type=t), p, {})
        self.assertIs(rule("Are you legally authorized to work in the United States without the need "
                           "for sponsorship, now or in the future?"), True)
        self.assertIs(rule("Will you now or in the future require visa sponsorship?"), False)
        self.assertIs(rule("The compensation range is $100-$110K base + $60K commission for ~$170K OTE. "
                           "Is that in line with your expectations?", "textarea"), True)
        self.assertIsNone(rule("The range is $70-$80K. Is that in line with your expectations?", "textarea"))
        self.assertEqual(rule("What are your salary expectations?", "text"), "100000")


class PayTargetTest(unittest.TestCase):
    def test_band_scores(self):
        from app import match
        prof = {"preferences": {"salary_min": 85000, "salary_target": 90000,
                                "salary_bonus_above": 100000, "min_ote": 120000}}
        base = {"role_match": 3, "domain_match": 2, "years_required": 0, "requirements": [],
                "active_license_required": False, "seniority": "mid", "matches_past_rejection": False,
                "variable_pay": "none", "total_comp_max": 0}
        s = lambda pay: match.combine({**base, "base_max": pay}, prof)
        self.assertLess(s(87000), s(95000))        # under 90k: below target
        self.assertEqual(s(90000), s(99000))       # 90-100k neutral
        self.assertGreater(s(100000), s(95000))    # 100k+: bonus
        self.assertLess(s(80000), s(87000))        # under the floor


class EmailedCodeTest(unittest.TestCase):
    MAIL = {"from_addr": "no-reply@us.greenhouse-mail.io", "date": "2024-04-10T12:30:28+00:00",
            "subject": "Security code for your application to Example Systems",
            "body": "Copy and paste this code into the security code field on your application: \n \n "
                    "DemoC0de \n \n After you enter the code, resubmit your application."}

    def test_reads_letters_only_greenhouse_code_sent_after_the_submit(self):
        from app import mailbox
        fetch = lambda alias, days, want=None: [self.MAIL]
        self.assertEqual(mailbox.wait_for_greenhouse_code("2024-04-10T12:29:00+00:00", "a+apply@example.com",
                                                          timeout_s=0, fetch_fn=fetch), "DemoC0de")
        self.assertIsNone(mailbox.wait_for_greenhouse_code("2024-04-10T12:40:00+00:00", "a+apply@example.com",
                                                           timeout_s=0, fetch_fn=fetch))

    def test_another_companys_code_is_not_used(self):
        from app import mailbox
        other = {**self.MAIL, "subject": "Security code for your application to Demo Operations",
                 "date": "2024-04-10T12:30:40+00:00", "body": self.MAIL["body"].replace("DemoC0de", "Wrong123")}
        fetch = lambda alias, days, want=None: [self.MAIL, other]
        self.assertEqual(mailbox.wait_for_greenhouse_code("2024-04-10T12:29:00+00:00", "a+apply@example.com", timeout_s=0,
                                                          fetch_fn=fetch, company="Example Systems"), "DemoC0de")
        self.assertIsNone(mailbox.wait_for_greenhouse_code("2024-04-10T12:29:00+00:00", "a+apply@example.com", timeout_s=0,
                                                           fetch_fn=lambda *a, **k: [other], company="Example Systems"))

    def run_code(self, codes, bodies):
        from app.ats.base import FormSchema
        from app.planner import Plan
        schema = FormSchema(ats="greenhouse", url="u", apply_url="u", live=True)
        page = MagicMock(url="https://job-boards.greenhouse.io/x/jobs/1")
        page.locator.return_value.count.return_value = 8
        page.evaluate.return_value = []          # no empty education fields
        page.inner_text.side_effect = bodies
        got = iter(codes)
        with patch.object(executor, "_open"), patch.object(executor, "wait"),                 patch.dict(executor.SUBMIT, {"greenhouse": ["button"]}):
            res = executor.run(page, schema, Plan(), dry_run=False, code_wait=1,
                               get_code=lambda since: next(got))
        return res, page

    def test_emailed_code_is_typed_in_and_resubmitted(self):
        prompt = "A verification code was sent to you. Enter the 8-character code"
        res, page = self.run_code(["DemoC0de"], [prompt, "Thank you for applying"])
        self.assertEqual(res.outcome, "submitted")
        typed = [c.args[0] for c in page.locator.return_value.nth.return_value.fill.call_args_list]
        self.assertEqual("".join(typed), "DemoC0de")
        self.assertEqual(page.locator.return_value.first.click.call_count, 2)

    def test_missing_code_email_parks_the_job(self):
        res, _ = self.run_code([None], ["A verification code was sent to you"])
        self.assertEqual(res.outcome, "unconfirmed")
        self.assertIn("security code email", res.detail)


