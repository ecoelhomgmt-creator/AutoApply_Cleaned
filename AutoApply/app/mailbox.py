"""
AIApply's auto-apply mailbox, done with a Gmail alias.

Applications go out as the profile's contact email: a +tag alias
(you+apply@example.com, all its mail is read) or your main address (since
Only mail naming an applied company or sent by an ATS is read, and
only what matches an application or comes from an ATS is kept). Read over IMAP
with a Gmail app password (GMAIL_USER / GMAIL_APP_PASSWORD), strictly read-only: the folder is
opened readonly and bodies are fetched with BODY.PEEK, so nothing is marked
read, moved or deleted.

Each message is matched to an application and classified - confirmation,
rejection, interview, reply - and verification codes (category `otp`) are
pulled out for the ATS-account step, the way AIApply's mailbox "handles OTP
codes" for you.
"""
import datetime as dt
import email
import email.utils
import imaplib
import os
import re
from urllib.parse import urlsplit
from email.header import decode_header, make_header
from typing import Dict, List, Optional, Tuple

from . import db, profile

IMAP_HOST = os.environ.get("IMAP_HOST", "imap.gmail.com")

RULES = [
    ("otp", [r"verification code", r"one[- ]time (pass)?code", r"\bOTP\b",
             r"confirm your email", r"verify your (email|account)"]),
    ("rejection", [r"unfortunately", r"not (be )?mov(e|ing) forward", r"other candidates",
                   r"no longer (under )?consider", r"position has been filled",
                   r"decided (not )?to (move|proceed|pursue)", r"regret to inform", r"not selected"]),
    ("interview", [r"schedul\w* (a |an |your )?(call|interview|chat|time|screen)", r"phone screen",
                   r"calendly\.com", r"goodtime\.io", r"\bavailability\b", r"interview with",
                   r"(like|love) to (chat|speak|connect|talk)", r"invite you to (an? )?interview"]),
    ("confirmation", [r"thank(s| you) for (applying|your application|your interest)",
                      r"(received|receipt of) your application", r"application (was|has been|is) (received|submitted)"]),
]

ATS_SENDERS = ("greenhouse.io", "greenhouse-mail.io", "lever.co", "ashbyhq.com",
               "myworkday.com", "workday.com", "smartrecruiters.com", "icims.com")


def classify(subject: str, body: str, profile: Dict = None) -> Tuple[str, str]:
    """The patterns first for verification codes (never second-guessed);
    otherwise Harness (harness_features.email) when it is sure, else the patterns."""
    text = f"{subject}\n{body}".lower()
    found = ("reply", "")
    for cat, pats in RULES:
        m = next((m for m in (re.search(p, text, re.I) for p in pats) if m), None)
        if m:
            found = (cat, m.group(0))
            break
    if found[0] == "otp":
        return found
    from . import system_one
    if system_one.enabled(profile, "email"):
        try:
            cat, conf = system_one.email_category(subject, body)
        except system_one.TriageError:
            return found
        if cat and cat in system_one.EMAIL_CATEGORIES and conf >= system_one.confidence(profile):
            return cat, f"Harness ({conf:.0%} sure)"
    return found


def extract_code(subject: str, body: str) -> Optional[str]:
    # "code: 482913", "code is 482913", "passcode - A1B2C3"; a letters-only
    # word ("expires") is never a code.
    m = re.search(r"\b(?:code|passcode|otp)\b(?:\s+is)?\s*[:\-]?\s*"
                  r"([0-9]{4,8}|(?=[A-Z]*[0-9])[A-Z0-9]{6,8})\b", f"{subject}\n{body}", re.I)
    return m.group(1) if m else None


def _hdr(msg, name):
    try:
        return str(make_header(decode_header(msg.get(name, ""))))
    except Exception:
        return msg.get(name, "")


def _body(msg) -> str:
    plain, html = [], []
    for part in (msg.walk() if msg.is_multipart() else [msg]):
        ct = part.get_content_type()
        if ct not in ("text/plain", "text/html") or part.get_content_disposition() == "attachment":
            continue
        try:
            t = (part.get_payload(decode=True) or b"").decode(part.get_content_charset() or "utf-8", "replace")
        except Exception:
            continue
        (plain if ct == "text/plain" else html).append(t)
    out = "\n".join(plain) or re.sub(r"<[^>]+>", " ", re.sub(r"(?is)<(style|script).*?</\1>", " ", "\n".join(html)))
    return re.sub(r"[ \t\r\f\v]+", " ", out)[:8000]


