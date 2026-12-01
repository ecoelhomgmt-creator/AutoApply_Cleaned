import unittest
from unittest.mock import patch

from app import db
import worker

PROF = {"preferences": {"local_browser_ats": ["ashby"], "apply_runners": 3}}


def job(i, ats="greenhouse"):
    return {"id": f"{ats}:{i}", "ats": ats}


class SliceTest(unittest.TestCase):
    def tearDown(self):
        worker.RUNNER = (0, 1)

    def test_every_job_has_exactly_one_runner(self):
        jobs = [job(i) for i in range(60)]
        owners = []
        for k in range(3):
            worker.RUNNER = (k, 3)
            owners.append({j["id"] for j in jobs if worker.mine(j, PROF)})
        self.assertEqual(sum(len(o) for o in owners), 60)
        self.assertEqual(set().union(*owners), {j["id"] for j in jobs})
        self.assertTrue(all(owners))

    def test_your_chrome_jobs_stay_with_main(self):
        worker.RUNNER = (0, 3)
        self.assertTrue(all(worker.mine(job(i, "ashby"), PROF) for i in range(10)))
        worker.RUNNER = (2, 3)
        self.assertFalse(any(worker.mine(job(i, "ashby"), PROF) for i in range(10)))

    def test_captcha_miss_goes_to_main(self):
        missed = [dict(job(i), status_reason=f"{worker.CAPTCHA_HANDBACK}; main runner retries in your Chrome")
                  for i in range(10)]
        worker.RUNNER = (0, 3)
        self.assertTrue(all(worker.mine(j, PROF) for j in missed))
        worker.RUNNER = (1, 3)
        self.assertFalse(any(worker.mine(j, PROF) for j in missed))

    def test_one_runner_takes_everything(self):
        worker.RUNNER = (0, 1)
        self.assertTrue(all(worker.mine(job(i), PROF) for i in range(10)))


class OwnershipTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")

    def tearDown(self):
        db.WORKER = "main"
        self.conn.close()

    def test_a_runner_releases_only_its_own_sessions(self):
        db.WORKER = "w1"
        db.bb_opened(self.conn, "helper-live")
        db.WORKER = "main"
        db.bb_opened(self.conn, "main-left-open")
        self.conn.execute("INSERT INTO browserbase_sessions (id, opened_at) VALUES ('old-untagged', ?)", (db.now(),))
        self.conn.commit()
        self.assertEqual(worker.release_orphans(self.conn), 2)
        db.WORKER = "w1"
        self.assertEqual(db.bb_open_sessions(self.conn), ["helper-live"])

    def test_recovery_leaves_another_runners_submission_alone(self):
        for jid, who in (("j-main", "main"), ("j-w1", "w1")):
            self.conn.execute("INSERT INTO jobs (id, ats, url, company, title, status, claimed_by, discovered_at, "
                              "status_updated_at) VALUES (?, 'greenhouse', ?, 'Co', 'Role', 'applying', ?, ?, ?)",
                              (jid, jid, who, db.now(), db.now()))
            self.conn.execute("INSERT INTO submissions (job_id) VALUES (?)", (jid,))
        self.conn.commit()
        db.WORKER = "main"
        db.recover_interrupted(self.conn)
        status = dict(self.conn.execute("SELECT id, status FROM jobs").fetchall())
        self.assertEqual(status, {"j-main": "unconfirmed", "j-w1": "applying"})


if __name__ == "__main__":
    unittest.main()
