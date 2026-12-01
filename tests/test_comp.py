import unittest

from app import comp, planner
from app.ats.base import Field

PROFILE = {"preferences": {"salary_min": 95000, "salary_ask": 100000, "years_experience": 4,
                           "min_base_with_commission": 85000}}
RANGE = "The base salary range for this role is $100,000 - $140,000."


def job(title="Implementation Consultant", text=RANGE, fit=60, **extra):
    return {"title": title, "description": text, "fit_score": fit, **extra}


class CompTest(unittest.TestCase):
    def test_midpoint_for_a_plain_mid_level_fit(self):
        a = comp.ask(job(), PROFILE)
        self.assertEqual((a["base"], a["total"]), (120000, None))

    def test_scope_and_fit_move_the_ask_up(self):
        plain = comp.ask(job(), PROFILE)["base"]
        bigger = comp.ask(job("Senior Implementation Consultant",
                              RANGE + " Up to 40% travel. 3+ years of experience.", fit=80), PROFILE)
        self.assertGreater(bigger["base"], plain)
        self.assertLessEqual(bigger["base"], 140000)

    def test_stretch_and_weak_fit_move_it_down_but_not_below_minimum(self):
        a = comp.ask(job(text="Base $80,000 - $130,000. 8+ years required.", fit=30), PROFILE)
        self.assertEqual(a["base"], 95000)
        self.assertIn("raised to your minimum $95,000", a["why"])

    def test_no_range_scales_your_own_ask(self):
        self.assertEqual(comp.ask(job(text="No pay listed."), PROFILE)["base"], 100000)
        senior = comp.ask(job("Senior Consultant", text="No pay listed.", fit=80), PROFILE)
        self.assertGreater(senior["base"], 100000)

    def test_ote_range_gives_total_and_base(self):
        a = comp.ask(job("Account Manager", text="On-target earnings (OTE) $120,000 - $160,000 with commission."),
                     PROFILE)
        self.assertEqual(a["total"], 140000)
        self.assertEqual(a["base"], 100000)
        self.assertEqual(a["variable"], 40000)

    def test_index_salary_fields_count_as_a_range(self):
        self.assertEqual(comp.ask(job(text="No pay listed.", salary_max_k=92), PROFILE)["base"], 95000)
        self.assertEqual(comp.ask(job(text="No pay listed.", salary_min_k=100, salary_max_k=140), PROFILE)["base"],
                         120000)

    def test_ashby_commission_range_is_ote(self):
        a = comp.ask(job(text="Compensation: $140K – $210K • Offers Commission • Multiple Ranges."), PROFILE)
        self.assertEqual((a["total"], a["base"]), (175000, 125000))

    def test_senior_associate_is_not_senior(self):
        _, why = comp.position(job("Senior Associate Account Executive"), PROFILE)
        self.assertFalse(any("senior role" in w for w in why))

    def test_planner_picks_base_or_total_by_question(self):
        j = job("Account Manager", text=RANGE + " Plus commission; quota-carrying.")
        base = planner._rule(Field("s", "Desired base salary", "text"), PROFILE, j)
        total = planner._rule(Field("t", "Expected total compensation (OTE)", "text"), PROFILE, j)
        self.assertEqual(base, str(comp.ask(j, PROFILE)["base"]))
        self.assertEqual(total, str(comp.ask(j, PROFILE)["total"]))

    def test_fixed_mode_keeps_the_old_answer(self):
        p = {"preferences": {**PROFILE["preferences"], "salary_ask_mode": "fixed"}}
        self.assertEqual(planner._rule(Field("s", "Desired salary", "text"), p, job(text="No pay listed.")), "100000")


if __name__ == "__main__":
    unittest.main()
