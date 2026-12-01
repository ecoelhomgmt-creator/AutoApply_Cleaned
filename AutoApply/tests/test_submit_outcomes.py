import unittest

from app import executor
from app.planner import Answer


def ans(label, value="x", ftype="text"):
    return Answer(question_id=label.lower(), question_text=label, field_type=ftype, kind="text", value=value,
                  source="profile")


class SubmitOutcomeTest(unittest.TestCase):
    """Recognize unsuccessful submission messages."""

    def test_banners(self):
        self.assertTrue(executor.CAPTCHA_PENDING.search("Please complete the reCAPTCHA and resubmit your application."))
        self.assertTrue(executor.SPAM_BLOCK.search("Your application submission was flagged as possible spam."))
        self.assertTrue(executor.ALREADY_APPLIED.search(
            "As you have applied for this position in the last 90 days, you cannot submit"))
        self.assertFalse(executor.ALREADY_APPLIED.search("Have you previously applied for employment with Example Labs?"))

    def test_rejected_submit_names_the_field_to_retype(self):
        body = "Your form needs corrections\nMissing entry for required field: Email\nName\nEmail"
        errs = executor._form_errors(None, body)
        self.assertIn("Email", errs)
        named = executor._named_fields(errs, [ans("Name"), ans("Email"), ans("Resume", "/r.pdf", "file")], "ashby")
        self.assertEqual([a.question_text for a in named], ["Email"])


if __name__ == "__main__":
    unittest.main()


class HumanPaceTest(unittest.TestCase):
    """Exercise configured pacing for supported forms."""

    def test_pace_only_on_listed_sites(self):
        from app import applier
        prof = {"preferences": {"human_pace_ats": ["ashby"], "human_typing_ms": 100, "human_min_form_seconds": 80}}
        self.assertEqual(applier._pace(prof, "ashby"), {"typing_ms": 100.0, "min_seconds": 80.0, "mouse": True})
        prof["preferences"]["human_mouse"] = False
        self.assertFalse(applier._pace(prof, "ashby")["mouse"])
        self.assertIsNone(applier._pace(prof, "greenhouse"))

    def test_cursor_curves_to_the_target_in_many_steps(self):
        from unittest.mock import MagicMock
        page = MagicMock()
        executor._curve_to(page, 600, 400)
        moves = [c.args for c in page.mouse.move.call_args_list]
        self.assertGreaterEqual(len(moves), 8)
        self.assertEqual(tuple(round(v) for v in moves[-1]), (600, 400))

    def test_lingers_until_the_form_has_been_open_long_enough(self):
        import time
        from unittest.mock import MagicMock, patch
        page, btn = MagicMock(), MagicMock()
        clock = [1000.0]
        page.wait_for_timeout.side_effect = lambda ms: clock.__setitem__(0, clock[0] + ms / 1000)
        with patch.object(executor.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(executor, "wait"):
            executor._linger(page, btn, opened_at=1000.0 - 30, min_seconds=90)
        self.assertGreaterEqual(clock[0] - (1000.0 - 30), 90)
        btn.hover.assert_called_once()


class NameBoxTest(unittest.TestCase):
    """A combined name field requires the full name."""

    def test_one_box_for_both_names_is_the_full_name(self):
        from app import planner
        from app.ats.base import Field
        for label in ("First and last name", "Legal first name and legal last name"):
            f = Field(id="n", type="text", label=label, kind="custom", required=True, options=[])
            self.assertEqual(planner._name_kind(f), "full_name", label)
        self.assertEqual(planner._name_kind(Field(id="n", type="text", label="Last name", kind="custom", required=True, options=[])),
                         "last_name")
