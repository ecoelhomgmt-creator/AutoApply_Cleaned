import unittest

from app import db, discover, mailbox, match, planner
from app.ats.base import Field

PREFS = {"desired_titles": ["Partner Account Manager"], "salary_min": 100000, "min_ote": 120000,
         "title_match": "off"}


class OteTest(unittest.TestCase):
    def job(self, description):
        return {"title": "Partner Account Manager", "company": "X", "location": "Remote",
                "description": description}

    def test_ote_reads_stated_figures(self):
        self.assertEqual(discover.ote_from_text("The OTE for this role is $140,000."), 140000)
        self.assertEqual(discover.ote_from_text("On-target earnings $120K - $150K"), 150000)
        self.assertIsNone(discover.ote_from_text("Base salary $90,000 - $95,000"))

    def test_sales_role_passes_floor_on_ote(self):
        prof = {"preferences": PREFS}
        ok, _ = discover.prefilter(self.job("Base $80,000 - $90,000. OTE is $140,000."), prof)
        self.assertTrue(ok)
        ok, why = discover.prefilter(self.job("Base $80,000 - $90,000. OTE is $110,000."), prof)
        self.assertFalse(ok)
        self.assertIn("below minimum", why)


class TitleAndTerritoryTest(unittest.TestCase):
    PROF = {"address": {"zip": "80301"},
            "preferences": {"desired_titles": ["Technical Consultant", "Partner Account Manager"],
                            "title_match": "all_words", "work_type": ["remote"],
                            "commute_origin_zip": "80301", "search_radius_miles": 50}}

    def check(self, title, location="Remote"):
        return discover.prefilter({"title": title, "company": "X", "location": location}, self.PROF)[0]

    def test_all_words(self):
        self.assertTrue(self.check("Senior Technical Consultant, Mid-Market"))
        self.assertFalse(self.check("Technical Program Manager"))
        self.assertTrue(self.check("Partner Account Managers"))

    def test_assistant_vice_president_is_not_an_executive(self):
        prof = {**self.PROF, "preferences": {**self.PROF["preferences"],
                                             "desired_titles": ["Wealth Advisor"],
                                             "excluded_title_terms": ["vice president"]}}
        check = lambda t: discover.prefilter({"title": t, "company": "X", "location": "Remote"}, prof)[0]
        self.assertTrue(check("Associate Vice President, Focus Team - Wealth Advisor"))
        self.assertTrue(check("Assistant Vice President, Wealth Advisor"))
        self.assertFalse(check("Vice President, Wealth Advisor"))

    def test_territory_roles_must_be_in_radius(self):
        self.assertFalse(self.check("Partner Account Manager - Atlanta", "Atlanta, GA Remote"))
        self.assertTrue(self.check("Partner Account Manager - Denver", "Denver, CO Remote"))
        # The place is in the title only, or the location names one state.
        self.assertFalse(self.check("Partner Account Manager - Reno", "United States, Remote"))
        self.assertFalse(self.check("Partner Account Manager- Bronx", "United States, Remote"))
        self.assertFalse(self.check("Partner Account Manager - Buffalo NY", "United States, Remote"))
        self.assertFalse(self.check("Technical Consultant", "Remote, California"))
        self.assertFalse(self.check("Technical Consultant", "Oklahoma City, OK, Remote"))
        self.assertTrue(self.check("Technical Consultant", "Remote, Colorado"))
        self.assertTrue(self.check("Technical Consultant", "New York City (Remote)"))
        self.assertFalse(self.check("Technical Consultant", "IN - Haryana - Remote"))
        self.assertTrue(self.check("Technical Consultant", "US - Remote"))
        self.assertFalse(self.check("Technical Consultant", "Remote in Scottsdale, AZ"))
        # Not places, or hubs in several states: a national remote role.
        self.assertTrue(self.check("Technical Consultant - Mid-Market", "Remote"))
        self.assertTrue(self.check("Technical Consultant", "United States, Remote"))
        self.assertTrue(self.check("Technical Consultant", "Remote, Atlanta, GA, Orlando, FL"))
        prof = {**self.PROF, "preferences": {**self.PROF["preferences"], "territory_roles_in_radius": False}}
        self.assertTrue(discover.prefilter({"title": "Partner Account Manager - Atlanta", "company": "X",
                                            "location": "Atlanta, GA Remote"}, prof)[0])


