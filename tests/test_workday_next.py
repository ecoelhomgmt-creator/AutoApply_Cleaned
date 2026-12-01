import unittest
from unittest.mock import MagicMock, patch

from app import workday_flow


def _page(results):
    page = MagicMock()
    answers = iter(results)

    def wait(*a, **k):
        r = next(answers)
        if isinstance(r, Exception):
            raise r
        return MagicMock(json_value=lambda: r)
    page.wait_for_function.side_effect = wait
    return page


class NextTest(unittest.TestCase):
    def run_next(self, page):
        with patch.object(workday_flow, "_state", return_value="applyFlowMyInfoPage"), \
                patch.object(workday_flow, "_press", return_value="button"):
            workday_flow._next(page, lambda m: None)

    def test_presses_again_when_the_first_click_did_nothing(self):
        page = _page([TimeoutError("Timeout 20000ms exceeded"), "applyFlowMyExperiencePage"])
        self.run_next(page)
        self.assertEqual(page.wait_for_function.call_count, 2)
        page.evaluate.assert_called_once()

    def test_hands_off_when_it_still_does_not_move(self):
        page = _page([TimeoutError("Timeout 20000ms exceeded"), TimeoutError("Timeout 15000ms exceeded")])
        with self.assertRaises(workday_flow.HandOff):
            self.run_next(page)

    def test_no_second_press_after_a_validation_alert(self):
        page = _page(["error"])
        with patch.object(workday_flow, "_errors", return_value=["Required"]), self.assertRaises(workday_flow.HandOff):
            self.run_next(page)
        page.evaluate.assert_not_called()


if __name__ == "__main__":
    unittest.main()
