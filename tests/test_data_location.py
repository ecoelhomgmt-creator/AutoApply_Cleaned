import os
import tempfile
import unittest
from unittest.mock import patch

from app import db


class DataLocationTest(unittest.TestCase):
    def test_data_dir_file_moves_the_database_and_browser_profile(self):
        with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as local:
            with patch.object(db, "HOME", home), patch.dict(os.environ, {}, clear=False):
                os.environ.pop("AUTOAPPLY_LOCAL", None)
                self.assertEqual(db._local(), os.path.abspath(home))
                with open(os.path.join(home, ".data-dir"), "w", encoding="utf-8") as f:
                    f.write(local + "\n")
                self.assertEqual(db._local(), os.path.abspath(local))

    def test_daily_backup_is_made_once_and_pruned(self):
        with tempfile.TemporaryDirectory() as folder:
            conn = db.connect(":memory:")
            try:
                with patch.object(db, "BACKUPS", folder):
                    self.assertIsNone(db.backup(conn, 0, today="2026-11-01"))
                    for day in ("2026-11-01", "2026-11-02", "2026-11-03"):
                        self.assertTrue(db.backup(conn, 2, today=day))
                    self.assertIsNone(db.backup(conn, 2, today="2026-11-03"))
                    self.assertEqual(sorted(os.listdir(folder)),
                                     ["autoapply-2026-11-02.db", "autoapply-2026-11-03.db"])
                    copy = db.sqlite3.connect(os.path.join(folder, "autoapply-2026-11-03.db"))
                    try:
                        self.assertEqual(copy.execute("SELECT COUNT(*) FROM queue").fetchone()[0], 1)
                    finally:
                        copy.close()
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
