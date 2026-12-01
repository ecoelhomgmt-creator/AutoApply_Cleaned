import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from app import llm
from unittest.mock import MagicMock
import worker

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('portable_setup', ROOT / 'scripts/setup.py')
setup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(setup)
privacy_spec = importlib.util.spec_from_file_location('public_privacy', ROOT / 'scripts/check_public.py')
privacy = importlib.util.module_from_spec(privacy_spec)
privacy_spec.loader.exec_module(privacy)


class PortableSetupTest(unittest.TestCase):
    def test_private_artifacts_are_refused_even_if_force_added(self):
        for path in ['profile.yaml', '.env', 'materials/resume.pdf', 'evals/pages/auth.html', '.run/chat.json', '.browser-profile-w2/Default/Cookies']:
            self.assertTrue(privacy.findings(path, ''), path)
        self.assertEqual(privacy.findings('profile.example.yaml', 'email: alex@example.com'), [])

    def test_credential_findings_never_include_the_value(self):
        value = 'sk-' + 'a' * 30
        issues = privacy.findings('config.py', 'KEY = ' + repr(value))
        self.assertIn('provider token', issues)
        self.assertNotIn(value, str(issues))
        self.assertIn('credential assignment', privacy.findings('settings.yaml', 'API_KEY: ' + 'z' * 24))

    def test_missing_chrome_uses_installed_chromium(self):
        from playwright.sync_api import Error
        playwright = MagicMock()
        playwright.chromium.launch_persistent_context.side_effect = [Error('Chrome executable not found'), 'chromium-context']
        with patch.object(worker.Browser, '_playwright', return_value=playwright):
            self.assertEqual(worker.Browser()._chrome(), 'chromium-context')
        calls = playwright.chromium.launch_persistent_context.call_args_list
        self.assertEqual(calls[0].kwargs['channel'], 'chrome')
        self.assertNotIn('channel', calls[1].kwargs)

    def test_other_browser_errors_stay_visible(self):
        from playwright.sync_api import Error
        playwright = MagicMock()
        playwright.chromium.launch_persistent_context.side_effect = Error('Profile is locked')
        with patch.object(worker.Browser, '_playwright', return_value=playwright):
            with self.assertRaisesRegex(Error, 'locked'):
                worker.Browser()._chrome()
        self.assertEqual(playwright.chromium.launch_persistent_context.call_count, 1)

    def test_setup_never_overwrites_private_config(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for name in ['profile', 'boards', 'applied_history']:
                (root / f'{name}.example.yaml').write_text('sample: true\n')
            (root / 'resume').mkdir()
            (root / 'resume/template.example.yaml').write_text('sample: true\n')
            (root / '.env.example').write_text('KEY=\n')
            (root / 'profile.yaml').write_text('keep my private settings\n')
            self.assertNotIn('profile.yaml', setup.initialize(root))
            self.assertEqual(setup.initialize(root), [])
            self.assertEqual((root / 'profile.yaml').read_text(), 'keep my private settings\n')
