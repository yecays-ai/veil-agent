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
    def test_qq_local_receipts_and_disabled_switch_survive_a_cold_restore(self):
        role = self.source / "data" / "fixture"
        samples = {
            "qq-account.json": b'{"account":"1001","owner":"1200","ws_token":"fiction"}',
            "mcp-services.json": b'{"enabled":true,"services":[{"id":"qq","builtin":true,"enabled":false}]}',
            "qq-social.jsonl": b'{"key":"qq-fixture","account":"1001","state":"unknown"}\n',
            "media/postcard.png": b'fictional image bytes',
        }
        for name, value in samples.items():
            dest = role / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(value)
        backup_restore.restore_backup(self._create(), self.target, desktop_dir=None)
        for name, value in samples.items():
            self.assertEqual((self.target / "data" / "fixture" / name).read_bytes(), value)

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

    def test_older_cold_restore_keeps_sqlite_hard_delete(self):
        from contextlib import closing
        import sqlite3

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
            db.execute("UPDATE memories SET raw_markdown=? WHERE id='control'", (original_markdown,))
            db.execute("UPDATE memories SET is_hidden=1,dont_surface=1,bucket='archive',type='archived' WHERE id='control'")
            db.execute("DELETE FROM meta WHERE key='raw_card_prefix_v1'")
            refresh_digest(db)
        backup = self._create()  # Captures the original, full TEXT format.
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
        mixed_backup = self._create()
        legacy.unlink()
        confirm = mock.Mock(return_value="RESTORE")
        with self.assertRaisesRegex(backup_restore.BackupError, "恢复可能让已删内容重现"):
            backup_restore.restore_backup(mixed_backup, self.target, desktop_dir=None)
        self.assertFalse((self.target / "data" / "fixture" / "events.jsonl").exists())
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
        migrate_role(store, "fixture")  # Reopen/upgrade the restored historical card.
        self.assertTrue(search_rows(path, "pineapple")[0])
        with BrainRead(path) as reader:
            self.assertEqual(reader.raw("control"), original_markdown)
            self.assertIsInstance(reader.memory("control")["raw_markdown"], bytes)
        self.assertTrue(check_db(path)["digest_ok"])
        self.assertFalse((role / "memory-versions.jsonl").exists())
        self.assertFalse((role / "events.jsonl").exists())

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

    def test_restore_backup_enforces_legacy_feedback_purge_tombstones(self):
        backup_without_feedback = self._create()
        fb_old = (
            json.dumps({"event_id": "fb-1", "role": "fixture", "event_type": "user_feedback", "note": "secret"}) + "\n"
            + json.dumps({"event_id": "fb-2", "role": "fixture", "event_type": "user_feedback", "note": "keep"}) + "\n"
        )
        (self.source / "data" / "fixture" / "experience-feedback.jsonl").write_text(fb_old, encoding="utf-8")
        backup = self._create()

        # Simulate target having already permanently purged fb-1 after the backup was taken.
        (self.target / "data" / "fixture").mkdir(parents=True, exist_ok=True)
        tombstone_line = json.dumps({
            "event_id": "purge-1",
            "role": "fixture",
            "event_type": "feedback_purged",
            "removed_event_id": "fb-1",
        }) + "\n"
        (self.target / "data" / "fixture" / "experience-feedback.jsonl").write_text(
            json.dumps({"event_id": "fb-2", "role": "fixture", "event_type": "user_feedback", "note": "keep"}) + "\n"
            + tombstone_line,
            encoding="utf-8",
        )
        feedback = self.target / "data" / "fixture" / "experience-feedback.jsonl"
        before = feedback.read_bytes()
        with self.assertRaisesRegex(backup_restore.BackupError, "替换会丢失永久删除记录"):
            backup_restore.restore_backup(backup_without_feedback, self.target, replace=True,
                                          confirm=lambda _: "RESTORE", desktop_dir=None)
        self.assertEqual(feedback.read_bytes(), before)
        notices = []
        backup_restore.restore_backup(
            backup, self.target, replace=True,
            confirm=lambda _: "RESTORE", desktop_dir=None, notice=notices.append,
        )
        restored = feedback.read_text(encoding="utf-8")
        self.assertNotIn("secret", restored)
        self.assertIn("fb-2", restored)
        self.assertIn("feedback_purged", restored)
        self.assertTrue(any("旧反馈" in msg for msg in notices))



if __name__ == "__main__":
    unittest.main()