def _links(msg) -> List[str]:
    """Link targets in the mail (HTML hrefs and bare URLs) - the plain-text
    body drops hrefs, and verification mails are mostly one button."""
    out = []
    for part in (msg.walk() if msg.is_multipart() else [msg]):
        if part.get_content_type() not in ("text/plain", "text/html"):
            continue
        try:
            t = (part.get_payload(decode=True) or b"").decode(part.get_content_charset() or "utf-8", "replace")
        except Exception:
            continue
        out += re.findall(r"""href=["'](https?://[^"']+)""", t, re.I)
        out += re.findall(r"""https?://[^\s<>"')]+""", t)
    seen, links = set(), []
    for u in out:
        u = u.replace("&amp;", "&").rstrip(".,;")
        if u not in seen:
            seen.add(u)
            links.append(u)
    return links[:60]


def _local(stamp: str) -> dt.datetime:
    """ISO time (with or without an offset) as naive local time."""
    try:
        t = dt.datetime.fromisoformat(stamp or "")
    except ValueError:
        return dt.datetime.min
    return t.astimezone().replace(tzinfo=None) if t.tzinfo else t


VERIFY_LINK = re.compile(r"verif|activat|confirm|validat", re.I)


def _from_tenant(m: Dict, tenant: str, host: str) -> bool:
    """Mail from this Workday site: sent as <tenant>@otp.workday.com /
    <tenant>@myworkday.com, or naming the site's own address."""
    addr = (m.get("from_addr") or "").lower()
    if addr.split("@")[0] == tenant and ("workday" in addr):
        return True
    return host.lower() in f"{m.get('subject')} {m.get('body')} {' '.join(m.get('links') or [])}".lower()


RESET_LINK = re.compile(r"reset|password", re.I)


def wait_for_verification(host: str, since: str, alias: str = None, timeout_s: int = 300,
                          poll_s: int = 15, fetch_fn=None, sleep=None,
                          link_pattern=VERIFY_LINK) -> Optional[Dict]:
    """Wait for the account mail from one Workday site, sent after `since`
    (ISO time). Returns {"link": url} for an activation link on that site, or
    {"code": "123456"} for a one-time code, or None on timeout. A password
    reset passes link_pattern=RESET_LINK."""
    import time
    fetch_fn = fetch_fn or fetch
    sleep = sleep or time.sleep
    alias = alias or profile.load()["contact"]["email"]
    tenant = host.split(".")[0]
    deadline = time.time() + timeout_s
    while True:
        for m in fetch_fn(alias, days=1, want=lambda n, a, s: tenant in f"{n} {a} {s}".lower()
                          or any(a.endswith(d) for d in ATS_SENDERS)):
            if _local(m.get("date")) < _local(since) - dt.timedelta(minutes=2):
                continue
            if not _from_tenant(m, tenant, host):
                continue
            for link in m.get("links") or []:
                if (urlsplit(link).hostname or "").lower() == host.lower() and link_pattern.search(link):
                    return {"link": link}
            code = extract_code(m["subject"], m["body"])
            if code:
                return {"code": code}
        if time.time() >= deadline:
            return None
        sleep(poll_s)


GH_CODE = re.compile(r"security code field on your application:\s*([A-Za-z0-9]{6,10})\b")


def _for_company(subject: str, company: str) -> bool:
    """A code email names its company ("...your application to Example Systems"); with
    several applications in flight, another company's code must not be used."""
    if not company:
        return True
    norm = lambda t: re.sub(r"[^a-z0-9]+", " ", (t or "").lower()).strip()
    to = re.search(r"application to (.+)$", subject or "", re.I)
    return not to or norm(company) in norm(to.group(1)) or norm(to.group(1)) in norm(company)


def wait_for_greenhouse_code(since: str, alias: str = None, timeout_s: int = 180,
                             poll_s: int = 10, fetch_fn=None, sleep=None, company: str = "") -> Optional[str]:
    """The code Greenhouse emails after a submit ("Security code for your
    application to Example Systems"), sent after `since` (ISO time), for `company`.
    None on timeout."""
    import time
    fetch_fn = fetch_fn or fetch
    sleep = sleep or time.sleep
    alias = alias or profile.load()["contact"]["email"]
    deadline = time.time() + timeout_s
    while True:
        mails = [m for m in fetch_fn(alias, days=1, want=lambda n, a, s: "greenhouse" in a)
                 if "greenhouse" in m["from_addr"] and _local(m.get("date")) >= _local(since) - dt.timedelta(minutes=2)
                 and _for_company(m.get("subject"), company)]
        for m in sorted(mails, key=lambda m: _local(m.get("date")), reverse=True):
            hit = GH_CODE.search(m["body"]) or GH_CODE.search(m["subject"])
            if hit:
                return hit.group(1)
        if time.time() >= deadline:
            return None
        sleep(poll_s)