class EmploymentTest(unittest.TestCase):
    PROFILE = {"work_authorization": {"currently_employed": False}, "preferences": {},
               "experience": [{"company": "Example Systems", "title": "Implementation Specialist"}]}

    def rule(self, label, required=False, ftype="text", options=()):
        from app.ats.base import Option
        f = Field(id="q", label=label, type=ftype, required=required,
                  options=[Option(o, o) for o in options])
        return planner._rule(f, self.PROFILE, {})

    def test_not_employed(self):
        self.assertIsNone(self.rule("Current company"))
        self.assertEqual(self.rule("Current employer", required=True), "Not currently employed")
        self.assertEqual(self.rule("Most recent employer"), "Example Systems")
        self.assertFalse(self.rule("Are you currently employed?", ftype="select", options=("Yes", "No")))


class ScoringTest(unittest.TestCase):
    PROF = {"preferences": {"years_experience": 4, "salary_min": 100000, "min_ote": 120000,
                            "min_base_with_commission": 80000}}

    def rubric(self, **kw):
        r = {"role_match": 4, "domain_match": 3, "years_required": 0, "years_strictness": "none",
             "requirements": [], "active_license_required": False,
             "matches_past_rejection": False, "seniority": "mid",
             "base_max": 0, "total_comp_max": 0, "variable_pay": "unknown"}
        return {**r, **kw}

    def test_strong_match_scores_high(self):
        self.assertEqual(match.combine(self.rubric(), self.PROF), 90)

    def test_equal_gaps_cost_equal_points(self):
        senior = match.combine(self.rubric(role_match=3, domain_match=1, seniority="senior",
                                           years_required=5, years_strictness="preferred"), self.PROF)
        self.assertEqual(senior, 30 + 27 + 8 - 3 - 10)
        missing = [{"text": "x", "required": True, "status": "missing"}] * 5
        self.assertEqual(match.combine(self.rubric(requirements=missing), self.PROF), 90 - 35)
        self.assertEqual(match.combine(self.rubric(active_license_required=True), self.PROF), 65)

    def test_years_penalty_off_without_years(self):
        r = self.rubric(years_required=10, years_strictness="required")
        self.assertEqual(match.combine(r, {"preferences": {}}), 90)
        self.assertEqual(match.combine(r, self.PROF), 90 - 24)

    def test_weights_are_editable(self):
        prof = {"preferences": {**self.PROF["preferences"], "score_weights": {"senior": 0}}}
        self.assertEqual(match.combine(self.rubric(seniority="senior"), prof), 90)

    def test_pay(self):
        base = self.rubric(role_match=3, domain_match=2)        # 73 before pay
        # $85k base with commission: fine; strong OTE earns points.
        self.assertEqual(match.combine({**base, "base_max": 85000, "variable_pay": "commission"}, self.PROF), 73)
        self.assertEqual(match.combine({**base, "base_max": 85000, "total_comp_max": 140000,
                                        "variable_pay": "commission"}, self.PROF), 81)
        # $85k base and nothing on top: below the salary minimum.
        # $85k base and a bonus: below the salary minimum, bonus adds a little.
        self.assertEqual(match.combine({**base, "base_max": 85000, "variable_pay": "bonus"}, self.PROF), 51)
        self.assertEqual(match.combine({**base, "base_max": 70000, "variable_pay": "incentive"}, self.PROF), 48)
        self.assertEqual(match.combine(base, self.PROF), 73)    # pay not stated: no change


    def test_where_and_for_whom(self):
        base = self.rubric(role_match=3, domain_match=2)        # 73
        self.assertEqual(match.combine({**base, "work_arrangement": "remote"}, self.PROF), 83)
        self.assertEqual(match.combine({**base, "work_arrangement": "hybrid", "local": True}, self.PROF), 78)
        self.assertEqual(match.combine({**base, "work_arrangement": "hybrid"}, self.PROF), 73)
        self.assertEqual(match.combine({**base, "equity": True}, self.PROF), 76)
        self.assertEqual(match.combine({**base, "employer_type": "bank"}, self.PROF), 58)

    def test_bonuses_never_rescue_a_poor_fit(self):
        off = self.rubric(role_match=4, domain_match=0)         # 66
        perks = {"work_arrangement": "remote", "equity": True, "base_max": 200000}
        self.assertEqual(match.combine({**off, **perks}, self.PROF), match.combine(off, self.PROF))


