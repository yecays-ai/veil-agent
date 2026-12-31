import hashlib
import json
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
    def _write_files(root, files):
        for relative, content in files.items():
            target = root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)

    @classmethod
    def _make_project(cls, root):
        cls._write_files(root, {
            ".env": b"FAKE_API_KEY=fiction-only\n",
            "persona/fixture.md": b"fictional persona\r\n",
            "characters/fixture/character.toml": b'name = "Fixture"\npersona = "persona/fixture.md"\n',
            "data/costs.jsonl": b'{"type":"settle"}\n',
            **{"data/fixture/" + name: content for name, content in {
                "chat.jsonl": b'{"role":"user","content":"fiction"}\n',
                "memory/fiction.md": b"synthetic memory\n",
                "memory/_agent/state.json": b'{"cursor":1}\n',
                "memory/_agent/process.log": b"volatile log",
                "memory/_agent/ombre.lock": b"0",
                "memory/_agent/temporary.tmp": b"volatile",
                "memory/_agent/nested/process.log": b"persistent nested data",
                "memory/_agent/tmp/cache.json": b"runtime cache",
                "append-grant.json": b'{"path":"fake.txt"}\n',
                "long-tasks.json": b'{"task":"fiction"}\n',
                "workspace/fiction.txt": b"workspace data",
                "workspace/process.log": b"user data",
                "workspace/ordinary.tmp": b"user temp",
            }.items()},
        })

    def _create(self):
        return backup_restore.create_backup(self.source, self.backups, desktop_dir=None)[0]


