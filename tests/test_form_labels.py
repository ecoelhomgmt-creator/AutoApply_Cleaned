import unittest

from app import planner
from app.ats.base import Field, FormSchema, Option

PROFILE = {"contact": {"first_name": "Alex", "last_name": "Morgan", "preferred_name": "",
                       "full_name": "Alex Morgan"},
           "work_authorization": {"authorized_us": True, "needs_sponsorship": False},
           "preferences": {}}

NAME_HELP = ("Please enter your legal name as it appears on your government-issued ID. "
             "Otherwise we'll refer to you by your preferred name.")


def plan(*fields):
    schema = FormSchema("ashby", "u", "u", True, description_html="A normal posting.", fields=list(fields))
    out = planner.plan(schema, PROFILE, {}, {}, job={"company": "Co"})
    return {a.question_id: a.value for a in out.answers}


class FormLabelTest(unittest.TestCase):
    """Read the field label separately from its help text."""

    def test_name_fields_follow_their_label(self):
        got = plan(Field("a", "Legal First Name", "text", description=NAME_HELP),
                   Field("b", "Legal Last Name", "text", description=NAME_HELP),
                   Field("_systemfield_name", "Preferred First Name", "text", kind="full_name"),
                   Field("d", "Preferred Last Name", "text"))
        self.assertEqual(got, {"a": "Alex", "b": "Morgan", "_systemfield_name": "Alex", "d": "Morgan"})

    def test_help_text_mentioning_sponsorship_does_not_answer_authorization(self):
        f = Field("q", "Are you legally authorized to work in that country without company support?", "select",
                  description="There are countries where we cannot sponsor visas.", options=[
                      Option("I am authorized to work in the country due to my nationality.", "1"),
                      Option("I am authorized to work in the country based on a valid work permit. "
                             "I do not need a company to sponsor my visa.", "2"),
                      Option("I am not authorized to work in the country and will need visa support.", "3")])
        self.assertNotIn("q", plan(f))          # left to Harness or the model, never "not authorized"

    def test_help_text_still_answers_when_label_is_bare(self):
        f = Field("q", "Question 4", "select", description="Will you now or in the future require sponsorship?",
                  options=[Option("Yes", "y"), Option("No", "n")])
        self.assertEqual(plan(f), {"q": "No"})


if __name__ == "__main__":
    unittest.main()