def _credential(name: str) -> str:
    """Process env first, then the Windows user env - shells started before
    `Set Gmail App Password.cmd` ran (Harness, an IDE) never inherit it.
    Anyone but the owner reads only their own GMAIL_USER_<NAME> pair, so their
    instance can never open the owner's mailbox."""
    from .db import PERSON
    if PERSON:
        name = f"{name}_{PERSON.upper()}"
    value = os.environ.get(name)
    if value or os.name != "nt":
        return value
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            return winreg.QueryValueEx(key, name)[0]
    except OSError:
        return None


def fetch(alias: str, days: int = 14, limit: int = 300, want=None) -> List[Dict]:
    """Mail to `alias`. With `want(from_name, from_addr, subject)`, headers are
    read first and only wanted messages are downloaded in full."""
    user = _credential("GMAIL_USER")
    pw = _credential("GMAIL_APP_PASSWORD")
    if not user or not pw:
        raise RuntimeError("GMAIL_USER / GMAIL_APP_PASSWORD not set")
    since = (dt.date.today() - dt.timedelta(days=days)).strftime("%d-%b-%Y")
    with imaplib.IMAP4_SSL(IMAP_HOST) as im:
        im.login(user, pw)
        im.select("INBOX", readonly=True)
        _, data = im.search(None, f'(SINCE "{since}" TO "{alias}")')
        ids = (data[0] or b"").split()[::-1][:limit]
        if want and ids:
            # One round trip for every header, then full downloads only for matches.
            _, head = im.fetch(b",".join(ids), "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT)])")
            keep = set()
            for part in head:
                if not isinstance(part, tuple):
                    continue
                h = email.message_from_bytes(part[1])
                hname, haddr = email.utils.parseaddr(_hdr(h, "From"))
                if want(hname, haddr.lower(), _hdr(h, "Subject")):
                    keep.add(part[0].split()[0])
            ids = [i for i in ids if i in keep]
        out = []
        for i in ids:
            _, parts = im.fetch(i, "(BODY.PEEK[])")
            raw = next((p[1] for p in parts if isinstance(p, tuple)), None)
            if not raw:
                continue
            m = email.message_from_bytes(raw)
            name, addr = email.utils.parseaddr(_hdr(m, "From"))
            try:
                when = email.utils.parsedate_to_datetime(m.get("Date")).isoformat(timespec="seconds")
            except Exception:
                when = ""
            out.append({"msg_id": (m.get("Message-ID") or "").strip(), "from_name": name,
                        "from_addr": addr.lower(), "subject": _hdr(m, "Subject"),
                        "date": when, "body": _body(m), "links": _links(m)})
        return out


def match_job(conn, m: Dict) -> Optional[str]:
    """Job id this mail is about: company named by the sender (direct mail)
    or in the name/subject/body (ATS mail); title in the text breaks ties."""
    jobs = conn.execute("SELECT id, company, title FROM jobs WHERE status IN "
                        "('applying','applied','applied_manually','unconfirmed') ORDER BY applied_at DESC").fetchall()
    via_ats = any(m["from_addr"].endswith(d) for d in ATS_SENDERS)
    text = f"{m['from_name']} {m['subject']} {m['body']}".lower()
    # A short name ("PAR") is also an ordinary word; only the sender or the
    # subject line can name it.
    head = f"{m['from_name']} {m['subject']}".lower()
    labels = m["from_addr"].rsplit("@", 1)[-1].lower().split(".")[:-1]
    hits = []
    for j in jobs:
        co = re.sub(r"[^a-z0-9]", "", (j["company"] or "").lower())
        if len(co) < 3:
            continue
        # recruiter@samplepartners.example is Sample Partners, not "PAR".
        by_domain = any(l == co if len(co) < 5 else l.startswith(co[:6]) for l in labels)
        if (not via_ats and by_domain) or \
           re.search(rf"\b{re.escape((j['company'] or '').lower())}\b", head if len(co) < 5 else text):
            hits.append(j)
    titled = [j for j in hits if (j["title"] or "").lower()[:35] in text]
    pool = titled or hits
    return pool[0]["id"] if len(pool) == 1 else (pool[0]["id"] if titled else None)


