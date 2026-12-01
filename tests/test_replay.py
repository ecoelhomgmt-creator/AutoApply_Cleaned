import os
import tempfile
import unittest

from app import replay, workday_flow

# A small My Information screen: stylesheet-hidden field, a dropdown whose
# choices only exist once opened, a radio group, typed personal details.
PAGE = """<!doctype html><html><head><style>.gone{display:none}</style></head><body>
<div data-automation-id="applyFlowMyInfoPage">
 <div data-automation-id="formField-legalName--firstName"><label>Given Name(s)*</label>
   <input type="text" value="Alex"></div>
 <div data-automation-id="formField-emailAddress"><label>Email Address*</label>
   <input type="text" value="alex.morgan@example.com"></div>
 <div data-automation-id="formField-phoneType"><label>Phone Device Type*</label>
   <button aria-haspopup="listbox">Select One</button></div>
 <div data-automation-id="formField-candidateIsPreviousWorker"><legend>Have you previously worked for Example Systems?*</legend>
   <input type="radio" id="y" name="p"><label for="y">Yes</label>
   <input type="radio" id="n" name="p"><label for="n">No</label></div>
 <div class="gone" data-automation-id="formField-secret"><label>Hidden*</label><input type="text"></div>
 <button data-automation-id="pageFooterNextButton">Save and Continue</button>
</div><script>window.x = 1</script></body></html>"""


def chromium():
    try:
        from playwright.sync_api import sync_playwright
        p = sync_playwright().start()
        return p, p.chromium.launch(headless=True)
    except Exception:
        return None, None


class ReplayTest(unittest.TestCase):
    def test_snapshot_then_offline_replay(self):
        pw, browser = chromium()
        if browser is None:
            self.skipTest("local Chromium not installed")
        try:
            page = browser.new_page()
            page.set_content(PAGE)
            # What a live run does: read fields, keep dropdown choices, save the screen.
            for f in page.evaluate(workday_flow._READ_JS, workday_flow.A("applyFlowMyInfoPage")):
                if f["aid"] == "phoneType":
                    page.evaluate("""t => document.querySelector(`[data-aa="${t}"]`)
                        .setAttribute('data-snap-options', JSON.stringify(['Mobile', 'Landline']))""", f["token"])
            with tempfile.TemporaryDirectory() as d:
                ctx = workday_flow.Context(conn=None, profile={}, plan_page=None, resume_path="",
                                           snapshot_dir=d, redact=["Alex", "alex.morgan@example.com"])
                workday_flow.snapshot(page, ctx, 3, "applyFlowMyInfoPage")
                path = os.path.join(d, "03-applyFlowMyInfoPage.html")
                with open(path, encoding="utf-8") as f:
                    html = f.read()
                self.assertNotIn("Alex", html)
                self.assertNotIn("alex.morgan", html)
                self.assertNotIn("<script", html)

                prof = {"contact": {"first_name": "Alex", "last_name": "Morgan", "email": "e@example.com",
                                    "phone": "202-555-0142"}, "address": {}, "preferences": {}}
                r = replay.check(page, html, prof, {})
        finally:
            browser.close()
            pw.stop()
        self.assertEqual(r["state"], "applyFlowMyInfoPage")
        self.assertEqual(r["fields"], 4)                         # the hidden one stays hidden
        self.assertEqual(r["answered"]["Phone Device Type"], "rule")       # choices came along
        self.assertEqual(r["answered"]["Have you previously worked for Example Systems?"], "rule")
        self.assertEqual(r["problems"], [])


if __name__ == "__main__":
    unittest.main()
