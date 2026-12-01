import unittest
from unittest.mock import MagicMock, patch

from app import db, executor
from app.ats.base import FormSchema
from app.planner import Plan
import worker


class LocalBrowserTest(unittest.TestCase):
    def test_stale_cloud_preferences_still_open_only_local_browser(self):
        browser = worker.Browser()
        context = MagicMock()
        context.pages = []
        prefs = {"preferences": {"browser": "browserbase"}}
        with patch.object(browser, "_chrome", return_value=context) as chrome, \
                patch.object(browser, "_playwright") as playwright:
            self.assertIs(browser.page(prefs, "lever"), context.new_page.return_value)
            chrome.assert_called_once()
            playwright.assert_not_called()
        self.assertIsNone(browser.live_view())
        self.assertFalse(browser.uses_browserbase(prefs))

    def test_helper_has_a_separate_local_browser_profile(self):
        browser = worker.Browser()
        playwright = MagicMock()
        with patch.object(db, "WORKER", "w2"), \
                patch.object(browser, "_playwright", return_value=playwright):
            browser._chrome()
        path = playwright.chromium.launch_persistent_context.call_args.args[0]
        self.assertTrue(path.endswith("-w2"))

    def test_cloud_solver_console_events_are_not_registered(self):
        page = MagicMock()
        solver = executor.Solver(page)
        page.on.assert_not_called()
        self.assertTrue(solver.wait(page, 0))

    def test_captcha_response_parks_the_local_tab_for_a_person(self):
        page = MagicMock(url="https://example.test/apply")
        page.locator.return_value.count.return_value = 1
        page.inner_text.return_value = "Please complete the captcha and resubmit"
        schema = FormSchema(ats="lever", url="u", apply_url="u", live=True)
        with patch.object(executor, "_open"), \
                patch.dict(executor.SUBMIT, {"lever": ["button"]}):
            result = executor.run(page, schema, Plan(), dry_run=False)
        self.assertEqual(result.outcome, "handed_off")
        self.assertEqual(result.hold, "bot_check")
        self.assertTrue(result.captcha_miss)
