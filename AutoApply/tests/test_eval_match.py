import importlib.util
import os
import unittest
from unittest.mock import patch

from app import db

_spec = importlib.util.spec_from_file_location(
    "eval_match", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                               "scripts", "eval_match.py"))
eval_match = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(eval_match)

POSTING = "x" * 600


def _job(conn, jid, title, company, **cols):
    conn.execute("INSERT INTO jobs (id, ats, url, company, title, location, description, status, dedup_key) "
                 "VALUES (?, 'greenhouse', ?, ?, ?, 'Remote', ?, ?, ?)",
                 (jid, f"https://x/{jid}", company, title, cols.pop("description", POSTING),
                  cols.pop("status", "pending"), jid))
    for k, v in cols.items():
        conn.execute(f"UPDATE jobs SET {k}=? WHERE id=?", (v, jid))


class EvalMatchTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")

    def test_metrics(self):
        rows = [{"label": "good", "score": 80}, {"label": "good", "score": 50},
                {"label": "bad", "score": 60}, {"label": "bad", "score": 10}]
        m = eval_match.metrics(rows, 55, 75)
        self.assertEqual((m["accuracy"], m["precision"], m["recall"]), (0.5, 0.5, 0.5))
        self.assertEqual(m["ranking_auc"], 0.75)
        self.assertEqual(m["auto_approve_precision"], 1.0)
        self.assertEqual([r["score"] for r in eval_match.misses(rows, 55)], [50, 60])

    def test_labels_skip_ambiguous_and_thin_postings(self):
        _job(self.conn, "a", "Implementation Consultant", "Good Co", status="approved", approved_by="you")
        _job(self.conn, "b", "Branch Banker", "Bank", status="rejected", status_reason="you: branch role")
        _job(self.conn, "c", "Both", "Mixed", status="approved", approved_by="you")
        _job(self.conn, "d", "Thin", "Short", status="applied_manually", description="short")
        _job(self.conn, "e", "Client Associate", "Sample Studio", status="rejected",
             status_reason="you: Already interviewing with Sample Studio")
        self.conn.execute("INSERT INTO rejections (job_id, type, label) VALUES ('c', 'skillset', 'changed mind')")
        cases = {c["id"]: c for c in eval_match.labeled_cases(self.conn)}
        self.assertEqual(set(cases), {"a", "b"})
        self.assertEqual((cases["a"]["label"], cases["b"]["label"]), ("good", "bad"))
        self.assertEqual(cases["b"]["why"], "branch role")

    def test_own_rejection_reason_is_held_out(self):
        _job(self.conn, "a", "Ops Analyst", "Co")
        _job(self.conn, "b", "Other", "Co2")
        self.conn.execute("INSERT INTO rejections (job_id, type, label) VALUES ('a', 'skillset', 'too operational')")
        self.conn.execute("INSERT INTO rejections (job_id, type, label) VALUES ('b', 'job_title', 'internal BA')")
        rej, _ = eval_match.held_out_context(self.conn, {}, {"id": "a", "title": "Ops Analyst", "company": "Co"})
        self.assertEqual(rej, ["job_title: internal BA"])

    def test_cache_key_ignores_score_weights(self):
        case = {"title": "T", "company": "C", "location": "Remote", "description": POSTING}
        p1 = {"preferences": {"salary_min": 85000, "score_weights": {"base": 40}}}
        p2 = {"preferences": {"salary_min": 85000, "score_weights": {"base": 10}}}
        with patch.object(eval_match.llm, "backend", return_value="codex"):
            k1 = eval_match.cache_key(case, p1, [], {})
            k2 = eval_match.cache_key(case, p2, [], {})
            p2["preferences"]["salary_min"] = 90000
            k3 = eval_match.cache_key(case, p2, [], {})
        self.assertEqual(k1, k2)
        self.assertNotEqual(k1, k3)


if __name__ == "__main__":
    unittest.main()
