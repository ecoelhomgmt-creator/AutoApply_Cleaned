import datetime as dt
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))

import import_history  # noqa: E402
from app import db, discover  # noqa: E402

# Dates relative to today: company_recent only counts the last 30 days.
_ago = lambda days: (dt.date.today() - dt.timedelta(days=days)).isoformat()
HISTORY = f"""applications:
- {{company: Acme, title: Technical Consultant, date: {_ago(5)}, via: aiapply}}
- {{company: Beta, title: "", date: {_ago(10)}, via: direct}}
"""


class ImportHistoryTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.conn.execute("INSERT INTO jobs (id, ats, url, company, title, status, dedup_key) "
                          "VALUES ('ashby:1', 'ashby', 'https://x', 'Acme', 'Technical Consultant', 'pending', ?)",
                          (discover.dedup_key("Acme", "Technical Consultant"),))
        self.conn.commit()
        fd, self.path = tempfile.mkstemp(suffix=".yaml")
        with os.fdopen(fd, "w") as f:
            f.write(HISTORY)

    def tearDown(self):
        self.conn.close()
        os.unlink(self.path)

    def test_marks_found_job_and_records_the_rest(self):
        self.assertEqual(import_history.run(self.conn, self.path), {"history": 1, "matched": 1, "skipped": 0})
        self.assertEqual(db.get_job(self.conn, "ashby:1")["status"], "applied_manually")
        self.assertEqual(db.company_recent(self.conn, "Beta"), 1)
        self.assertEqual(import_history.run(self.conn, self.path)["history"], 0)


if __name__ == "__main__":
    unittest.main()
