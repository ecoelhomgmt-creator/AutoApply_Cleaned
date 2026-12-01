import unittest

from app import accounts, db, mailbox, workday_flow
from app.ats import workday


class WorkdayTest(unittest.TestCase):
    def test_url_parsing(self):
        host, tenant, site, path = workday.parse_url(
            "https://exampletenant.wd1.myworkdayjobs.com/en-US/ExampleCareers/job/Remote/Consultant_R10001/apply")
        self.assertEqual((host, tenant, site, path),
                         ("exampletenant.wd1.myworkdayjobs.com", "exampletenant", "ExampleCareers",
                          "Remote/Consultant_R10001"))
        with self.assertRaises(workday.Unsupported):
            workday.parse_url("https://example.com/job/1")

    def test_password_meets_workday_rules_and_account_is_reused(self):
        pw = accounts.generate_password()
        self.assertTrue(any(c.isupper() for c in pw) and any(c.islower() for c in pw)
                        and any(c.isdigit() for c in pw) and len(pw) >= 12)
        conn = db.connect(":memory:")
        a = accounts.create(conn, "x.wd1.myworkdayjobs.com", "workday", "X", "alex+apply@example.org")
        b = accounts.create(conn, "x.wd1.myworkdayjobs.com", "workday", "X", "alex+apply@example.org")
        self.assertEqual(a["password"], b["password"])
        conn.close()

    def test_profile_spelled_the_workday_way(self):
        p = workday_flow.workday_profile({"address": {"state": "CO", "country": "United States"},
                                          "contact": {"phone": "202-555-0142"}})
        self.assertEqual(p["address"]["state"], "Colorado")
        self.assertEqual(p["address"]["country"], "United States of America")
        self.assertEqual(p["contact"]["phone"], "2025550142")

    def test_workday_rules(self):
        rule = workday_flow._workday_rule
        self.assertEqual(rule({"label": "Phone Device Type", "aid": "phoneType",
                               "options": ["Landline", "Mobile"]}, {}), "Mobile")
        self.assertEqual(rule({"label": "Have you previously worked for this organization?",
                               "aid": "candidateIsPreviousWorker", "options": ["Yes", "No"]}, {}), "No")

    def test_terms_checkbox_only_agreed_when_allowed(self):
        f = {"token": "aa1", "aid": "termsAndConditions--acceptTermsAndAgreements",
             "label": "I agree", "type": "boolean", "required": True, "section": "", "options": []}
        on = workday_flow.to_field(f, "applyFlowVoluntaryDisclosuresPage", True)
        off = workday_flow.to_field(f, "applyFlowVoluntaryDisclosuresPage", False)
        self.assertEqual((on.type, [o.label for o in on.options]), ("consent", ["I agree"]))
        self.assertEqual(off.options, [])


if __name__ == "__main__":
    unittest.main()


class UnknownScreenTest(unittest.TestCase):
    """A half-loaded screen after earlier ones is waited out, not handed off."""

    def run_states(self, states):
        from unittest.mock import MagicMock, patch
        from app.ats.base import FormSchema
        page = MagicMock()
        page.inner_text.return_value = "Workday confirmation"
        page.locator.return_value.count.return_value = 0
        schema = FormSchema(ats="workday", company="Co", title="Role", apply_url="https://x/apply", url="https://x", live=True,
                            fields=[], meta={"posting_url": "https://x", "host": "x"})
        ctx = workday_flow.Context(conn=None, profile={}, plan_page=None, resume_path="", dry_run=False)
        with patch.object(workday_flow, "_state", side_effect=states), \
                patch.object(workday_flow, "settle"), patch.object(workday_flow, "snapshot"), \
                patch.object(workday_flow, "click_by_choice", return_value=False), \
                patch.object(workday_flow, "Solver") as solver:
            solver.return_value.wait.return_value = True
            return workday_flow.run(page, schema, ctx)

    def test_second_loading_stretch_is_waited_out(self):
        res = self.run_states(["unknown"] * 4 + ["site_error"] + ["unknown"] * 6 + ["confirmed"])
        self.assertEqual(res.outcome, "submitted")

    def test_a_screen_that_never_loads_still_hands_off(self):
        res = self.run_states(["unknown"] * 20)
        self.assertEqual(res.outcome, "handed_off")


class HalfMadeAccountTest(unittest.TestCase):
    """A saved account the site never accepted is signed up again, not signed
    in to."""

    def test_half_made_account_signs_up_again_with_its_password(self):
        from unittest.mock import MagicMock, patch
        from app.ats.base import FormSchema
        conn = db.connect(":memory:")
        acct = accounts.create(conn, "x.wd1.myworkdayjobs.com", "workday", "Co", "applicant@example.org")
        page = MagicMock()
        page.inner_text.return_value = ""
        schema = FormSchema(ats="workday", company="Co", title="Role", apply_url="u", url="u", live=True,
                            fields=[], meta={"posting_url": "u", "host": "x.wd1.myworkdayjobs.com"})
        mails = []
        ctx = workday_flow.Context(conn=conn, profile={"contact": {"email": "applicant@example.org"}}, plan_page=None,
                                   resume_path="", wait_mail=lambda *a: mails.append(a) or {"link": "https://x/activate/1"})
        with patch.object(workday_flow, "_open_sign_up", return_value=True), \
                patch.object(workday_flow, "_sign_in") as sign_in, patch.object(workday_flow, "_press"), \
                patch.object(workday_flow, "settle"), patch.object(workday_flow, "_errors", return_value=[]), \
                patch.object(workday_flow, "_visible", return_value=False):
            workday_flow._account(page, schema, ctx, workday_flow.Result("failed"))
        sign_in.assert_not_called()
        page.locator.return_value.first.fill.assert_any_call(acct["password"])
        self.assertEqual(len(mails), 1)              # activation link looked for, though the page said nothing
        page.goto.assert_any_call("https://x/activate/1", wait_until="domcontentloaded", timeout=60000)
        self.assertEqual(accounts.get(conn, "x.wd1.myworkdayjobs.com")["status"], "verified")


