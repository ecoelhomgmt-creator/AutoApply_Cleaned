import os
import unittest

from app import accounts, db


@unittest.skipUnless(os.name == "nt", "DPAPI is Windows-only")
class AccountEncryptionTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.conn.executescript(accounts.SCHEMA)

    def tearDown(self):
        self.conn.close()

    def raw(self, host):
        return self.conn.execute("SELECT password FROM ats_accounts WHERE host=?", (host,)).fetchone()[0]

    def test_new_and_updated_passwords_are_encrypted_at_rest(self):
        created = accounts.create(self.conn, "a.example", "workday", "A", "e@example.com")
        self.assertTrue(self.raw("a.example").startswith("dpapi:"))
        self.assertNotIn(created["password"], self.raw("a.example"))
        accounts.update(self.conn, "a.example", password="Reset#Pass1")
        self.assertEqual(accounts.get(self.conn, "a.example")["password"], "Reset#Pass1")
        self.assertTrue(self.raw("a.example").startswith("dpapi:"))

    def test_legacy_plain_text_is_migrated(self):
        self.conn.execute("INSERT INTO ats_accounts (host, ats, email, password) "
                          "VALUES ('old.example', 'workday', 'e', 'Plain#Pass1')")
        self.conn.commit()
        self.assertEqual(accounts.all(self.conn)[0]["password"], "Plain#Pass1")
        self.assertTrue(self.raw("old.example").startswith("dpapi:"))


if __name__ == "__main__":
    unittest.main()
