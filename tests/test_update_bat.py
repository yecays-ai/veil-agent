import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class UpdateBatTests(unittest.TestCase):
    """Ticket 108: the one-click updater must stay small and never rearrange Lan's checkout."""

    def setUp(self):
        self.text = (ROOT / 'update.bat').read_text(encoding='utf-8')
        self.commands = '\n'.join(line for line in self.text.splitlines()
                                  if not line.lstrip().lower().startswith(('rem', 'echo')))

    def test_never_switches_stashes_or_resets(self):
        for forbidden in ('git stash', 'git switch', 'git checkout', 'git reset', 'git clean'):
            self.assertNotIn(forbidden, self.commands)

    def test_only_fast_forwards_main(self):
        self.assertIn('git merge --ff-only %TARGET%', self.commands)
        self.assertRegex(self.commands, r'if /i not "%BRANCH%"=="main" goto not_main')

    def test_refuses_while_peter_runs(self):
        self.assertIn('IMAGENAME eq VEIL.exe', self.commands)
        self.assertIn('session.lock', self.commands)
        self.assertLess(self.commands.index('goto still_running'), self.commands.index('git merge'))

    def test_uses_the_same_desktop_packager_as_update_main(self):
        command = 'call npm run package -- --if-stale'
        self.assertIn(command, self.commands)
        self.assertIn(command, (ROOT / 'update-main.cmd').read_text(encoding='utf-8'))

    def test_update_reopens_through_the_desktop_launcher(self):
        self.assertNotIn('start "" "%EXE%"', self.commands)
        self.assertIn('call start-desktop.bat', self.commands)

    def test_runs_from_a_copy_because_pull_may_rewrite_it(self):
        self.assertIn('--running-copy', self.commands)
        self.assertLess(self.commands.index('update-running.bat'), self.commands.index('git merge'))

    def test_helper_scripts_are_found_from_the_agent_folder_not_the_running_copy(self):
        # The running copy lives in .local-tmp, so %~dp0 would point there (ticket 170).
        self.assertNotIn('%~dp0scripts', self.commands)
        self.assertIn('-File "%CD%\\scripts\\install-nowhere.ps1"', self.commands)

    def test_backs_up_before_pulling_and_stops_when_the_backup_fails(self):
        # Ticket 197: a failed backup stops the update before any code changes.
        self.assertLess(self.commands.index('backup_restore pre-update'), self.commands.index('git merge'))
        self.assertLess(self.commands.index('git fetch origin main'), self.commands.index('backup_restore pre-update'))
        self.assertRegex(self.commands, r'pre-update\s*\n\s*if errorlevel 1 goto backup_failed')
        failed = self.text[self.text.index(':backup_failed'):self.text.index(':pull_failed')]
        self.assertIn('goto stop', failed)
        self.assertNotIn('git merge', failed)

    def test_skipping_the_backup_needs_an_explicit_flag_and_is_announced(self):
        self.assertIn('if /i "%~3"=="--skip-backup" goto backup_skipped', self.commands)
        self.assertIn('\n:backup_skipped\n', self.text.replace('\r\n', '\n'))
        self.assertIn('WARNING: --skip-backup', self.text)
        self.assertIn('--running-copy "%~dp0." %1', self.commands)

    def test_no_backup_is_made_when_the_code_is_already_current(self):
        self.assertIn('git rev-list --count HEAD..%TARGET%', self.commands)
        self.assertIn('if "%BEHIND%"=="0" goto backup_done', self.commands)
        self.assertIn('\n:backup_done\n', self.text.replace('\r\n', '\n'))

    def test_checked_revision_does_not_follow_a_new_push(self):
        # Advance the remote after the backup decision, before applying the exact Git command.
        def _git(path, *args):
            return subprocess.run(['git', '-c', 'safe.directory=' + path.as_posix(), *args], cwd=path,
                                  check=True, capture_output=True, text=True).stdout.strip()

        with tempfile.TemporaryDirectory() as temp:
            repo, remote = Path(temp) / 'checkout', Path(temp) / 'origin'
            remote.mkdir()
            _git(remote, 'init', '-b', 'main')
            _git(remote, 'config', 'user.name', 'Fixture')
            _git(remote, 'config', 'user.email', 'fixture@example.invalid')
            _git(remote, 'commit', '--allow-empty', '-m', 'base')
            _git(remote, 'clone', str(remote), str(repo))
            apply = next(line for line in self.commands.splitlines()
                         if line.startswith(('git merge ', 'git pull ')))
            for index in range(2):
                _git(repo, 'fetch', 'origin', 'main')
                checked = _git(repo, 'rev-parse', 'FETCH_HEAD')
                self.assertEqual(_git(repo, 'rev-list', '--count', 'HEAD..' + checked), str(index))
                _git(remote, 'commit', '--allow-empty', '-m', 'new')
                _git(repo, *apply.replace('%TARGET%', checked).split()[1:])
                self.assertEqual(_git(repo, 'rev-parse', 'HEAD'), checked)
            _git(repo, 'fetch', 'origin', 'main')
            _git(repo, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                 'commit', '--allow-empty', '-m', 'diverge')
            local = _git(repo, 'rev-parse', 'HEAD')
            with self.assertRaises(subprocess.CalledProcessError):
                _git(repo, *apply.replace('%TARGET%', _git(remote, 'rev-parse', 'HEAD')).split()[1:])
            self.assertEqual(_git(repo, 'rev-parse', 'HEAD'), local)

    def test_checked_out_with_windows_line_endings(self):
        attributes = (ROOT / '.gitattributes').read_text(encoding='utf-8')
        self.assertTrue(re.search(r'^update\.bat\s+text\s+eol=crlf$', attributes, re.M))


if __name__ == '__main__':
    unittest.main()