class PasswordResetTest(unittest.TestCase):
    """An account made outside AutoApply gets its password
    reset from the inbox instead of handing off."""

    def setUp(self):
        from unittest.mock import MagicMock
        from app.ats.base import FormSchema
        self.conn = db.connect(":memory:")
        self.host = "x.wd1.myworkdayjobs.com"
        self.old = accounts.create(self.conn, self.host, "workday", "Co", "applicant@example.org")["password"]
        self.page = MagicMock()
        self.schema = FormSchema(ats="workday", company="Co", title="Role", apply_url="u", url="u", live=True,
                                 fields=[], meta={"posting_url": "u", "host": self.host})
        self.mails = []

    def reset(self, mail, errors_after=()):
        from unittest.mock import patch
        ctx = workday_flow.Context(conn=self.conn, profile={"contact": {"email": "applicant@example.org"}}, plan_page=None,
                                   resume_path="", wait_mail=lambda *a, **k: self.mails.append(k) or mail)
        with patch.object(workday_flow, "_click_named", return_value=True), \
                patch.object(workday_flow, "_sign_in"), patch.object(workday_flow, "settle"), \
                patch.object(workday_flow, "_visible", return_value=bool(errors_after)), \
                patch.object(workday_flow, "_errors", return_value=list(errors_after)):
            return workday_flow._reset_password(self.page, self.schema, ctx, accounts.get(self.conn, self.host))

    def test_reset_link_sets_and_saves_a_new_password(self):
        ok = self.reset({"link": f"https://{self.host}/passwordreset/1"})
        self.assertTrue(ok)
        acct = accounts.get(self.conn, self.host)
        self.assertNotEqual(acct["password"], self.old)
        self.assertEqual(acct["status"], "verified")
        self.assertIs(self.mails[0]["link_pattern"], mailbox.RESET_LINK)
        self.page.goto.assert_any_call(f"https://{self.host}/passwordreset/1",
                                       wait_until="domcontentloaded", timeout=60000)

    def test_no_reset_email_keeps_the_old_password(self):
        self.assertFalse(self.reset(None))
        self.assertEqual(accounts.get(self.conn, self.host)["password"], self.old)

    def test_reset_runs_once_per_run(self):
        from unittest.mock import patch
        ctx = workday_flow.Context(conn=self.conn, profile={}, plan_page=None, resume_path="",
                                   wait_mail=lambda *a, **k: {"link": "https://x/r"})
        with patch.object(workday_flow, "_click_named", return_value=True),                 patch.object(workday_flow, "settle"), patch.object(workday_flow, "_shot"):
            acct = accounts.get(self.conn, self.host)
            self.assertTrue(workday_flow._reset_password(self.page, self.schema, ctx, acct))
            self.assertFalse(workday_flow._reset_password(self.page, self.schema, ctx, acct))

    def test_silent_sign_up_with_no_email_falls_back_to_reset(self):
        from unittest.mock import patch
        ctx = workday_flow.Context(conn=self.conn, profile={"contact": {"email": "applicant@example.org"}}, plan_page=None,
                                   resume_path="", wait_mail=lambda *a, **k: None)
        with patch.object(workday_flow, "_open_sign_up", return_value=True), \
                patch.object(workday_flow, "_fill_sign_up"), patch.object(workday_flow, "_shot"), \
                patch.object(workday_flow, "settle"), patch.object(workday_flow, "_errors", return_value=[]), \
                patch.object(workday_flow, "_visible", return_value=False), \
                patch.object(workday_flow, "_reset_password", return_value=True) as reset:
            workday_flow._account(self.page, self.schema, ctx, workday_flow.Result("failed"))
        reset.assert_called_once()

    def test_reset_link_must_be_on_the_site(self):
        mails = [{"date": "2099-01-01T00:00:00", "from_addr": "x@otp.workday.com", "subject": "Reset",
                  "body": "", "links": ["https://evil.example/passwordreset/1",
                                        f"https://{self.host}/passwordreset/2"]}]
        got = mailbox.wait_for_verification(self.host, "2026-01-01T00:00:00", alias="applicant@example.org", timeout_s=0,
                                            fetch_fn=lambda *a, **k: mails, link_pattern=mailbox.RESET_LINK)
        self.assertEqual(got, {"link": f"https://{self.host}/passwordreset/2"})
