import unittest
from unittest.mock import patch

from app import db, mailbox, profile

PROFILE = {"contact": {"email": "me+apply@example.com"}, "preferences": {}}


def mail(msg_id, subject, sender="talent@acme.example", name="Acme Talent"):
    return {"msg_id": msg_id, "from_name": name, "from_addr": sender, "subject": subject,
            "date": "2026-10-14T10:00:00", "body": "", "links": []}


class MainInboxTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.conn.execute("INSERT INTO jobs (id, ats, url, company, title, status) "
                          "VALUES ('j1', 'ashby', 'https://x', 'Acme', 'Implementation Specialist', 'applied')")
        self.conn.commit()

    def tearDown(self):
        self.conn.close()

    def test_base_address(self):
        self.assertEqual(mailbox.base_address("me+apply@example.com"), "me@example.com")
        self.assertEqual(mailbox.base_address("me@example.com"), "me@example.com")

    def test_main_inbox_keeps_only_application_mail(self):
        boxes = {"me+apply@example.com": [],
                 "me@example.com": [mail("<a>", "Interview with Acme"),
                                  mail("<b>", "Your pizza order", "shop@pizza.example", "Pizza Shop")]}
        with patch.object(profile, "load", return_value=PROFILE), \
                patch.object(mailbox, "fetch", side_effect=lambda addr, days, **kw: boxes[addr]):
            mailbox.run(self.conn, log=lambda _: None)
        kept = [r[0] for r in self.conn.execute("SELECT msg_id FROM emails")]
        self.assertEqual(kept, ["<a>"])

    def test_main_inbox_can_be_turned_off(self):
        prof = {**PROFILE, "preferences": {"watch_main_inbox": False}}
        with patch.object(profile, "load", return_value=prof), \
                patch.object(mailbox, "fetch", return_value=[]) as fetch:
            mailbox.run(self.conn, log=lambda _: None)
        self.assertEqual([c.args[0] for c in fetch.call_args_list], ["me+apply@example.com"])


    def test_applying_on_main_address_reads_only_filtered_mail(self):
        prof = {"contact": {"email": "me@example.com"}, "preferences": {}}
        calls = []

        def fetch(addr, days, **kw):
            calls.append((addr, "want" in kw))
            return [mail("<a>", "Interview with Acme"),
                    mail("<b>", "Your pizza order", "shop@pizza.example", "Pizza Shop"),
                    mail("<c>", "Security code for your application", "no-reply@us.greenhouse-mail.io", "Greenhouse")]
        with patch.object(profile, "load", return_value=prof), patch.object(mailbox, "fetch", side_effect=fetch):
            mailbox.run(self.conn, log=lambda _: None)
        self.assertEqual(calls, [("me@example.com", True)])
        kept = sorted(r[0] for r in self.conn.execute("SELECT msg_id FROM emails"))
        self.assertEqual(kept, ["<a>", "<c>"])


if __name__ == "__main__":
    unittest.main()
