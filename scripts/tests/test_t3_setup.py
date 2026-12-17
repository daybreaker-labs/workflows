import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


class SetupTest(unittest.TestCase):
    def test_worktree_isolation_and_custom_hooks(self):
        with tempfile.TemporaryDirectory() as tmp:
            primary = Path(tmp) / 'primary'
            primary.mkdir()
            def git(*args, cwd=primary):
                return subprocess.run(['git', *args], cwd=cwd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True).stdout.strip()
            git('init', '-b', 'main')
            git('config', 'user.name', 'Test')
            git('config', 'user.email', 'test@example.com')
            (primary / 'scripts').mkdir()
            (primary / '.githooks').mkdir()
            (primary / '.githooks/pre-push').write_text('#!/bin/sh\n')
            shutil.copy(Path(__file__).resolve().parents[1] / 't3', primary / 'scripts/t3')
            git('add', '.')
            git('commit', '-m', 'fixture')
            linked = Path(tmp) / 'linked'
            git('worktree', 'add', '-b', 'task', str(linked))
            setup = linked / 'scripts/t3'
            subprocess.run([setup, 'setup'], cwd=linked, check=True)
            subprocess.run([setup, 'setup'], cwd=linked, check=True)
            self.assertEqual(git('config', '--get', 'core.hooksPath', cwd=linked), '.githooks')
            self.assertNotEqual(subprocess.run(['git', 'config', '--get', 'core.hooksPath'], cwd=primary).returncode, 0)
            git('config', '--worktree', 'core.hooksPath', '/custom', cwd=linked)
            self.assertNotEqual(subprocess.run([setup, 'setup'], cwd=linked, capture_output=True).returncode, 0)
            self.assertEqual(git('config', '--get', 'core.hooksPath', cwd=linked), '/custom')
            self.assertNotEqual(subprocess.run([primary / 'scripts/t3', 'setup'], cwd=primary, capture_output=True).returncode, 0)


if __name__ == '__main__':
    unittest.main()
