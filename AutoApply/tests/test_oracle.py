import unittest
from unittest.mock import MagicMock, patch

from app import discover
from app.ats import detect, oracle

URL = "https://demo.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/job/10001"
DETAIL = {"items": [{"Title": "Implementation Specialist", "WorkplaceType": "",
                     "ExternalDescriptionStr": "<p>Role</p>", "ExternalQualificationsStr": "<p>Project management</p>",
                     "workLocation": [{"TownOrCity": "Boulder", "Region2": "CO"}],
                     "otherWorkLocations": [{"TownOrCity": "Denver", "Region2": "CO"}]}]}


def resp(body, status=200):
    r = MagicMock(status_code=status)
    r.json.return_value = body
    r.raise_for_status = lambda: None
    return r


class OracleTest(unittest.TestCase):
    def test_detect_and_parse(self):
        self.assertEqual(detect(URL), "oracle")
        self.assertEqual(oracle.parse_url(URL), ("demo.fa.us2.oraclecloud.com", "CX_1", "10001"))

    def test_fetch_is_a_handoff_with_city_locations(self):
        with patch.object(oracle.requests, "get", return_value=resp(DETAIL)):
            s = oracle.fetch(URL)
        self.assertEqual(s.location, "Boulder, CO; Denver, CO")
        self.assertTrue(s.meta["handoff"])
        self.assertEqual(discover.native_id(s), "oracle:demo/10001")

    def test_unposted_is_closed(self):
        from app.ats import Closed
        with patch.object(oracle.requests, "get", return_value=resp({"items": []})):
            with self.assertRaises(Closed):
                oracle.fetch(URL)


if __name__ == "__main__":
    unittest.main()
