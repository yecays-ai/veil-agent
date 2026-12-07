from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from veil.system import backup_restore

REPO = Path(__file__).resolve().parents[1]


class BackupFixture:
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=REPO)
        self.base = Path(self.temp.name)
        self.source = self.base / "source"
        self.backups = self.base / "external-backups"
        self.target = self.base / "restored-project"
        self._make_project(self.source)

    def tearDown(self):
        self.temp.cleanup()

    @staticmethod
    def _make_project(root):
        (root / "data" / "fixture" / "memory" / "_agent").mkdir(parents=True)
        (root / "data" / "fixture" / "workspace").mkdir(parents=True)
        (root / "characters" / "fixture").mkdir(parents=True)
        (root / "persona").mkdir()
        (root / ".env").write_bytes(b"FAKE_API_KEY=fiction-only\n")
        (root / "persona" / "fixture.md").write_bytes(b"fictional persona\r\n")
        (root / "characters" / "fixture" / "character.toml").write_text(
            'name = "Fixture"\npersona = "persona/fixture.md"\n', encoding="utf-8"
        )
        (root / "data" / "costs.jsonl").write_bytes(b'{"type":"settle"}\n')
        (root / "data" / "fixture" / "chat.jsonl").write_bytes(b'{"role":"user","content":"fiction"}\n')
        (root / "data" / "fixture" / "memory" / "fiction.md").write_bytes(b"synthetic memory\n")
        (root / "data" / "fixture" / "memory" / "_agent" / "state.json").write_bytes(b'{"cursor":1}\n')
        (root / "data" / "fixture" / "memory" / "_agent" / "process.log").write_text(
            "volatile log", encoding="utf-8"
        )
        (root / "data" / "fixture" / "memory" / "_agent" / "ombre.lock").write_bytes(b"0")
        (root / "data" / "fixture" / "memory" / "_agent" / "temporary.tmp").write_text("volatile")
        (root / "data" / "fixture" / "append-grant.json").write_bytes(b'{"path":"fake.txt"}\n')
        (root / "data" / "fixture" / "long-tasks.json").write_bytes(b'{"task":"fiction"}\n')
        (root / "data" / "fixture" / "workspace" / "fiction.txt").write_bytes(b"workspace data")
        (root / "data" / "fixture" / "workspace" / "process.log").write_bytes(b"user data")
        (root / "data" / "fixture" / "workspace" / "ordinary.tmp").write_bytes(b"user temp")
        (root / "data" / "fixture" / "memory" / "_agent" / "nested").mkdir()
        (root / "data" / "fixture" / "memory" / "_agent" / "nested" / "process.log").write_bytes(
            b"persistent nested data"
        )
        (root / "data" / "fixture" / "memory" / "_agent" / "tmp").mkdir()
        (root / "data" / "fixture" / "memory" / "_agent" / "tmp" / "cache.json").write_bytes(
            b"runtime cache"
        )

    def _create(self):
        return backup_restore.create_backup(self.source, self.backups, desktop_dir=None)[0]


