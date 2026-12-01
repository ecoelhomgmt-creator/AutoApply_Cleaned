import unittest

from app.ats.base import Field, FormSchema, Option
from app.ats.ashby import _kind
from app.planner import pick_option, plan


class ProfileChoicesTest(unittest.TestCase):
    def test_ashby_custom_contact_fields_use_profile(self):
        self.assertEqual(_kind("custom-id", "Phone"), "phone")
        self.assertEqual(_kind("custom-id", "Location (City, State)"), "location")

    def test_country_question_uses_country_not_city(self):
        country = Field("work-country", "Which country do you intend to work from?",
                        "select", required=True, kind="location",
                        options=[Option("United States", "US"), Option("Canada", "CA")])
        schema = FormSchema("ashby", "", "", True, fields=[country])
        applicant = {"contact": {}, "address": {"city_state": "Boulder, CO",
                                               "country": "United States"}}
        result = plan(schema, applicant, {}, {}, model=None)
        self.assertEqual(result.answers[0].value, "United States")

    def test_combined_city_state_question_uses_both(self):
        location = Field("custom", "Location (City, State)", "text",
                         required=True, kind="location")
        schema = FormSchema("ashby", "", "", True, fields=[location])
        applicant = {"contact": {}, "address": {"city_state": "Boulder, CO",
                                               "city": "Boulder", "state": "CO"}}
        result = plan(schema, applicant, {}, {}, model=None)
        self.assertEqual(result.answers[0].value, "Boulder, CO")

    def test_gender_decline_matches_common_eeo_wording(self):
        field = Field("gender", "Gender", "select", options=[
            Option("Female", "f"), Option("Male", "m"),
            Option("I prefer not to answer", "decline")])
        self.assertEqual(pick_option(field, "Decline to self-identify"),
                         "I prefer not to answer")


if __name__ == "__main__":
    unittest.main()