def base_address(alias: str) -> str:
    """you+apply@example.com -> you@example.com (the address on your resume)."""
    local, _, domain = alias.partition("@")
    return f"{local.split('+', 1)[0]}@{domain}" if domain else alias


def run(conn, days: int = 14, log=print) -> Dict[str, int]:
    prof = profile.load()
    alias = prof["contact"]["email"]
    t = {"read": 0, "new": 0, "interview": 0, "rejection": 0, "otp": 0}
    base = base_address(alias)
    companies = [re.sub(r"[^a-z0-9]", "", (r[0] or "").lower()) for r in conn.execute(
        "SELECT DISTINCT company FROM jobs WHERE status IN "
        "('applying','applied','applied_manually','unconfirmed')")]
    companies = [c for c in companies if len(c) >= 3]

    def want(name, addr, subject):
        text = re.sub(r"[^a-z0-9]", "", f"{name} {addr} {subject}".lower())
        return any(addr.endswith(d) for d in ATS_SENDERS) or any(c in text for c in companies)
    if base != alias:
        messages = [(m, True) for m in fetch(alias, days)]
        if companies and profile.tuning(prof, "watch_main_inbox"):
            # Employers may write to the address printed on the resume. Only mail
            # tied to one of your applications is kept from that inbox, and only
            # mail naming an applied company or sent by an ATS is downloaded.
            messages += [(m, False) for m in fetch(base, days, want=want)]
    else:
        # Applications go out on your main address: never read all of it.
        messages = [(m, False) for m in fetch(base, days, want=want)]
    for m, to_alias in messages:
        t["read"] += 1
        if not m["msg_id"] or conn.execute("SELECT 1 FROM emails WHERE msg_id=?", (m["msg_id"],)).fetchone():
            continue
        jid = match_job(conn, m)
        from_ats = any(m["from_addr"].endswith(d) for d in ATS_SENDERS)
        if not to_alias and not jid and not from_ats:
            continue
        cat, signal = classify(m["subject"], m["body"], prof)
        if cat == "otp":
            code = extract_code(m["subject"], m["body"])
            signal = f"code {code}" if code else signal
        conn.execute("""INSERT INTO emails (msg_id, job_id, from_addr, from_name, subject,
                        received_at, category, signal, snippet) VALUES (?,?,?,?,?,?,?,?,?)""",
                     (m["msg_id"], jid, m["from_addr"], m["from_name"], m["subject"][:300],
                      m["date"], cat, signal, m["body"][:600]))
        conn.commit()
        t["new"] += 1
        t[cat] = t.get(cat, 0) + 1
        if jid and cat in ("confirmation", "interview", "rejection") and \
                (db.get_job(conn, jid) or {}).get("status") == "unconfirmed":
            db.set_status(conn, jid, "applied", f"confirmed by email: {m['subject'][:150]}")
            db.event(conn, "applied", f"Confirmed by email: {m['subject'][:120]}", jid)
        if cat in ("interview", "rejection", "reply"):
            db.event(conn, f"mail_{cat}", f"{cat.title()}: {m['subject'][:120]}", jid)
    if t["new"]:
        log(f"mailbox: {t}")
    return t


def latest_code(conn, sender_domain: str = "", since: str = None) -> Optional[str]:
    """Most recent verification code - for the ATS account step."""
    q = "SELECT signal FROM emails WHERE category='otp' AND signal LIKE 'code %'"
    args = []
    if sender_domain:
        q += " AND from_addr LIKE ?"
        args.append(f"%{sender_domain}%")
    if since:
        q += " AND received_at >= ?"
        args.append(since)
    r = conn.execute(q + " ORDER BY received_at DESC LIMIT 1", args).fetchone()
    return r["signal"].split(" ", 1)[1] if r else None


def get_verification_code(conn, since: str) -> Optional[str]:
    """Get a verification code that arrived after `since` (ISO timestamp).
    Searches for codes in recently received emails."""
    q = "SELECT signal FROM emails WHERE category='otp' AND signal LIKE 'code %' AND received_at >= ? ORDER BY received_at DESC LIMIT 1"
    r = conn.execute(q, (since,)).fetchone()
    return r["signal"].split(" ", 1)[1] if r else None
