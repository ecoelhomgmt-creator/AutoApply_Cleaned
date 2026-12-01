import unittest
from unittest.mock import MagicMock, patch

from app.ats import greenhouse
from app.ats.base import Closed

JOB = {"title": "Account Manager", "questions": [],
       "absolute_url": "https://job-boards.greenhouse.io/sampleboard/jobs/1000001"}


def resp(status=200, url="", payload=None):
    r = MagicMock(status_code=status, url=url, text="")
    r.json.return_value = payload or {}
    return r


class EmbeddedBoardTest(unittest.TestCase):
    def setUp(self):
        greenhouse._BOARDS.clear()

    def test_embed_redirect_names_the_board(self):
        calls = []

        def get(u, **k):
            calls.append(u)
            if "embed/job_app" in u:
                return resp(url="https://job-boards.greenhouse.io/embed/job_app?for=sampleboard&token=1000001")
            return resp(payload=JOB)
        with patch.object(greenhouse.requests, "get", side_effect=get):
            s = greenhouse.fetch("https://careers.example.org/careers-list/?gh_jid=1000001")
        self.assertEqual(s.title, "Account Manager")
        self.assertIn("boards/sampleboard/jobs/1000001", calls[-1])
        self.assertEqual(len(calls), 2)

    def test_embed_404_is_closed(self):
        with patch.object(greenhouse.requests, "get", return_value=resp(status=404)):
            with self.assertRaises(Closed):
                greenhouse.fetch("https://careers.example.net/about/career-listing/1?gh_jid=1000002")


if __name__ == "__main__":
    unittest.main()
