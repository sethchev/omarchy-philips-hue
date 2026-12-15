import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / 'cleanup.sh'


class CleanupTests(unittest.TestCase):
    def test_cleanup_treats_quoted_paths_as_data(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            state = home / "state with '''quotes"
            creds = state / 'omarchy/settings/hue.json'
            creds.parent.mkdir(parents=True)
            creds.write_bytes(b'fixture')
            env = {**os.environ, 'HOME': directory, 'XDG_CONFIG_HOME': str(home / 'config'),
                   'XDG_STATE_HOME': str(state)}
            with creds.open('rb') as existing:
                subprocess.run(['bash', str(SCRIPT)], env=env, capture_output=True, check=True)
                self.assertFalse(creds.exists())
                self.assertEqual(existing.read(), bytes(7))
