import unittest
from app import applier, db
from app.ats.base import FormSchema


class WorkdayPreflightTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.conn.execute("INSERT INTO jobs (id, ats, url, company, title, status) "
                          "VALUES ('workday:x/1', 'workday', 'u', 'Example Systems', 'Role', 'approved')")
        self.conn.execute("INSERT INTO submissions (job_id) VALUES ('workday:x/1')")
        self.conn.commit()
        self.s = FormSchema(ats="workday", url="u", apply_url="u", live=True, title="Role",
                            company="Example Systems", location="", description_html="", fields=[],
                            meta={"host": "x.wd5.myworkdayjobs.com", "posting_url": "u"})

    def tearDown(self):
        self.conn.close()

    def test_no_account_and_creation_off_parks_without_a_browser(self):
        page = applier.OpenLater(lambda: self.fail("browser opened"))
        prof = {"preferences": {"allow_account_creation": False}}
        status = applier._apply_workday(self.conn, db.get_job(self.conn, "workday:x/1"), prof, page,
                                        self.s, {"resume_path": "r.pdf"}, dry_run=False)
        self.assertEqual(status, "approved")
        self.assertIsNone(page.page)
        self.assertTrue(db.get_job(self.conn, "workday:x/1")["status_reason"].startswith("waiting on you"))

    def test_creation_on_goes_ahead(self):
        self.assertIsNone(applier.workday_account_block(
            self.conn, self.s, {"preferences": {"allow_account_creation": True}}))


if __name__ == "__main__":
    unittest.main()
