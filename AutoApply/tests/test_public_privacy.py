"""Offline privacy checks using only fictional data in temporary folders."""
import contextlib
import importlib.util
import io
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location(
    'privacy_check', Path(__file__).resolve().parents[1] / 'scripts/check_public.py')
privacy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(privacy)


class PublicPrivacyTest(unittest.TestCase):
    def scan(self, root, *args):
        output = io.StringIO()
        with patch.object(privacy, 'ROOT', root), contextlib.redirect_stdout(output):
            result = privacy.main(list(args))
        return result, output.getvalue()

    def test_export_without_git_catches_hidden_private_files(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / '.env').write_text('KEY=\n')
            result, output = self.scan(root)
            self.assertEqual(result, 1)
            self.assertIn('local environment file', output)
            (root / '.env').unlink()
            (root / 'profile.example.yaml').write_text('email: alex@example.com\n')
            self.assertEqual(self.scan(root)[0], 0)

    def test_cache_and_private_notes_cannot_be_shared(self):
        for name in ['module.pyc', 'credentials-demo.json', 'resume/template.yaml',
                     'docs/interview-prep/practice.md', 'app/__pycache__/module.pyc']:
            self.assertTrue(privacy.findings(name, ''), name)

    def test_contact_and_machine_path_findings_do_not_disclose_values(self):
        samples = {
            'personal mailbox': 'fictional-applicant' + '@' + 'gmail.com',
            'personal social profile': 'https://www.linkedin.com/' + 'in/fictional-applicant',
            'machine user path': 'C:' + '/Users/' + 'fictional-user/source.py',
            'Unix user path': '/' + 'home/' + 'fictional-user/source.py',
        }
        for category, value in samples.items():
            issues = privacy.findings('sample.txt', value)
            self.assertIn(category, issues)
            self.assertNotIn(value, str(issues))

    @unittest.skipUnless(shutil.which('git'), 'Git unavailable')
    def test_full_scan_includes_ignored_files_and_indexed_secrets(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            def git(*args):
                subprocess.run(['git', *args], cwd=root, check=True, capture_output=True)
            git('init')
            (root / '.gitignore').write_text('.env\n')
            (root / '.env').write_text('KEY=\n')
            self.assertEqual(self.scan(root)[0], 0)
            self.assertEqual(self.scan(root, '--all-files')[0], 1)
            (root / '.env').unlink()
            secret = 'sk-' + 'x' * 30
            (root / 'config.txt').write_text(secret)
            git('add', 'config.txt')
            (root / 'config.txt').write_text('sanitized working copy\n')
            result, output = self.scan(root, '--all-files')
            self.assertEqual(result, 1)
            self.assertIn('provider token', output)
            self.assertNotIn(secret, output)
