"""Batched text fill and parse waits against a React-style form in local Chromium."""
import os
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from app import executor
from app.ats.base import FormSchema
from app.planner import Answer, Plan

# Inputs behave like React-controlled ones: a value assigned directly is
# reverted on the next input event; only the native setter registers. The
# resume upload calls a slow /parse, which then overwrites the email field
# (Ashby and Lever do this with the address on the resume).
FORM = """<!doctype html><html><body><form>
<input id="name" data-react>
<input id="email" data-react>
<textarea id="why" data-react></textarea>
<input id="short" data-react maxlength="5">
<input type="file" id="resume">
<button type="submit">Submit Application</button>
</form><script>
window.state = {};
document.querySelectorAll('[data-react]').forEach(el => {
  const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
  const d = Object.getOwnPropertyDescriptor(proto, 'value');
  let tracker = '';
  Object.defineProperty(el, 'value', {configurable: true, get() { return d.get.call(this); },
    set(v) { tracker = String(v); d.set.call(this, v); }});
  el.addEventListener('input', () => {
    const now = d.get.call(el);
    if (now === tracker) { d.set.call(el, state[el.id] || ''); return; }   // React saw no change: restore
    tracker = now; state[el.id] = now;
  });
});
document.getElementById('resume').addEventListener('change', () => {
  fetch('/parse').then(r => r.json()).then(j => {
    const el = document.getElementById('email');
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(el, j.email);
    el.dispatchEvent(new Event('input', {bubbles: true}));
  });
});
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/parse"):
            time.sleep(0.8)
            body, kind = b'{"email": "from-resume@example.com"}', "application/json"
        else:
            body, kind = FORM.encode(), "text/html"
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def a(qid, value, ftype="text", required=True):
    return Answer(qid, qid, ftype, "custom", value, "profile", required)


class FastFillTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from playwright.sync_api import sync_playwright
            cls.pw = sync_playwright().start()
            cls.browser = cls.pw.chromium.launch(headless=True)
        except Exception:
            raise unittest.SkipTest("local Chromium not installed")
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.server.server_address[1]}/form"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.browser.close()
        cls.pw.stop()

    def setUp(self):
        self.page = self.browser.new_page()
        self.page.goto(self.url)

    def tearDown(self):
        self.page.close()

    def state(self):
        return self.page.evaluate("() => window.state")

    def test_fixture_rejects_plain_assignment(self):
        # The bug in assigning el.value: a React form keeps it blank.
        self.page.evaluate("""() => { const el = document.getElementById('name');
            el.value = 'Alex'; el.dispatchEvent(new Event('input', {bubbles: true})); }""")
        self.assertEqual(self.state().get("name"), None)
        self.assertEqual(self.page.input_value("#name"), "")

    def test_batch_sets_react_fields_in_one_call(self):
        answers = [a("name", "Alex Morgan"), a("email", "e@example.com", "email"),
                   a("why", "Line one\nLine two", "textarea"), a("short", "abcdefgh")]
        done, retry, absent = executor.fill_texts(self.page, "ashby", answers)
        self.assertEqual((len(done), retry, absent), (4, [], []))
        self.assertEqual(self.state(), {"name": "Alex Morgan", "email": "e@example.com",
                                        "why": "Line one\nLine two", "short": "abcde"})

    def test_absent_field_reported(self):
        done, retry, absent = executor.fill_texts(self.page, "ashby", [a("nope", "x")])
        self.assertEqual([x.question_id for x in absent], ["nope"])

    def test_run_waits_for_the_resume_parse_before_text(self):
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as f:
            f.write(b"%PDF-1.4")
        try:
            plan = Plan(answers=[a("resume", f.name, "file"), a("name", "Alex Morgan"),
                                 a("email", "e@example.com", "email")])
            schema = FormSchema(ats="ashby", url=self.url, apply_url=self.url, live=True)
            with patch.object(executor, "SENDS_ON_ATTACH", ()):      # let this dry run attach
                res = executor.run(self.page, schema, plan, dry_run=True)
        finally:
            os.unlink(f.name)
        self.assertEqual(res.outcome, "dry_run", res.detail + " " + "; ".join(res.errors))
        self.assertEqual(self.page.input_value("#email"), "e@example.com")     # not the resume's address
        self.assertEqual(self.state()["email"], "e@example.com")
        self.assertGreaterEqual(res.timings["parse"], 0.7)               # waited for /parse, no longer
        self.assertLess(res.timings["parse"], 4)
        for k in ("open", "files", "choices", "text"):
            self.assertIn(k, res.timings)


    def test_dry_run_never_attaches_where_attaching_sends(self):
        # Ashby and Lever send the resume to the employer on attach, before Submit.
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as f:
            f.write(b"%PDF-1.4")
        try:
            plan = Plan(answers=[a("resume", f.name, "file"), a("name", "Alex Morgan")])
            schema = FormSchema(ats="ashby", url=self.url, apply_url=self.url, live=True)
            res = executor.run(self.page, schema, plan, dry_run=True)
        finally:
            os.unlink(f.name)
        self.assertEqual(res.outcome, "dry_run")
        self.assertIn("resume not attached", res.detail)
        self.assertEqual(self.page.evaluate("() => document.getElementById('resume').files.length"), 0)
        self.assertEqual(self.state()["name"], "Alex Morgan")


    def test_pick_in_page_uses_only_its_own_list(self):
        # A hidden-but-present phone-country list must never be searched; the
        # dropdown's own list (aria-controls) is, once it settles.
        self.page.set_content("""
          <input id="q" role="combobox" aria-controls="lb">
          <div id="lb"><div role="option">Yes</div><div role="option">No</div></div>
          <div><div role="option">United States+1</div></div>
          <input id="nolist" role="combobox">
          <script>document.querySelectorAll('#lb [role=option]').forEach(o =>
            o.addEventListener('click', () => { window.picked = o.innerText; }));</script>""")
        self.assertEqual(executor._pick_in_page(self.page, "#q", [["exact", "No"]], cap_ms=1500), "No")
        self.assertEqual(self.page.evaluate("() => window.picked"), "No")
        self.assertIsNone(executor._pick_in_page(self.page, "#nolist", [["contains", "United States"]], cap_ms=800))
        self.assertIsNone(executor._pick_in_page(self.page, "#q", [["contains", "Maybe"]], cap_ms=800))

    def test_place_rules_prefer_city_state_then_village(self):
        rules = executor._place_rules("Boulder, CO")
        self.assertEqual(rules[0], ["starts", "Boulder, Colorado"])
        self.assertEqual(rules[1], ["starts", "Boulder, CO"])
        self.assertEqual(rules[2][0], "regex")


if __name__ == "__main__":
    unittest.main()
