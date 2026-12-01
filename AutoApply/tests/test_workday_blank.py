import unittest
from unittest.mock import MagicMock, patch

from app import workday_flow
from app.ats.base import FormSchema


class BlankRequiredTest(unittest.TestCase):
    def test_blank_required_lists_only_empty_required(self):
        page = MagicMock()
        page.evaluate.return_value = [
            {"label": "Phone Device Type", "required": True, "value": ""},
            {"label": "Email", "required": True, "value": "a@b.c"},
            {"label": "Middle Name", "required": False, "value": ""}]
        self.assertEqual(workday_flow.blank_required(page, "applyFlowMyInfoPage"), ["Phone Device Type"])

    def test_blank_required_retries_then_names_it_on_next(self):
        schema = FormSchema(ats="workday", url="u", apply_url="u", live=True, title="t",
                            company="Example Systems", location="", description_html="", fields=[],
                            meta={"posting_url": "https://x.wd5.myworkdayjobs.com/s/job/1"})
        ctx = workday_flow.Context(conn=None, profile={}, plan_page=None, resume_path="r.pdf", dry_run=True)
        states = iter(["applyFlowMyInfoPage", "applyFlowReviewPage"])
        fills = []
        with patch.object(workday_flow, "Solver"), \
                patch.object(workday_flow, "_state", side_effect=lambda *a, **k: next(states)), \
                patch.object(workday_flow, "fill_page",
                             side_effect=lambda *a, **k: fills.append(k.get("required_only", False))), \
                patch.object(workday_flow, "blank_required", return_value=["Phone Device Type"]), \
                patch.object(workday_flow, "_empty_review", return_value=None), \
                patch.object(workday_flow, "_next") as nxt:
            res = workday_flow.run(MagicMock(), schema, ctx)
        self.assertEqual(fills, [False, True])
        self.assertIn("required still blank: Phone Device Type", nxt.call_args[0][2])
        self.assertEqual(res.outcome, "dry_run")


if __name__ == "__main__":
    unittest.main()