class CommissionFilterTest(unittest.TestCase):
    PROF = ScoringTest.PROF

    def check(self, description):
        return discover.prefilter({"title": "Relationship Manager", "company": "X", "location": "Remote",
                                   "description": description},
                                  {"preferences": {**self.PROF["preferences"], "work_type": ["remote"],
                                                   "desired_titles": ["Relationship Manager"],
                                                   "title_match": "all_words"}})[0]

    def test_lower_base_passes_with_commission(self):
        self.assertTrue(self.check("Base salary $70,000 - $85,000 plus commission."))
        self.assertFalse(self.check("Base salary $70,000 - $85,000 plus annual bonus."))
        self.assertFalse(self.check("Base salary $60,000 - $75,000 plus commission."))


class PersonIsolationTest(unittest.TestCase):
    def test_someone_else_never_reads_the_owners_mailbox(self):
        from unittest.mock import MagicMock, patch
        # A stand-in registry module: winreg exists only on Windows, and the
        # lookup is skipped entirely elsewhere.
        registry = MagicMock()
        registry.QueryValueEx.side_effect = OSError
        with patch.object(db, "PERSON", "other"), \
                patch.dict("os.environ", {"GMAIL_USER": "owner@example.com", "GMAIL_USER_OTHER": ""}), \
                patch.dict("sys.modules", {"winreg": registry}):
            self.assertFalse(mailbox._credential("GMAIL_USER"))
        with patch.object(db, "PERSON", ""), patch.dict("os.environ", {"GMAIL_USER": "owner@example.com"}):
            self.assertEqual(mailbox._credential("GMAIL_USER"), "owner@example.com")


class ProfileIsolationTest(unittest.TestCase):
    """The model subprocess is given no path to any profile file."""

    def test_llm_subprocess_strips_autoapply_path_vars(self):
        """The LLM CLI subprocess must not receive AUTOAPPLY_HOME / PROFILE / DB,
        so it cannot navigate to any profile file on disk."""
        import subprocess
        from unittest.mock import patch
        from app import llm

        captured_env = {}

        def fake_run(args, **kw):
            captured_env.update(kw.get("env") or {})
            return subprocess.CompletedProcess(args, 0, "", "")

        sentinel = {"AUTOAPPLY_HOME": "/some/path", "AUTOAPPLY_PROFILE": "/some/profile.yaml",
                    "AUTOAPPLY_DB": "/some/db", "PATH": "/usr/bin"}
        with patch.dict("os.environ", sentinel), \
                patch.object(llm.subprocess, "run", side_effect=fake_run):
            try:
                llm._run_cli(["echo"], "hi", "echo")
            except Exception:
                pass
        self.assertNotIn("AUTOAPPLY_HOME", captured_env)
        self.assertNotIn("AUTOAPPLY_PROFILE", captured_env)
        self.assertNotIn("AUTOAPPLY_DB", captured_env)
        self.assertIn("PATH", captured_env)


class MailMatchTest(unittest.TestCase):
    def test_short_company_names_need_sender_or_subject(self):
        conn = db.connect(":memory:")
        for jid, company in (("a", "PAR"), ("b", "Sample Partners")):
            conn.execute("INSERT INTO jobs (id, ats, url, company, title, status, dedup_key, discovered_at) "
                         "VALUES (?, 'history', '', ?, 'Role', 'applied_manually', ?, '2026-10-14')", (jid, company, jid))
        mail = {"from_addr": "recruiter@samplepartners.example", "from_name": "Taylor Example",
                "subject": "Phone Screen", "body": "on par with expectations"}
        self.assertEqual(mailbox.match_job(conn, mail), "b")


if __name__ == "__main__":
    unittest.main()
