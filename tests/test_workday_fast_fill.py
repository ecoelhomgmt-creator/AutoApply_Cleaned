"""Workday text fields set in one call (local Chromium, React-style inputs)."""
import unittest

from app import db, workday_flow, workday_memory
from app.ats.base import Field, FormSchema, Option
from app.planner import Answer, Plan

# React-style inputs: a value assigned directly is reverted on input; only the
# native setter registers (same trick as tests/test_fast_fill.py).
PAGE = """<!doctype html><html><body><div data-automation-id="applyFlowMyInfoPage">
 <div data-automation-id="formField-addressLine1"><label>Address Line 1*</label><input data-react></div>
 <div data-automation-id="formField-city"><label>City*</label><input data-react></div>
 <div data-automation-id="formField-why"><label>Why us?*</label><textarea data-react></textarea></div>
 <div data-automation-id="formField-candidateIsPreviousWorker"><legend>Have you previously worked here?*</legend>
   <input type="radio" id="y" name="p"><label for="y">Yes</label>
   <input type="radio" id="n" name="p"><label for="n">No</label></div>
</div><script>
window.state = {}; window.inputs = 0;
document.querySelectorAll('[data-react]').forEach(el => {
  const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
  const d = Object.getOwnPropertyDescriptor(proto, 'value');
  let tracker = '';
  Object.defineProperty(el, 'value', {configurable: true, get() { return d.get.call(this); },
    set(v) { tracker = String(v); d.set.call(this, v); }});
  el.addEventListener('input', () => {
    window.inputs++;
    const now = d.get.call(el);
    if (now === tracker) { d.set.call(el, state[el.closest('[data-automation-id]').dataset.automationId] || ''); return; }
    tracker = now; state[el.closest('[data-automation-id]').dataset.automationId] = now;
  });
});
</script></body></html>"""


class WorkdayBatchTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from playwright.sync_api import sync_playwright
            cls.pw = sync_playwright().start()
            cls.browser = cls.pw.chromium.launch(headless=True)
        except Exception:
            raise unittest.SkipTest("local Chromium not installed")

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()

    def test_page_text_answers_go_in_one_call_and_radios_still_click(self):
        page = self.browser.new_page()
        page.set_content(PAGE)
        values = {"Address Line 1": "123 Example Street", "City": "Boulder", "Why us?": "Fit.\nScope."}
        planned = []

        def plan_page(s):
            planned.append([f.label for f in s.fields])
            return Plan(answers=[Answer(f.id, f.label, f.type, f.kind, values[f.label], "model", True)
                                 for f in s.fields])
        ctx = workday_flow.Context(conn=None, profile={"contact": {}, "address": {}}, plan_page=plan_page,
                                   resume_path="")
        res = workday_flow.Result("failed")
        schema = FormSchema(ats="workday", url="u", apply_url="u", live=True)
        workday_flow.fill_page(page, "applyFlowMyInfoPage", ctx, schema, res)
        state = page.evaluate("() => window.state")
        self.assertEqual(state, {"formField-addressLine1": "123 Example Street", "formField-city": "Boulder",
                                 "formField-why": "Fit.\nScope."})
        self.assertTrue(page.is_checked("#n"))                     # previous worker: No, by rule
        self.assertEqual(res.errors, [])
        self.assertEqual(len(planned), 1)                          # filled ones aren't re-planned
        page.close()


class FollowUpQuestionTest(unittest.TestCase):
    HOST = "x.wd5.myworkdayjobs.com"
    ALWAYS = Field(id="a", label="Need sponsorship?", type="select",
                   options=[Option("Yes", "Yes"), Option("No", "No")])
    FOLLOW = Field(id="b", label="If yes, explain", type="textarea")

    def setUp(self):
        self.conn = db.connect(":memory:")

    def tearDown(self):
        self.conn.close()

    def apply(self, *fields):
        """One application whose wizard shows these fields (one page planned twice)."""
        p = workday_memory.planner(self.conn, self.HOST, {}, lambda s: Plan())
        p(FormSchema(ats="workday", url="", apply_url="", live=True, fields=list(fields)))
        p(FormSchema(ats="workday", url="", apply_url="", live=True, fields=list(fields)))

    def labels(self):
        return [f.label for f in workday_memory.known(self.conn, self.HOST, always=True)]

    def test_follow_up_shown_once_is_not_pre_answered(self):
        self.apply(self.ALWAYS, self.FOLLOW)
        self.assertEqual(sorted(self.labels()), ["If yes, explain", "Need sponsorship?"])
        self.apply(self.ALWAYS)
        self.assertEqual(self.labels(), ["Need sponsorship?"])    # follow-up stays live
        self.apply(self.ALWAYS, self.FOLLOW)
        self.assertEqual(self.labels(), ["Need sponsorship?"])

    def test_page_planned_twice_counts_once(self):
        self.apply(self.ALWAYS)
        seen = self.conn.execute("SELECT seen FROM workday_questions").fetchone()[0]
        apps = self.conn.execute("SELECT applications FROM workday_sites").fetchone()[0]
        self.assertEqual((seen, apps), (1, 1))


if __name__ == "__main__":
    unittest.main()