class ColdBackupTests(BackupFixture, unittest.TestCase):
    def test_old_only_calendar_or_invalid_database_cannot_replace_current_data(self):
        import sqlite3
        from contextlib import closing

        from veil.life.calendar_db import SCHEMA_VERSION, create_schema

        def database(version, damage=None):
            with tempfile.TemporaryDirectory(dir=self.base) as folder:
                path = Path(folder) / "calendar.sqlite3"
                with closing(sqlite3.connect(path)) as db:
                    db.execute(f"PRAGMA user_version={version}")
                    if damage:
                        create_schema(db)
                        db.execute(damage)
                        self.assertEqual(db.execute("PRAGMA quick_check").fetchone(), ("ok",))
                return path.read_bytes()

        self._write_files(self.target, {"data/fixture/chat.jsonl": b"keep"})
        role = self.source / "data/second"
        role.mkdir()
        cases = (None, b"", b"not a database", database(4), database(SCHEMA_VERSION),
                 database(SCHEMA_VERSION, "DROP TABLE checks"),
                 database(SCHEMA_VERSION, "ALTER TABLE reminders DROP COLUMN missed"),
                 database(SCHEMA_VERSION, "ALTER TABLE records DROP COLUMN repeat"))
        for case, content in enumerate(cases):
            with self.subTest(case=case):
                path = role / "life-records.json" if content is None else role / "calendar.sqlite3"
                path.write_bytes(b'{"records":[]}' if content is None else content)
                backup = self._create()
                with self.assertRaisesRegex(backup_restore.BackupError, "calendar"):
                    backup_restore.restore_backup(backup, self.target, desktop_dir=None, replace=True, confirm=self.fail)
                backup_restore.verify_backup(backup)
                self.assertEqual((self.target / "data/fixture/chat.jsonl").read_bytes(), b"keep")
                path.unlink()

    def test_cold_roundtrip_keeps_local_state_and_qq_receipts_not_runtime_files(self):
        from veil.life.life_records import LifeRecords
        from veil.system.ledger_recovery import Store

        records = LifeRecords(Store(self.source / "data"), "fixture")
        records.write({"kind": "note", "title": "Today"}, "user")
        with records.transaction() as db:
            db.execute("CREATE TABLE archived_diary(id TEXT PRIMARY KEY, body TEXT NOT NULL)")
            db.execute("INSERT INTO archived_diary VALUES ('old', '{}')")
        samples = {
            "life-records.json": b"obsolete",
            "tools.jsonl": b'{"name":"retired_tool","status":"ok"}\n',
            "qq-account.json": b'{"account":"1001","owner":"1200","ws_token":"fiction"}',
            "mcp-services.json": b'{"enabled":true,"services":[{"id":"qq","builtin":true,"enabled":false}]}',
            "qq-social.jsonl": b'{"key":"qq-fixture","account":"1001","state":"unknown"}\n',
            "media/postcard.png": b'fictional image bytes',
            "web_service.json": b'{"port":1,"token":"fixture"}',
            "workspace/project/_agent/tmp/process.log": b"user workspace file",
            "chat.tmp": b"stale",
        }
        self._write_files(self.source / "data/fixture", samples)
        self._write_files(self.source / "data", {"web_service.json": b'{"port":1}', "costs.tmp": b"stale"})
        ghost = {
            "persona/ghost.md": b"Fictional identity for Ghost",
            "characters/ghost/character.toml": b'name = "Ghost"\npersona = "persona/ghost.md"\n',
            **{"data/ghost/" + relative: b"Ghost-only " + relative.encode() for relative in (
                "chat.jsonl", "memory/fiction.md", "long-tasks.json", "append-grant.json", "workspace/fiction.txt",
            )},
        }
        self._write_files(self.source, ghost)
        backup, count = backup_restore.create_backup(self.source, self.backups, desktop_dir=None)
        manifest = backup_restore.verify_backup(backup)
        paths = {entry["path"] for entry in manifest["files"]}
        self.assertEqual(count, len(paths))
        self.assertFalse(paths & {"payload/data/web_service.json", "payload/data/costs.tmp"})
        kept = ("calendar.sqlite3", "life-records.json", "tools.jsonl", "chat.jsonl", "memory/fiction.md", "memory/_agent/state.json", "append-grant.json",
                "long-tasks.json", "workspace/fiction.txt", "workspace/process.log", "workspace/ordinary.tmp",
                "memory/_agent/nested/process.log", "qq-account.json", "mcp-services.json", "qq-social.jsonl",
                "media/postcard.png", "workspace/project/_agent/tmp/process.log")
        dropped = ("memory/_agent/process.log", "memory/_agent/ombre.lock", "memory/_agent/temporary.tmp",
                   "memory/_agent/tmp/cache.json", "chat.tmp")
        self.assertFalse({f"payload/data/fixture/{name}" for name in dropped} & paths)
        self.assertIn("does not encrypt", (backup / "README.txt").read_text(encoding="utf-8"))
        backup_restore.restore_backup(backup, self.target, desktop_dir=None)
        restored = (".env", "data/costs.jsonl", "persona/fixture.md", "characters/fixture/character.toml",
                    *(f"data/fixture/{item}" for item in kept), *ghost)
        for name in restored:
            self.assertIn(f"payload/{name}", paths)
            self.assertEqual((self.target / name).read_bytes(), (self.source / name).read_bytes(), name)
        self.assertNotEqual((self.target / "data/ghost/memory/fiction.md").read_bytes(),
                            (self.target / "data/fixture/memory/fiction.md").read_bytes())

        marker = self.target / "data/fixture/workspace/local-only.txt"
        marker.write_bytes(b"Keep exactly this target")
        (backup / "payload/data/ghost/chat.jsonl").write_bytes(b"Corrupted old Ghost chat")
        with self.assertRaisesRegex(backup_restore.BackupError, "完整性校验失败"):
            backup_restore.restore_backup(backup, self.target, desktop_dir=None)
        self.assertEqual(marker.read_bytes(), b"Keep exactly this target")
        for name in restored:
            self.assertEqual((self.target / name).read_bytes(), (self.source / name).read_bytes(), name)

    def test_profile_revision_database_survives_cold_backup_and_restore(self):
        from veil.brain.learned_context import LearnedContext

        settings = {'file': 'learned-context.json'}
        profile = LearnedContext(self.source / 'data', 'fixture', settings)
        profile.save_section('growth', 'A fictional lesson.')
        versions = profile.read_version_history()
        backup_restore.restore_backup(self._create(), self.target, desktop_dir=None)
        restored = LearnedContext(self.target / 'data', 'fixture', settings)
        self.assertEqual(restored.read()['growth']['text'], 'A fictional lesson.')
        self.assertEqual(restored.read_version_history(), versions)
        self.assertTrue(restored.path.is_file())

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

    def test_older_cold_restore_keeps_sqlite_hard_delete(self):
        import sqlite3
        from contextlib import closing

        from test_p6_s2_write_and_recovery import _init_db, _seed_event, _seed_memory

        from veil.brain.recall.brain_retrieval import search_rows
        from veil.brain.storage.brain_migrate import migrate_role
        from veil.brain.storage.brain_read import BrainRead
        from veil.brain.storage.brain_writer import hard_delete, refresh_digest
        from veil.brain.storage.veil_brain import check_db
        from veil.core.veil_agent import Store

        backup_without_db = self._create()
        role = self.source / "data" / "fixture"
        path = role / "brain.db"
        with closing(_init_db(path)) as db:
            _seed_memory(db, "mem-backup-001", "amberfrog private memory")
            _seed_event(db, "evt-backup-001", "mem-backup-001", "amberfrog private story")
            _seed_memory(db, "control", "pineapple control memory\r\n原文\n")
            with BrainRead(path) as reader:
                original_markdown = reader.raw("control")
            db.execute("UPDATE memories SET is_hidden=1,dont_surface=1,bucket='archive',type='archived' WHERE id='control'")
            original_markdown = original_markdown.replace('type: dynamic', 'type: archived')
            refresh_digest(db)
        backup = self._create()  # Captures current SQLite data.
        store = Store(self.source / "data")
        migrate_role(store, "fixture")
        with BrainRead(path) as reader:
            self.assertEqual(reader.raw("control"), original_markdown)
            self.assertIsInstance(reader.memory("control")["raw_markdown"], bytes)
        with closing(sqlite3.connect(path)) as db:
            hard_delete(db, "mem-backup-001", "privacy deletion after T0")
            marker = db.execute("SELECT * FROM tombstones").fetchone()
            self.assertIsNone(db.execute("SELECT 1 FROM events WHERE event_id='evt-backup-001'").fetchone())

        before = path.read_bytes()
        legacy = role / "events.jsonl"
        legacy.write_text(json.dumps({"event_id": "evt-backup-001", "memory_id": "mem-backup-001",
                                      "story": "amberfrog private story"}) + "\n", encoding="utf-8")
        with self.assertRaisesRegex(backup_restore.BackupError, "不支持仍含旧事件账本"):
            self._create()
        original = legacy.read_bytes()
        with self.assertRaisesRegex(ValueError, "旧事件账本"):
            migrate_role(store, 'fixture')
        self.assertEqual(legacy.read_bytes(), original)
        self.assertEqual(path.read_bytes(), before)
        legacy.unlink()
        confirm = mock.Mock(return_value="RESTORE")
        with self.assertRaisesRegex(backup_restore.BackupError, "替换会丢失永久删除记录"):
            backup_restore.restore_backup(backup_without_db, self.source, replace=True,
                                          confirm=confirm, desktop_dir=None)
        confirm.assert_not_called()
        self.assertEqual(path.read_bytes(), before)

        backup_restore.restore_backup(backup, self.source, replace=True,
                                      confirm=lambda _: "RESTORE", desktop_dir=None)
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("SELECT id FROM memories").fetchall(), [("control",)])
            self.assertEqual(db.execute("SELECT * FROM tombstones").fetchall(), [marker])
            self.assertIsNone(db.execute("SELECT 1 FROM events WHERE event_id='evt-backup-001'").fetchone())
            for table in ("versions", "vectors", "relations", "sources", "quotes"):
                self.assertEqual(db.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE memory_id=?", ("mem-backup-001",)
                ).fetchone()[0], 0)
        self.assertFalse(search_rows(path, "amberfrog")[0])
        self.assertFalse(search_rows(path, "pineapple")[0])  # Archived backup still carries old visibility.
        migrate_role(store, "fixture")  # An upgrade is not an instruction to unarchive.
        self.assertFalse(search_rows(path, "pineapple")[0])
        with BrainRead(path) as reader:
            self.assertEqual(reader.raw("control"), original_markdown)
            self.assertIsInstance(reader.memory("control")["raw_markdown"], bytes)
        self.assertTrue(check_db(path)["digest_ok"])
        self.assertFalse((role / "memory-versions.jsonl").exists())
        self.assertFalse((role / "events.jsonl").exists())

        # A silently emptied tombstone table must not permit the older memory back in.
        with closing(sqlite3.connect(path)) as db:
            db.execute("DELETE FROM tombstones")
            db.commit()
        damaged = path.read_bytes()
        with self.assertRaisesRegex(backup_restore.BackupError, "记忆永久删除标记无法核验"):
            backup_restore.restore_backup(backup, self.source, replace=True,
                                          confirm=confirm, desktop_dir=None)
        confirm.assert_not_called()
        self.assertEqual(path.read_bytes(), damaged)

    def test_cold_restore_rejects_unconverted_memory_before_replacement(self):
        from contextlib import closing

        from test_p6_s2_write_and_recovery import _init_db, _seed_event, _seed_memory

        from veil.brain.storage.brain_writer import refresh_digest

        path = self.source / "data/fixture/brain.db"
        with closing(_init_db(path)) as db:
            _seed_memory(db, "fixture-memory", "original memory")
            _seed_event(db, "fixture-event", "fixture-memory", "original story")
            current = self._create()
            db.execute("UPDATE events SET payload_json=json_set(payload_json,'$.story_pending',1)")
            refresh_digest(db)
        legacy = self._create()
        backup_restore.verify_backup(legacy)  # A historical snapshot is still a valid backup.

        backup_restore.restore_backup(current, self.target, desktop_dir=None)
        restored = self.target / "data/fixture/brain.db"
        before = restored.read_bytes()
        confirm = mock.Mock(return_value="RESTORE")
        with self.assertRaisesRegex(backup_restore.BackupError, "55d371f5"):
            backup_restore.restore_backup(legacy, self.target, replace=True,
                                          confirm=confirm, desktop_dir=None)
        confirm.assert_not_called()
        self.assertEqual(restored.read_bytes(), before)
        self.assertFalse((self.target / backup_restore.RECOVERY_MARKER_NAME).exists())
        self.assertFalse(list(self.base.glob("restored-project.before-restore-*")))
        backup_restore.verify_backup(legacy)

    def test_cold_restore_marker_does_not_fail_after_atomic_replace(self):
        self.target.mkdir(exist_ok=True)
        with mock.patch('veil.paths.sync_directory', side_effect=OSError('fixture POSIX directory fsync failure')):
            backup_restore._write_recovery_marker(self.target, self.base / 'fixture-backup')
        self.assertEqual('restore-incomplete', json.loads(
            (self.target / backup_restore.RECOVERY_MARKER_NAME).read_text(encoding='utf-8'))['status'])

    def test_restore_refuses_conflicts_rolls_back_failures_and_keeps_a_safety_copy(self):
        backup = self._create()
        originals = {
            ".env": b"OLD_SECRET=fake\n",
            "data/fixture/memory/added-after-backup.md": b"fictional memory created after backup\n",
            "data/session.lock": b"0",
            "data/fixture/memory/_agent/ombre.lock": b"0",
            "characters/fixture/extra.txt": b"old character data\n",
            "persona/extra.md": b"old persona data\n",
        }
        self._write_files(self.target, originals)

        def assert_originals(root):
            for name, content in originals.items():
                self.assertEqual((root / name).read_bytes(), content, name)

        with self.assertRaisesRegex(backup_restore.BackupError, "未覆盖任何内容"):
            backup_restore.restore_backup(backup, self.target, desktop_dir=None)
        assert_originals(self.target)
        real_replace = backup_restore.os.replace

        def fail_install(source, destination):
            if Path(source).parent.name.startswith(".veil-restore-stage-"):
                raise OSError("simulated destination failure")
            return real_replace(source, destination)

        options = dict(replace=True, confirm=lambda _: "RESTORE", desktop_dir=None)
        with mock.patch.object(backup_restore.os, "replace", side_effect=fail_install):
            with self.assertRaisesRegex(OSError, "simulated destination failure"):
                backup_restore.restore_backup(backup, self.target, **options)
        assert_originals(self.target)
        self.assertFalse(list(self.base.glob("restored-project.before-restore-*")))
        self.assertFalse((self.target / backup_restore.RECOVERY_MARKER_NAME).exists())

        count, safety = backup_restore.restore_backup(backup, self.target, **options)
        self.assertGreater(count, 0)
        assert_originals(safety)
        self.assertEqual((self.target / ".env").read_bytes(), b"FAKE_API_KEY=fiction-only\n")
        self.assertFalse((self.target / backup_restore.RECOVERY_MARKER_NAME).exists())
        for name in originals.keys() - {".env", "data/session.lock", "data/fixture/memory/_agent/ombre.lock"}:
            self.assertFalse((self.target / name).exists(), name)

    def test_failed_restore_to_new_target_removes_partial_target(self):
        backup = self._create()

        def fail_first(source, destination):
            raise OSError("simulated destination failure")

        with mock.patch.object(backup_restore, "_copy_atomic", side_effect=fail_first):
            with self.assertRaisesRegex(OSError, "simulated destination failure"):
                backup_restore.restore_backup(backup, self.target)
        self.assertFalse(self.target.exists())

    def test_failed_rollback_preserves_original_data_and_blocks_startup(self):
        backup = self._create()
        relative = "data/fixture/chat.jsonl"
        self._write_files(self.target, {relative: b"original local chat"})
        real_replace = backup_restore.os.replace

        def fail_install(source, destination):
            source, destination = Path(source), Path(destination)
            if source.parent.name.startswith(".veil-restore-stage-") and destination == self.target / "data":
                destination.mkdir()
                (destination / "local.txt").write_bytes(b"local file appeared during restore")
                raise OSError("simulated destination conflict")
            return real_replace(source, destination)

        with mock.patch.object(backup_restore.os, "replace", side_effect=fail_install):
            with self.assertRaisesRegex(backup_restore.BackupError, "回滚未能全部完成"):
                backup_restore.restore_backup(backup, self.target, replace=True,
                                              confirm=lambda _: "RESTORE", desktop_dir=None)
        marker = json.loads((self.target / backup_restore.RECOVERY_MARKER_NAME).read_text(encoding="utf-8"))
        safety = Path(marker["original_safety_copy"])
        self.assertEqual((safety / relative).read_bytes(), b"original local chat")
        self.assertEqual((self.target / "data/local.txt").read_bytes(), b"local file appeared during restore")
        from veil.core.veil_agent import Store, UserError
        with self.assertRaises(UserError) as caught:
            Store(self.target / "data")
        self.assertIn(str(safety), str(caught.exception))

    def test_directory_failure_rolls_back_non_replacing_restore(self):
        backup = self._create()
        self._write_files(self.target, {"keep.txt": b"leave this alone"})
        real_mkdir = Path.mkdir

        def fail_mkdir(path, *args, **kwargs):
            if path == self.target / "data":
                raise OSError("simulated directory creation failure")
            return real_mkdir(path, *args, **kwargs)

        with mock.patch.object(Path, "mkdir", fail_mkdir):
            with self.assertRaisesRegex(OSError, "simulated directory creation failure"):
                backup_restore.restore_backup(backup, self.target, desktop_dir=None)
        self.assertEqual(list(self.target.iterdir()), [self.target / "keep.txt"])
        self.assertEqual((self.target / "keep.txt").read_bytes(), b"leave this alone")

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

    def test_current_and_null_task_snapshots_remain_restorable(self):
        files = {"data/fixture/long-task.json": b'{"task_id":"new"}',
                 "data/fixture/long-task-history.jsonl": b'{"task_id":"old","pending_action":null}\n'}
        self._write_files(self.source, files)
        backup = self._create()
        backup_restore.restore_backup(backup, self.target, desktop_dir=None)
        for relative, content in files.items():
            self.assertEqual((self.target / relative).read_bytes(), content)

    def test_legacy_pending_task_backup_rejected_before_replacing_target(self):
        self._write_files(self.source, {
            "data/fixture/long-task-history.jsonl": b'{"task_id":"old","pending_action":{"tool":"append_file"}}\n',
        })
        backup = self._create()
        self.assertIsNotNone(backup_restore.verify_backup(backup))
        self._write_files(self.target, {"keep.txt": b"unchanged"})
        with self.assertRaisesRegex(backup_restore.BackupError, "322d299c"):
            backup_restore.restore_backup(backup, self.target, replace=True, desktop_dir=None)
        self.assertEqual((self.target / "keep.txt").read_bytes(), b"unchanged")

    def test_a_pending_goal_among_other_goals_still_blocks_restore(self):
        raw = b'{"tasks":[{"task_id":"one","pending_action":{"tool":"append_file"}},{"task_id":"two"}]}'
        self._write_files(self.source, {"data/fixture/long-task.json": raw})
        backup = self._create()
        with self.assertRaisesRegex(backup_restore.BackupError, "322d299c"):
            backup_restore.restore_backup(backup, self.target, desktop_dir=None)

    def test_anonymous_pending_task_record_still_requires_recovery(self):
        raw = b'{"pending_action":{"tool":"append_file"}}'
        self._write_files(self.source, {"data/fixture/long-task.json": raw})
        backup = self._create()
        self.assertIsNotNone(backup_restore.verify_backup(backup))
        with self.assertRaisesRegex(backup_restore.BackupError, "322d299c"):
            backup_restore.restore_backup(backup, self.target, desktop_dir=None)

    def test_superseded_pending_task_history_is_restorable(self):
        old = b'{"task_id":"old","pending_action":{"tool":"append_file"}}\n{"task_id":"old","pending_action":null}\n'
        self._write_files(self.source, {"data/fixture/long-task-history.jsonl": old})
        backup = self._create()
        self.assertIsNotNone(backup_restore.verify_backup(backup))
        backup_restore.restore_backup(backup, self.target, desktop_dir=None)
        self.assertEqual((self.target / "data/fixture/long-task-history.jsonl").read_bytes(), old)

    def test_legacy_task_receipts_remain_valid_backup_but_require_conversion_before_restore(self):
        raw = b'{"task_id":"completed","tool_events":[{"tool":"append_file"}]}'
        self._write_files(self.source, {"data/fixture/long-task.json": raw})
        backup = self._create()
        self.assertIsNotNone(backup_restore.verify_backup(backup))
        self._write_files(self.target, {"keep.txt": b"unchanged"})
        with self.assertRaisesRegex(backup_restore.BackupError, "41d7e65b"):
            backup_restore.restore_backup(backup, self.target, replace=True, desktop_dir=None)
        self.assertEqual((self.target / "keep.txt").read_bytes(), b"unchanged")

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
        (folder / "desktop.json").write_text('{"visualTheme": "rose"}', encoding="utf-8")
        (folder / "appearance-background.png").write_bytes(b"fake png bytes")
        (folder / "attachments" / "abc").mkdir(parents=True)
        (folder / "attachments" / "abc" / "page.html").write_bytes(b"cache copy")
        (folder / "session-data").mkdir()
        (folder / "session-data" / "Cookies").write_bytes(b"chromium")
        return folder

    def test_desktop_settings_exclude_caches_and_retired_backgrounds(self):
        desktop = self._desktop()
        backup, _ = backup_restore.create_backup(self.source, self.backups, desktop_dir=desktop)
        manifest = backup_restore.verify_backup(backup)
        paths = {entry["path"] for entry in manifest["files"]}
        self.assertIn("payload/desktop-data/desktop.json", paths)
        self.assertNotIn("payload/desktop-data/appearance-background.png", paths)
        self.assertFalse([path for path in paths if "attachments" in path or "session-data" in path])
        self.assertEqual(manifest["components"][-1], "desktop-data")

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
        self.assertEqual(json.loads((fresh / "desktop.json").read_text())["visualTheme"], "rose")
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
                             '{"visualTheme": "rose"}')
            self.assertIn("没有写入当前位置", messages[-1])

    def test_old_backups_without_desktop_data_still_restore(self):
        backup, _ = backup_restore.create_backup(self.source, self.backups, desktop_dir=None)
        self.assertEqual(backup_restore.verify_backup(backup)["components"], list(backup_restore.PAYLOAD_ROOTS))
        count, _ = backup_restore.restore_backup(backup, self.target, desktop_dir=self.base / "unused")
        self.assertGreater(count, 0)
        self.assertFalse((self.base / "unused").exists())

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
        first_safety = Path(first["original_safety_copy"])
        messages = []
        _, second_safety = backup_restore.restore_backup(
            backup, self.target, replace=True, confirm=lambda _: "RESTORE",
            desktop_dir=None, notice=messages.append)
        self.assertNotEqual(first_safety, second_safety)
        self.assertEqual((first_safety / "data/fixture/chat.jsonl").read_bytes(), b"real current chat\n")
        self.assertTrue(second_safety.is_dir())
        self.assertFalse((self.target / backup_restore.RECOVERY_MARKER_NAME).exists())
        self.assertTrue(any(str(first_safety) in message and "才是你原来的数据" in message for message in messages))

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
        (self.source / "data" / "stray.tmp").write_bytes(b"y" * 1_048_576)
        self._create()
        lines = backup_restore.usage_report(self.source, self.backups)
        text = "\n".join(lines)
        self.assertIn("1 份", text)
        self.assertIn("遗留的 .tmp 文件：1 个，共 1.0 MB", text)
        self.assertIn("备份：1 份", text)
        self.assertTrue((copy / "note.md").exists() and (self.source / "data" / "stray.tmp").exists())

    def test_cold_backup_omits_retired_feedback_without_removing_current_role_data(self):
        feedback = "data/fixture/experience-feedback.jsonl"
        workspace = "data/fixture/workspace/experience-feedback.jsonl"
        sidecar = "data/fixture/xiaohongshu/cookies.json"
        user_sidecar = "data/fixture/workspace/xiaohongshu/cookies.json"
        chat = "data/fixture/chat.jsonl"
        self._write_files(self.source, {feedback: b"retired feedback", workspace: b"ordinary user file",
                                        sidecar: b"retired sidecar", user_sidecar: b"user file"})
        self._write_files(self.target, {feedback: b"preserve target copy", chat: b"latest chat",
                                        sidecar: b"original sidecar"})

        backup = self._create()
        manifest = backup_restore.verify_backup(backup)
        self.assertNotIn(f"payload/{feedback}", {entry["path"] for entry in manifest["files"]})
        self.assertEqual((self.source / feedback).read_bytes(), b"retired feedback")
        self.assertEqual((self.source / sidecar).read_bytes(), b"retired sidecar")
        self.assertFalse((backup / "payload" / sidecar).exists())

        # A pre-update v1 copy made by the previous updater can still contain the retired file.
        current_exclusions = backup_restore._entry_is_excluded
        with mock.patch.object(backup_restore, "_entry_is_excluded",
                               side_effect=lambda path: path != feedback and not path.startswith("data/fixture/xiaohongshu")
                               and current_exclusions(path)):
            previous = self._create()
        self.assertTrue((previous / "payload" / feedback).exists())
        self.assertTrue((previous / "payload" / sidecar).exists())
        _, safety = backup_restore.restore_backup(previous, self.target, replace=True,
                                                   confirm=lambda _: "RESTORE", desktop_dir=None)
        self.assertFalse((self.target / feedback).exists())
        self.assertFalse((self.target / sidecar).parent.exists())
        self.assertEqual((self.target / user_sidecar).read_bytes(), b"user file")
        self.assertEqual((safety / sidecar).read_bytes(), b"original sidecar")
        self.assertEqual((self.target / workspace).read_bytes(), b"ordinary user file")
        self.assertEqual((self.target / chat).read_bytes(), (self.source / chat).read_bytes())
        self.assertEqual((safety / feedback).read_bytes(), b"preserve target copy")
        self.assertEqual((safety / chat).read_bytes(), b"latest chat")


if __name__ == "__main__":
    unittest.main()
