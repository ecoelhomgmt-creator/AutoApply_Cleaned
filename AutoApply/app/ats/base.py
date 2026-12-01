"""
The common shape every ATS form is read into.

AIApply's applier opens the real form and "extracts application questions"
before answering them. Greenhouse, Ashby and Lever all publish their form
definition, so we read that instead of guessing at the page: every field
arrives with the ATS's own stable id, its type, whether it is required, and
the exact options a choice field accepts. The answer planner works from this,
and the browser executor fills by these ids.
"""
from dataclasses import asdict, dataclass, field
from typing import Dict, List, Optional

# Normalised field types. Each ATS reader maps its own vocabulary onto these.
TYPES = ("text", "textarea", "email", "phone", "url", "file", "select",
         "multiselect", "boolean", "date", "number", "location", "consent")

# What a field is *about*, decided by the reader where the ATS says so
# (system fields) and by the planner's matcher otherwise.
KINDS = ("first_name", "last_name", "full_name", "email", "phone", "location",
         "resume", "cover_letter", "resume_text", "cover_letter_text",
         "linkedin", "website", "github", "eeo", "education", "custom")


@dataclass
class Option:
    label: str
    value: str


@dataclass
class Field:
    id: str                       # the ATS's own field name / path
    label: str
    type: str                     # one of TYPES
    required: bool = False
    options: List[Option] = field(default_factory=list)
    kind: str = "custom"          # one of KINDS
    section: str = ""             # "application", "eeo", "location", ...
    description: str = ""
    max_length: Optional[int] = None


@dataclass
class FormSchema:
    ats: str
    url: str                      # the posting URL we were given
    apply_url: str                # where the form actually lives
    live: bool                    # False = posting closed / gone
    title: str = ""
    company: str = ""
    location: str = ""
    description_html: str = ""
    fields: List[Field] = field(default_factory=list)
    captcha: str = ""             # "", "recaptcha_invisible", "hcaptcha"
    account_required: bool = False
    meta: Dict = field(default_factory=dict)   # ATS ids the executor needs

    def required(self) -> List[Field]:
        return [f for f in self.fields if f.required]

    def to_dict(self) -> Dict:
        return asdict(self)


class Closed(Exception):
    """The posting no longer accepts applications."""


class Unsupported(Exception):
    """Not an ATS we can apply to (AIApply's `ats_not_supported`)."""


def detect(url: str) -> str:
    u = (url or "").lower()
    if "greenhouse.io" in u or "gh_jid=" in u:
        return "greenhouse"
    if "ashbyhq.com" in u:
        return "ashby"
    if "lever.co" in u:
        return "lever"
    if "myworkdayjobs.com" in u or "workday.com" in u:
        return "workday"
    if "oraclecloud.com" in u and "candidateexperience" in u:
        return "oracle"
    if "ats.rippling.com" in u:
        return "rippling"
    if "smartrecruiters.com" in u:
        return "smartrecruiters"
    if "icims.com" in u:
        return "icims"
    return "other"
