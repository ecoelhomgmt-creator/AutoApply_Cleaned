"""
Job-site accounts AutoApply creates for you (Workday today).

AIApply's step 5: when an ATS needs an account it creates one with the
application email and a generated password, reads the verification mail, and
shows you the login so you can sign in yourself. Each Workday employer is its
own site ("tenant"), so there is one account per site host.

Passwords are encrypted at rest with Windows DPAPI (tied to your Windows
login), stored as "dpapi:<base64>". Older plain-text rows are encrypted the
next time the table is opened. Off Windows they stay plain text.
"""
import base64
import os
import secrets
import string
from typing import Dict, List, Optional

from . import db

SCHEMA = """
CREATE TABLE IF NOT EXISTS ats_accounts (
  host          TEXT PRIMARY KEY,      -- e.g. exampletenant.wd1.myworkdayjobs.com
  ats           TEXT NOT NULL,
  company       TEXT,
  email         TEXT NOT NULL,
  password      TEXT NOT NULL,
  status        TEXT NOT NULL DEFAULT 'created',  -- created | verified | needs_you
  note          TEXT,
  created_at    TEXT,
  last_used_at  TEXT
);
"""


_PREFIX = "dpapi:"


def _dpapi(data: bytes, protect: bool) -> bytes:
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    buf = ctypes.create_string_buffer(data, len(data))
    src, out = Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), Blob()
    fn = ctypes.windll.crypt32.CryptProtectData if protect else ctypes.windll.crypt32.CryptUnprotectData
    if not fn(ctypes.byref(src), None, None, None, None, 0, ctypes.byref(out)):
        raise OSError("Windows could not " + ("encrypt" if protect else "decrypt") + " the password")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out.pbData)


def seal(password: str) -> str:
    if os.name != "nt" or not password or password.startswith(_PREFIX):
        return password
    return _PREFIX + base64.b64encode(_dpapi(password.encode("utf-8"), True)).decode("ascii")


def unseal(stored: str) -> str:
    if not stored or not stored.startswith(_PREFIX):
        return stored
    return _dpapi(base64.b64decode(stored[len(_PREFIX):]), False).decode("utf-8")


def _row(r) -> Optional[Dict]:
    d = db.row(r)
    if d:
        d["password"] = unseal(d["password"])
    return d


def ensure(conn) -> None:
    conn.executescript(SCHEMA)
    if os.name == "nt":
        plain = conn.execute("SELECT host, password FROM ats_accounts "
                             "WHERE password NOT LIKE 'dpapi:%'").fetchall()
        for host, pw in plain:
            conn.execute("UPDATE ats_accounts SET password=? WHERE host=?", (seal(pw), host))
        if plain:
            conn.commit()


def generate_password(length: int = 18) -> str:
    """Meets Workday's rules: upper, lower, digit, special, no spaces."""
    specials = "!@#$%^&*-_=+?"
    pool = string.ascii_letters + string.digits + specials
    while True:
        pw = "".join(secrets.choice(pool) for _ in range(length))
        if (any(c.islower() for c in pw) and any(c.isupper() for c in pw)
                and any(c.isdigit() for c in pw) and any(c in specials for c in pw)):
            return pw


def get(conn, host: str) -> Optional[Dict]:
    ensure(conn)
    return _row(conn.execute("SELECT * FROM ats_accounts WHERE host=?", (host,)).fetchone())


def create(conn, host: str, ats: str, company: str, email: str) -> Dict:
    """Reserve credentials before the sign-up form is submitted, so a crash
    mid-sign-up never loses the password that was typed."""
    ensure(conn)
    existing = get(conn, host)
    if existing:
        return existing
    conn.execute("INSERT INTO ats_accounts (host, ats, company, email, password, created_at) "
                 "VALUES (?,?,?,?,?,?)", (host, ats, company, email, seal(generate_password()), db.now()))
    conn.commit()
    return get(conn, host)


def update(conn, host: str, **fields) -> Optional[Dict]:
    ensure(conn)
    allowed = {"status", "note", "password", "email", "last_used_at", "company"}
    fields = {k: v for k, v in fields.items() if k in allowed}
    if "password" in fields:
        fields["password"] = seal(fields["password"])
    if fields:
        sets = ", ".join(f"{k}=?" for k in fields)
        conn.execute(f"UPDATE ats_accounts SET {sets} WHERE host=?", (*fields.values(), host))
        conn.commit()
    return get(conn, host)


def all(conn) -> List[Dict]:
    ensure(conn)
    return [_row(r) for r in conn.execute(
        "SELECT * FROM ats_accounts ORDER BY COALESCE(last_used_at, created_at) DESC")]


def delete(conn, host: str) -> None:
    ensure(conn)
    conn.execute("DELETE FROM ats_accounts WHERE host=?", (host,))
    conn.commit()