class ColdBackupTests(BackupFixture, unittest.TestCase):
    def test_feedback_purge_cli_resumes_and_restores_both_verified_formats(self):
        from types import SimpleNamespace

        from test_p7_s4_console import _init_db
        from veil.brain.experience_feedback import ExperienceFeedbackLedger, prune_feedback_state
        from veil.brain.storage import brain_backup

        role = self.source / 'data' / 'fixture'
        _init_db(role / 'brain.db')
        ledger = ExperienceFeedbackLedger(SimpleNamespace(root=role.parent), role.name)
        private = 'UNIQUE SYNTHETIC REMOVED BODY'
        baseline = [
            {'event_id': 'remove-this', 'role': role.name, 'event_type': 'reflection', 'note': private},
            {'event_id': 'stay', 'role': role.name, 'event_type': 'reflection', 'note': 'KEEP THIS BODY'},
            {'event_id': 'undo', 'role': role.name, 'event_type': 'feedback_restored',
             'removed_event_id': 'remove-this', 'note': private},
        ]
        ledger.path.write_text(''.join(json.dumps(row) + '\n' for row in baseline), encoding='utf-8')
        state_path = role / 'cognitive-consolidation-state.json'
        state = {'processed_feedback_ids': {'remove-this': True, 'stay': True},
                 'pending_commit': {'sent_batch': {'feedback_items': baseline[:2]}}}
        state_path.write_text(json.dumps(state), encoding='utf-8')
        safety_file = ledger.path.with_name(ledger.path.name + '.pre-restore.fixture')
        safety_file.write_bytes(ledger.path.read_bytes())
        cold = self._create()
        bundle = self.backups / 'brain-bundle'
        brain_backup.backup_bundle(role, bundle)
        external = self.base / 'external-export.jsonl'
        external.write_bytes(ledger.path.read_bytes())
        self.assertEqual(len(ledger.purge_events(['remove-this'])), 1)
        self.assertTrue(prune_feedback_state(state, {'remove-this'}))
        state_path.write_text(json.dumps(state), encoding='utf-8')
        cli_args = ['--root', str(self.source), '--scope', str(self.backups)]
        plan_file = self.base / 'approved-plan.json'

        def cli(phase, extra, answer='', success=True):
            stdout, stderr = io.StringIO(), io.StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr), mock.patch('builtins.input', return_value=answer):
                status = backup_restore.main(['purge-feedback', phase, *cli_args, *extra])
            self.assertEqual(status, 0 if success else 1, stderr.getvalue())
            self.assertNotIn(private, stdout.getvalue() + stderr.getvalue())
            self.assertNotIn(str(self.base), stdout.getvalue() + stderr.getvalue())
            return json.loads(stdout.getvalue()) if success else stderr.getvalue()

        old_manifest = (cold / 'manifest.json').read_bytes()
        plan = cli('plan', ['--role', role.name, '--event-id', 'remove-this'])
        self.assertTrue(any(row['format'] == 'bundle' and row['affected'] for row in plan['copies']))
        self.assertTrue(any(row['format'] == 'restore-file' and row['affected'] for row in plan['copies']))
        self.assertEqual(old_manifest, (cold / 'manifest.json').read_bytes())
        self.assertTrue(plan['out_of_scope'])
        plan_file.write_text(json.dumps(plan), encoding='utf-8')
        args = ['--plan', str(plan_file)]
        rewrite, erase = 'REWRITE ' + plan['approval'], 'ERASE ' + plan['approval']
        denied = subprocess.run(
            [sys.executable, '-m', 'veil.system.backup_restore', 'purge-feedback', 'apply', *cli_args, *args],
            input='DECLINE\n', text=True, encoding='utf-8', capture_output=True, cwd=REPO, check=False,
            env={**os.environ, 'PYTHONIOENCODING': 'utf-8'},
        )
        self.assertEqual(denied.returncode, 1, denied.stderr)
        self.assertIn('未授权', denied.stderr)
        self.assertNotIn('Traceback', denied.stderr)
        with mock.patch.object(backup_restore, '_check_free_space', side_effect=OSError('fictional disk full')):
            cli('apply', args, rewrite, success=False)
        self.assertEqual(old_manifest, (cold / 'manifest.json').read_bytes())
        cli('finalize', args, erase, success=False)

        original_feedback = cold / 'payload/data/fixture/experience-feedback.jsonl'
        correct = original_feedback.read_bytes()
        original_feedback.write_bytes(correct + b'corrupted')
        rejected_plan = cli('plan', ['--role', role.name, '--event-id', 'remove-this'])
        self.assertTrue(any(row.get('blocked') for row in rejected_plan['copies']))
        cli('apply', args, rewrite, success=False)
        original_feedback.write_bytes(correct)

        interrupted_build = cold.with_name(f'.{cold.name}.veil-feedback-{plan["approval"][:32]}.building')
        interrupted_build.mkdir()
        (interrupted_build / 'incomplete-fixture').write_text('unfinished generated copy', encoding='utf-8')
        new_backup = self.backups / 'VEIL-Agent-Backup-later-discovery'
        backup_restore.shutil.copytree(cold, new_backup)
        cli('apply', args, rewrite, success=False)
        new_backup.rename(self.base / 'unapproved-copy')

        # Interrupt precisely after old bundle rename and before installation.
        original_replace = os.replace
        def interrupt_install(source, target):
            if str(source).endswith('.stage') and Path(target) == bundle:
                raise OSError('fixture interrupted installation')
            return original_replace(source, target)
        with mock.patch('os.replace', side_effect=interrupt_install):
            cli('apply', args, rewrite, success=False)
        self.assertFalse(bundle.exists())
        self.assertFalse(interrupted_build.exists())
        self.assertGreater(cli('apply', args, rewrite)['originals_remaining'], 0)
        interrupted_plan = cli('plan', ['--role', role.name, '--event-id', 'remove-this'])
        self.assertTrue(any(row.get('pending_plans') for row in interrupted_plan['copies']))
        (self.base / 'unapproved-copy').rename(new_backup)
        cli('finalize', args, erase, success=False)
        expanded = cli('plan', ['--role', role.name, '--event-id', 'remove-this', *args])
        self.assertEqual(len(expanded['copies']), len(plan['copies']) + 1)
        self.assertEqual(sum(row['affected'] for row in expanded['copies']),
                         sum(row['affected'] for row in plan['copies']) + 1)
        self.assertTrue(any(row.get('work_id') for row in expanded['copies']))
        plan_file.write_text(json.dumps(expanded), encoding='utf-8')
        cli('apply', args, rewrite, success=False)
        rewrite, erase = 'REWRITE ' + expanded['approval'], 'ERASE ' + expanded['approval']
        self.assertGreater(cli('apply', args, rewrite)['originals_remaining'], 0)
        held = next(self.backups.glob('.*.original'))
        with self.assertRaises((ValueError, backup_restore.BackupError)):
            if (held / 'bundle-manifest.json').exists():
                brain_backup.restore_bundle(held, self.base / 'held-target')
            else:
                backup_restore.restore_backup(held, self.base / 'held-target', desktop_dir=None)
        self.assertNotIn(private.encode(), (bundle / ledger.path.name).read_bytes())
        self.assertNotIn(private.encode(), safety_file.read_bytes())
        self.assertIn(private, external.read_text(encoding='utf-8'))
        cli('finalize', args, rewrite, success=False)

        # Interrupt irreversible removal after the old generation moves to its erasing slot.
        remove_tree = backup_restore.shutil.rmtree
        def interrupt_erase(path, *args, **kwargs):
            if str(path).endswith('.erasing'):
                raise OSError('fixture interrupted erasure')
            return remove_tree(path, *args, **kwargs)
        with mock.patch.object(backup_restore.shutil, 'rmtree', side_effect=interrupt_erase):
            cli('finalize', args, erase, success=False)
        interrupted = next(self.backups.glob('.*.erasing'))
        unrelated = interrupted / 'not-in-approved-original.txt'
        unrelated.write_text('new unrelated file', encoding='utf-8')
        cli('finalize', args, erase, success=False)
        self.assertEqual(unrelated.read_text(encoding='utf-8'), 'new unrelated file')
        unrelated.unlink()
        if (interrupted / 'README.txt').exists():
            (interrupted / 'README.txt').unlink()  # an already-erased entry remains absent
        receipt = cli('finalize', args, erase)
        self.assertEqual(receipt['originals_remaining'], 0)
        self.assertTrue(receipt['out_of_scope'])
        self.assertEqual(cli('finalize', args, erase)['originals_remaining'], 0)
        self.assertFalse(list(self.backups.glob('*.erasing')))
        for path in self.backups.rglob('*'):
            if path.is_file():
                self.assertNotIn(private.encode(), path.read_bytes())

        backup_restore.restore_backup(cold, self.target, desktop_dir=None)
        restored = self.target / 'data' / role.name
        self.assertEqual((self.target / 'data/costs.jsonl').read_bytes(),
                         (self.source / 'data/costs.jsonl').read_bytes())
        self.assertEqual((restored / 'append-grant.json').read_bytes(), (role / 'append-grant.json').read_bytes())
        self.assertIn(b'KEEP THIS BODY', (restored / ledger.path.name).read_bytes())
        self.assertNotIn(private.encode(), (restored / ledger.path.name).read_bytes())
        brain_target = self.base / 'brain-restored-role'
        brain_backup.restore_bundle(bundle, brain_target)
        self.assertNotIn(private.encode(), (brain_target / ledger.path.name).read_bytes())

    def test_cold_restore_preserves_existing_feedback_tombstone_and_prunes_state(self):
        role = self.source / 'data' / 'fixture'
        journal = role / 'experience-feedback.jsonl'
        journal.write_text(json.dumps({'event_id': 'removed', 'role': role.name, 'note': 'synthetic old body'}) + '\n',
                           encoding='utf-8')
        (role / 'cognitive-consolidation-state.json').write_text(
            json.dumps({'processed_feedback_ids': {'removed': True, 'keep': True}}), encoding='utf-8')
        backup = self._create()
        target_role = self.target / 'data' / role.name
        target_role.mkdir(parents=True)
        future_role = self.target / 'data' / 'later-role'
        future_role.mkdir()
        future_marker = json.dumps({'event_id': 'later-marker', 'role': future_role.name,
                                    'event_type': 'feedback_purged', 'removed_event_id': 'later-removed'})
        (future_role / journal.name).write_text(future_marker + '\n', encoding='utf-8')
        (target_role / journal.name).write_text(
            json.dumps({'event_id': 'marker', 'role': role.name, 'event_type': 'feedback_purged',
                        'removed_event_id': 'removed'}) + '\n', encoding='utf-8')
        backup_restore.restore_backup(backup, self.target, replace=True, confirm=lambda _: 'RESTORE', desktop_dir=None)
        self.assertNotIn('synthetic old body', (target_role / journal.name).read_text(encoding='utf-8'))
        self.assertEqual(json.loads((target_role / 'cognitive-consolidation-state.json').read_text(encoding='utf-8'))
                         ['processed_feedback_ids'], {'keep': True})
        self.assertIn('synthetic old body', (backup / 'payload/data/fixture' / journal.name).read_text(encoding='utf-8'))
        self.assertEqual(json.loads((future_role / journal.name).read_text(encoding='utf-8'))['event_id'], 'later-marker')

    def test_non_replacing_restore_uses_existing_feedback_deletion_evidence(self):
        source_role = self.source / 'data/fixture'
        state = {'pending_commit': {'sent_batch': {'feedback_items': [
            {'event_id': 'purged', 'note': 'synthetic deleted body'},
            {'event_id': 'keep', 'note': 'unrelated synthetic body'},
        ]}}}
        (source_role / 'cognitive-consolidation-state.json').write_text(json.dumps(state), encoding='utf-8')
        backup = self._create()
        target = self.target / 'data/fixture'
        target.mkdir(parents=True)
        journal = target / 'experience-feedback.jsonl'
        marker = {'role': 'fixture', 'event_type': 'feedback_purged', 'removed_event_id': 'purged'}
        journal.write_text(json.dumps(marker) + '\n', encoding='utf-8')
        before = journal.read_bytes()
        backup_restore.restore_backup(backup, self.target, desktop_dir=None)
        self.assertEqual(journal.read_bytes(), before)
        restored = (target / 'cognitive-consolidation-state.json').read_text(encoding='utf-8')
        self.assertNotIn('synthetic deleted body', restored)
        self.assertIn('unrelated synthetic body', restored)

    def test_create_manifest_covers_local_state_and_omits_only_runtime_files(self):
        backup, count = backup_restore.create_backup(self.source, self.backups)
        manifest = backup_restore.verify_backup(backup)
        self.assertEqual(count, len(manifest["files"]))
        paths = {entry["path"] for entry in manifest["files"]}
        self.assertIn("payload/.env", paths)
        self.assertIn("payload/data/costs.jsonl", paths)
        self.assertIn("payload/data/fixture/chat.jsonl", paths)
        self.assertIn("payload/data/fixture/memory/fiction.md", paths)
        self.assertIn("payload/data/fixture/memory/_agent/state.json", paths)
        self.assertIn("payload/data/fixture/append-grant.json", paths)
        self.assertIn("payload/data/fixture/long-tasks.json", paths)
        self.assertIn("payload/data/fixture/workspace/fiction.txt", paths)
        self.assertIn("payload/data/fixture/workspace/process.log", paths)
        self.assertIn("payload/data/fixture/workspace/ordinary.tmp", paths)
        self.assertIn("payload/data/fixture/memory/_agent/nested/process.log", paths)
        self.assertNotIn("payload/data/fixture/memory/_agent/process.log", paths)
        self.assertNotIn("payload/data/fixture/memory/_agent/ombre.lock", paths)
        self.assertNotIn("payload/data/fixture/memory/_agent/temporary.tmp", paths)
        self.assertNotIn("payload/data/fixture/memory/_agent/tmp/cache.json", paths)
        self.assertEqual(
            (backup / "payload/data/fixture/memory/fiction.md").read_bytes(), b"synthetic memory\n"
        )
        self.assertIn("does not encrypt", (backup / "README.txt").read_text(encoding="utf-8"))

    def test_backup_destination_inside_project_is_rejected(self):
        with self.assertRaises(backup_restore.BackupError):
            backup_restore.create_backup(self.source, self.source / "data" / "backup")

    def test_running_chat_lock_blocks_backup_without_copying_data(self):
        lock_path = self.source / "data" / "session.lock"
        code = (
            "from pathlib import Path; import sys; from veil.system.backup_restore import _FileLock; "
            "lock=_FileLock(Path(sys.argv[1]), create=True); print('ready', flush=True); "
            "sys.stdin.readline(); lock.close()"
        )
        process = subprocess.Popen(
            [sys.executable, "-c", code, str(lock_path)], cwd=REPO,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            self.assertEqual(process.stdout.readline().strip(), "ready")
            with self.assertRaises(backup_restore.BackupError):
                backup_restore.create_backup(self.source, self.backups)
            self.assertFalse(list(self.backups.glob("VEIL-Agent-Backup-*")))
        finally:
            process.stdin.write("\n")
            process.stdin.flush()
            process.wait(timeout=5)
            process.stdin.close()
            process.stdout.close()
            process.stderr.close()

    def test_corruption_is_detected_before_target_changes(self):
        backup = self._create()
        (backup / "payload/data/fixture/chat.jsonl").write_bytes(b"corrupt")
        self.target.mkdir()
        marker = self.target / "keep.txt"
        marker.write_bytes(b"keep exactly")
        with self.assertRaisesRegex(backup_restore.BackupError, "完整性校验失败"):
            backup_restore.restore_backup(backup, self.target)
        self.assertEqual(marker.read_bytes(), b"keep exactly")
        self.assertEqual(list(self.target.iterdir()), [marker])

    def test_conflicts_are_refused_by_default_and_never_overwritten(self):
        backup = self._create()
        self.target.mkdir()
        existing = self.target / ".env"
        existing.write_bytes(b"KEEP=existing\n")
        with self.assertRaisesRegex(backup_restore.BackupError, "未覆盖任何内容"):
            backup_restore.restore_backup(backup, self.target)
        self.assertEqual(existing.read_bytes(), b"KEEP=existing\n")
        self.assertEqual(list(self.target.iterdir()), [existing])

    def test_explicit_replace_preserves_safety_copy_before_restore(self):
        backup = self._create()
        self.target.mkdir()
        existing = self.target / ".env"
        existing.write_bytes(b"OLD_SECRET=fake\n")
        old_memory = self.target / "data" / "fixture" / "memory" / "added-after-backup.md"
        old_memory.parent.mkdir(parents=True)
        old_memory.write_bytes(b"fictional memory created after backup\n")
        (self.target / "data" / "session.lock").write_bytes(b"0")
        old_ombre_lock = self.target / "data" / "fixture" / "memory" / "_agent" / "ombre.lock"
        old_ombre_lock.parent.mkdir(parents=True)
        old_ombre_lock.write_bytes(b"0")
        old_character = self.target / "characters" / "fixture" / "extra.txt"
        old_character.parent.mkdir(parents=True)
        old_character.write_bytes(b"old character data\n")
        old_persona = self.target / "persona" / "extra.md"
        old_persona.parent.mkdir(parents=True)
        old_persona.write_bytes(b"old persona data\n")
        count, safety = backup_restore.restore_backup(
            backup, self.target, replace=True, confirm=lambda _: "RESTORE"
        )
        self.assertGreater(count, 0)
        self.assertFalse((self.target / backup_restore.RECOVERY_MARKER_NAME).exists())
        self.assertEqual(existing.read_bytes(), b"FAKE_API_KEY=fiction-only\n")
        self.assertEqual((safety / ".env").read_bytes(), b"OLD_SECRET=fake\n")
        self.assertEqual(
            (safety / "data" / "fixture" / "memory" / "added-after-backup.md").read_bytes(),
            b"fictional memory created after backup\n",
        )
        self.assertTrue((safety / "data" / "session.lock").exists())
        self.assertTrue((safety / "data" / "fixture" / "memory" / "_agent" / "ombre.lock").exists())
        self.assertEqual((safety / "characters" / "fixture" / "extra.txt").read_bytes(), b"old character data\n")
        self.assertEqual((safety / "persona" / "extra.md").read_bytes(), b"old persona data\n")
        self.assertFalse((self.target / "data" / "fixture" / "memory" / "added-after-backup.md").exists())
        self.assertFalse((self.target / "characters" / "fixture" / "extra.txt").exists())
        self.assertFalse((self.target / "persona" / "extra.md").exists())

    def test_failed_replace_moves_original_components_back_as_a_unit(self):
        backup = self._create()
        self.target.mkdir()
        existing = self.target / ".env"
        existing.write_bytes(b"OLD=keep\n")
        old_memory = self.target / "data" / "fixture" / "memory" / "preserve.md"
        old_memory.parent.mkdir(parents=True)
        old_memory.write_bytes(b"old memory\n")
        (self.target / "data" / "session.lock").write_bytes(b"0")
        old_ombre_lock = self.target / "data" / "fixture" / "memory" / "_agent" / "ombre.lock"
        old_ombre_lock.parent.mkdir(parents=True)
        old_ombre_lock.write_bytes(b"0")
        old_character = self.target / "characters" / "fixture" / "keep.txt"
        old_character.parent.mkdir(parents=True)
        old_character.write_bytes(b"old character\n")
        original = backup_restore.os.replace
        failed = False

        def fail_first_install(source, destination):
            nonlocal failed
            source = Path(source)
            destination = Path(destination)
            if not failed and source.parent.name.startswith(".veil-restore-stage-"):
                failed = True
                raise OSError("simulated destination failure")
            return original(source, destination)

        with mock.patch.object(backup_restore.os, "replace", side_effect=fail_first_install):
            with self.assertRaisesRegex(OSError, "simulated destination failure"):
                backup_restore.restore_backup(
                    backup, self.target, replace=True, confirm=lambda _: "RESTORE"
                )
        self.assertEqual(existing.read_bytes(), b"OLD=keep\n")
        self.assertEqual(old_memory.read_bytes(), b"old memory\n")
        self.assertTrue((self.target / "data" / "session.lock").exists())
        self.assertTrue(old_ombre_lock.exists())
        self.assertEqual(old_character.read_bytes(), b"old character\n")
        self.assertEqual(len(list(self.base.glob("restored-project.before-restore-*"))), 0)
        self.assertFalse((self.target / backup_restore.RECOVERY_MARKER_NAME).exists())

    def test_failed_restore_to_new_target_removes_partial_target(self):
        backup = self._create()

        def fail_first(source, destination):
            raise OSError("simulated destination failure")

        with mock.patch.object(backup_restore, "_copy_atomic", side_effect=fail_first):
            with self.assertRaisesRegex(OSError, "simulated destination failure"):
                backup_restore.restore_backup(backup, self.target)
        self.assertFalse(self.target.exists())

    def test_unsupported_layout_is_rejected_even_with_valid_manifest_checksum(self):
        backup = self._create()
        manifest_path = backup / backup_restore.MANIFEST_NAME
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["data_layout_version"] = 999
        raw = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode()
        manifest_path.write_bytes(raw)
        (backup / backup_restore.MANIFEST_HASH_NAME).write_text(
            hashlib.sha256(raw).hexdigest() + "  manifest.json\n", encoding="ascii"
        )
        with self.assertRaisesRegex(backup_restore.BackupError, "不受当前程序支持"):
            backup_restore.verify_backup(backup)

    def test_manifest_symlink_is_rejected(self):
        backup = self._create()
        manifest = backup / backup_restore.MANIFEST_NAME
        target = self.base / "manifest-target.json"
        target.write_bytes(manifest.read_bytes())
        manifest.unlink()
        try:
            manifest.symlink_to(target)
        except (OSError, NotImplementedError):
            manifest.write_bytes(target.read_bytes())
            original_is_symlink = Path.is_symlink

            def is_manifest_symlink(path):
                return path == manifest or original_is_symlink(path)

            with mock.patch.object(Path, "is_symlink", is_manifest_symlink):
                with self.assertRaisesRegex(backup_restore.BackupError, "备份缺少必要项目"):
                    backup_restore.verify_backup(backup)
        else:
            with self.assertRaisesRegex(backup_restore.BackupError, "备份缺少必要项目"):
                backup_restore.verify_backup(backup)


class DesktopAndRecoveryTests(BackupFixture, unittest.TestCase):
    """Ticket 197: desktop data, interruption guidance, pre-update backup, leftovers."""

    def _desktop(self, name="desktop-appdata"):
        folder = self.base / name
        folder.mkdir()
        (folder / "desktop.json").write_text('{"size": 320, "backgroundExt": ".png"}', encoding="utf-8")
        (folder / "appearance-background.png").write_bytes(b"fake png bytes")
        (folder / "attachments" / "abc").mkdir(parents=True)
        (folder / "attachments" / "abc" / "page.html").write_bytes(b"cache copy")
        (folder / "session-data").mkdir()
        (folder / "session-data" / "Cookies").write_bytes(b"chromium")
        return folder

    def test_desktop_settings_and_background_are_saved_but_caches_are_not(self):
        desktop = self._desktop()
        backup, _ = backup_restore.create_backup(self.source, self.backups, desktop_dir=desktop)
        manifest = backup_restore.verify_backup(backup)
        paths = {entry["path"] for entry in manifest["files"]}
        self.assertIn("payload/desktop-data/desktop.json", paths)
        self.assertIn("payload/desktop-data/appearance-background.png", paths)
        self.assertFalse([path for path in paths if "attachments" in path or "session-data" in path])
        self.assertEqual(manifest["components"][-1], "desktop-data")

    def test_backup_without_desktop_data_keeps_the_original_component_list(self):
        backup, _ = backup_restore.create_backup(self.source, self.backups, desktop_dir=self.base / "missing")
        self.assertEqual(backup_restore.verify_backup(backup)["components"], list(backup_restore.PAYLOAD_ROOTS))

    def test_half_written_desktop_settings_stop_the_backup(self):
        desktop = self._desktop()
        (desktop / "desktop.json").write_text('{"size": 3', encoding="utf-8")
        with self.assertRaisesRegex(backup_restore.BackupError, "桌面端设置文件"):
            backup_restore.create_backup(self.source, self.backups, desktop_dir=desktop)
        self.assertEqual(list(self.backups.glob("*")), [])

    def test_unregistered_desktop_file_in_manifest_is_rejected(self):
        desktop = self._desktop()
        backup, _ = backup_restore.create_backup(self.source, self.backups, desktop_dir=desktop)
        (backup / "payload" / "desktop-data" / "evil.exe").write_bytes(b"x")
        with self.assertRaises(backup_restore.BackupError):
            backup_restore.verify_backup(backup)

    def test_restore_writes_desktop_data_only_to_an_empty_idle_location(self):
        backup, _ = backup_restore.create_backup(self.source, self.backups, desktop_dir=self._desktop())
        fresh = self.base / "fresh-appdata"
        messages = []
        backup_restore.restore_backup(backup, self.target, desktop_dir=fresh,
                                      desktop_running=lambda: False, notice=messages.append)
        self.assertEqual((fresh / "appearance-background.png").read_bytes(), b"fake png bytes")
        self.assertIn(str(fresh), messages[-1])

    def test_restore_never_overwrites_a_running_or_existing_desktop_config(self):
        backup, _ = backup_restore.create_backup(self.source, self.backups, desktop_dir=self._desktop())
        seen_side = set()
        for index, (running, existing) in enumerate([(True, False), (False, True)]):
            live = self.base / f"live-{index}"
            live.mkdir()
            if existing:
                (live / "desktop.json").write_text('{"size": 999}', encoding="utf-8")
            target = self.base / f"target-{index}"
            messages = []
            backup_restore.restore_backup(backup, target, desktop_dir=live,
                                          desktop_running=lambda running=running: running,
                                          notice=messages.append)
            self.assertFalse((live / "appearance-background.png").exists())
            if existing:
                self.assertEqual((live / "desktop.json").read_text(encoding="utf-8"), '{"size": 999}')
            side = [path for path in self.base.glob("restored-desktop-data-*")
                    if path not in seen_side]
            seen_side.update(side)
            self.assertEqual(len(side), 1)
            self.assertEqual(side[0].parent, target.parent)
            self.assertEqual((side[0] / "desktop.json").read_text(encoding="utf-8"),
                             '{"size": 320, "backgroundExt": ".png"}')
            self.assertIn("没有写入当前位置", messages[-1])

    def test_old_backups_without_desktop_data_still_restore(self):
        backup, _ = backup_restore.create_backup(self.source, self.backups, desktop_dir=None)
        count, _ = backup_restore.restore_backup(backup, self.target, desktop_dir=self.base / "unused")
        self.assertGreater(count, 0)

    def test_runtime_leftovers_are_not_backed_up_but_user_files_are(self):
        (self.source / "data" / "web_service.json").write_text('{"port":1,"token":"x"}', encoding="utf-8")
        (self.source / "data" / "costs.tmp").write_text("stale", encoding="utf-8")
        (self.source / "data" / "fixture" / "chat.tmp").write_text("stale", encoding="utf-8")
        backup, _ = backup_restore.create_backup(self.source, self.backups, desktop_dir=None)
        paths = {entry["path"] for entry in backup_restore.verify_backup(backup)["files"]}
        self.assertNotIn("payload/data/web_service.json", paths)
        self.assertNotIn("payload/data/costs.tmp", paths)
        self.assertNotIn("payload/data/fixture/chat.tmp", paths)
        self.assertIn("payload/data/fixture/workspace/ordinary.tmp", paths)

    def test_ctrl_c_during_backup_leaves_no_staging_folder(self):
        with mock.patch.object(backup_restore.shutil, "copy2", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                backup_restore.create_backup(self.source, self.backups, desktop_dir=None)
        self.assertEqual(list(self.backups.iterdir()), [])

    def test_not_enough_disk_space_is_reported_before_anything_is_written(self):
        class Usage:
            free = 1024
        with mock.patch.object(backup_restore.shutil, "disk_usage", return_value=Usage):
            with self.assertRaisesRegex(backup_restore.BackupError, "磁盘空间不足"):
                backup_restore.create_backup(self.source, self.backups, desktop_dir=None)
        self.assertEqual(list(self.backups.iterdir()), [])

    def _interrupt_replace(self, backup):
        self.target.mkdir()
        (self.target / ".env").write_bytes(b"OLD=real\n")
        (self.target / "data" / "fixture").mkdir(parents=True)
        (self.target / "data" / "fixture" / "chat.jsonl").write_bytes(b"real current chat\n")
        original = backup_restore.os.replace
        calls = {"n": 0}

        def die(source, destination):
            calls["n"] += 1
            result = original(source, destination)
            if calls["n"] == 4:
                raise KeyboardInterrupt
            return result

        with mock.patch.object(backup_restore.os, "replace", side_effect=die):
            with self.assertRaises(KeyboardInterrupt):
                backup_restore.restore_backup(backup, self.target, replace=True,
                                              confirm=lambda _: "RESTORE", desktop_dir=None)

    def test_interrupted_restore_tells_where_the_real_data_is_and_rerun_keeps_it(self):
        backup = self._create()
        self._interrupt_replace(backup)
        marker = json.loads((self.target / backup_restore.RECOVERY_MARKER_NAME).read_text(encoding="utf-8"))
        first_safety = Path(marker["original_safety_copy"])
        self.assertEqual((first_safety / "data" / "fixture" / "chat.jsonl").read_bytes(), b"real current chat\n")
        from veil.core.veil_agent import Store, UserError
        with self.assertRaises(UserError) as caught:
            Store(self.target / "data")
        text = str(caught.exception)
        self.assertIn(str(first_safety), text)
        self.assertIn("backup_restore.py restore --backup", text)
        self.assertIn("--replace", text)
        messages = []
        _, second_safety = backup_restore.restore_backup(
            backup, self.target, replace=True, confirm=lambda _: "RESTORE",
            desktop_dir=None, notice=messages.append)
        self.assertNotEqual(first_safety, second_safety)
        self.assertTrue(first_safety.exists() and second_safety.exists())
        self.assertFalse((self.target / backup_restore.RECOVERY_MARKER_NAME).exists())
        self.assertTrue(any(str(first_safety) in message and "才是你原来的数据" in message for message in messages))

    def test_a_failed_rerun_does_not_make_a_half_restored_folder_look_finished(self):
        backup = self._create()
        self._interrupt_replace(backup)
        first = json.loads((self.target / backup_restore.RECOVERY_MARKER_NAME).read_text(encoding="utf-8"))
        original = backup_restore.os.replace

        def fail_install(source, destination):
            if Path(source).parent.name.startswith(".veil-restore-stage-"):
                raise OSError("simulated failure")
            return original(source, destination)

        with mock.patch.object(backup_restore.os, "replace", side_effect=fail_install):
            with self.assertRaisesRegex(OSError, "simulated failure"):
                backup_restore.restore_backup(backup, self.target, replace=True,
                                              confirm=lambda _: "RESTORE", desktop_dir=None)
        again = json.loads((self.target / backup_restore.RECOVERY_MARKER_NAME).read_text(encoding="utf-8"))
        self.assertEqual(again["original_safety_copy"], first["original_safety_copy"])

    def test_pre_update_needs_a_backup_folder_and_never_silently_skips(self):
        with mock.patch.dict(backup_restore.os.environ, {}, clear=False):
            backup_restore.os.environ.pop(backup_restore.BACKUP_DIR_KEY, None)
            with self.assertRaisesRegex(backup_restore.BackupError, "VEIL_BACKUP_DIR"):
                backup_restore.pre_update_backup(self.source)

    def test_pre_update_reads_the_folder_from_env_file_with_quotes(self):
        with mock.patch.dict(backup_restore.os.environ, {}, clear=False):
            backup_restore.os.environ.pop(backup_restore.BACKUP_DIR_KEY, None)
            with (self.source / ".env").open("a", encoding="utf-8") as handle:
                handle.write(f'VEIL_BACKUP_DIR="{self.backups}"\n')
            with mock.patch.object(backup_restore, "default_desktop_dir", return_value=None):
                path, count = backup_restore.pre_update_backup(self.source)
        self.assertTrue(path.parent == self.backups.resolve() and count > 0)

    def test_pre_update_failure_changes_nothing_in_the_project(self):
        before = {p: p.read_bytes() for p in self.source.rglob("*") if p.is_file()}
        with mock.patch.dict(backup_restore.os.environ, {backup_restore.BACKUP_DIR_KEY: str(self.source / "data" / "inside")}):
            with self.assertRaises(backup_restore.BackupError):
                backup_restore.pre_update_backup(self.source)
        self.assertEqual(before, {p: p.read_bytes() for p in self.source.rglob("*") if p.is_file()})

    def test_usage_report_counts_pile_ups_and_deletes_nothing(self):
        copy = self.source / "data" / "fixture" / "memory.backup-20261101T000000Z"
        copy.mkdir()
        (copy / "note.md").write_bytes(b"x" * 2048)
        (self.source / "data" / "stray.tmp").write_bytes(b"y")
        self._create()
        lines = backup_restore.usage_report(self.source, self.backups)
        text = "\n".join(lines)
        self.assertIn("1 份", text)
        self.assertIn("遗留的 .tmp 文件：1 个", text)
        self.assertIn("备份：1 份", text)
        self.assertTrue((copy / "note.md").exists() and (self.source / "data" / "stray.tmp").exists())


if __name__ == "__main__":
    unittest.main()
