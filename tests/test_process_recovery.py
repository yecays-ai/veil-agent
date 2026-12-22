"""Real child-process interruption contracts for local task and restore state."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest

from veil.system import backup_restore
from veil.core.veil_agent import Store, UserError


REPO = Path(__file__).resolve().parents[1]
READY = "READY-FOR-KILL"


def _project(root, label):
    (root / "data" / "peter" / "memory").mkdir(parents=True)
    (root / "characters" / "peter").mkdir(parents=True)
    (root / "persona").mkdir()
    (root / ".env").write_text(f"FAKE_KEY={label}\n", encoding="utf-8")
    (root / "characters" / "peter" / "character.toml").write_text(
        'name = "Peter"\npersona = "persona/peter.md"\n', encoding="utf-8")
    (root / "persona" / "peter.md").write_text(label, encoding="utf-8")
    (root / "data" / "costs.jsonl").write_text('{"type":"settle","id":"once"}\n', encoding="utf-8")
    (root / "data" / "peter" / "chat.jsonl").write_text(
        f'{{"content":"{label} chat"}}\n', encoding="utf-8")
    (root / "data" / "peter" / "memory" / "fixture.md").write_text(label, encoding="utf-8")
    (root / "data" / "peter" / "long-task.json").write_text('{"fixture":"state"}\n', encoding="utf-8")


def _child_code():
    return r'''
import json, os, sys, time
import traceback
from pathlib import Path
from veil.system import backup_restore
from veil.autonomy.long_tasks import LongTaskStore
from veil.core.veil_agent import Store

try:
  mode = sys.argv[1]
  if mode == "long-write":
    root = Path(sys.argv[2]); target = root / "workspace" / "effect.txt"
    tasks = LongTaskStore(Store(root / "data"), "peter")
    _, state, _ = tasks.invoke("long_task_update", {"action":"create", "title":"fixture", "goal":"write once"})
    assert state == "成功"
    from veil.core.facts import tool_arguments_hash
    args = {"path":"workspace/effect.txt","content":"effect"}
    tasks.store.append("peter/tools.jsonl", {"tool":"write_file","state":"进行中",
       "path":"workspace/effect.txt","request_id":"write-once","call_id":"call",
       "side_effect":True,"autonomy_run_id":"old-run","task_id":tasks.read()["task_id"],
       "arguments_hash":tool_arguments_hash(json.dumps(args))})
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("effect", encoding="utf-8")
    (root / "workspace" / "executions.jsonl").write_text('{"operation":"write-once"}\n', encoding="utf-8")
    print("READY-FOR-KILL", flush=True)
    time.sleep(30)
  elif mode == "long-state":
    root = Path(sys.argv[2]); tasks = LongTaskStore(Store(root / "data"), "peter")
    # Child stdout inherits the Windows console encoding in CI; keep the
    # cross-process protocol ASCII so persisted Chinese state is still readable.
    print(json.dumps(tasks.read()), flush=True)
  elif mode == "restore":
    backup, target, boundary = map(Path, sys.argv[2:5])
    original = backup_restore.os.replace
    installed = 0
    def interrupt(source, destination):
        global installed
        result = original(source, destination)
        if source.parent == target and destination.parent.name.startswith(target.name + ".before-restore-"):
            if boundary.name == "old-moved": print("READY-FOR-KILL", flush=True); time.sleep(30)
        if destination.parent == target and source.name in backup_restore.PAYLOAD_ROOTS:
            installed += 1
            if ((boundary.name == "partial-new" and installed == 1) or
                    (boundary.name == "new-installed" and installed == len(backup_restore.PAYLOAD_ROOTS))):
                print("READY-FOR-KILL", flush=True); time.sleep(30)
        return result
    backup_restore.os.replace = interrupt
    backup_restore.restore_backup(backup, target, replace=True, confirm=lambda _: "RESTORE")
except BaseException:
  traceback.print_exc(file=sys.stderr)
  raise
'''


class ProcessRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=REPO)
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def _start(self, *args):
        return subprocess.Popen([sys.executable, "-c", _child_code(), *map(str, args)], cwd=REPO,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors='replace')

    def _wait_ready(self, process, *, timeout=10):
        received = []
        finished = threading.Event()

        def read_ready():
            received.append(process.stdout.readline())
            finished.set()

        threading.Thread(target=read_ready, daemon=True).start()
        if finished.wait(timeout):
            return received[0].strip()
        process.kill()
        stdout, stderr = process.communicate(timeout=10)
        self.fail(f"child did not reach interruption boundary within {timeout}s; "
                  f"returncode={process.returncode}; stdout={stdout!r}; stderr={stderr!r}")

    def _kill_at_boundary(self, process):
        try:
            boundary = self._wait_ready(process)
            if boundary != READY:
                if process.poll() is None:
                    process.kill()
                stdout, stderr = process.communicate(timeout=10)
                self.fail(f"child stopped before interruption boundary; returncode={process.returncode}; "
                          f"boundary={boundary!r}; stdout={stdout!r}; stderr={stderr!r}")
            process.kill()
            stdout, stderr = process.communicate(timeout=10)
            self.assertNotEqual(process.returncode, 0)
            return stderr
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=10)

    def test_real_process_kill_after_effect_keeps_unknown_receipt_and_never_replays(self):
        state = self.root / "task-state"
        process = self._start("long-write", state)
        self._kill_at_boundary(process)
        target = state / "workspace" / "effect.txt"
        self.assertEqual(target.read_text(encoding="utf-8"), "effect")
        self.assertEqual((state / "workspace" / "executions.jsonl").read_text().count("write-once"), 1)

        restarted = subprocess.run([sys.executable, "-c", _child_code(), "long-state", str(state)],
                                  cwd=REPO, capture_output=True, text=True, timeout=10, check=False)
        self.assertEqual(restarted.returncode, 0,
                         f"long-state child failed; stdout={restarted.stdout!r}; stderr={restarted.stderr!r}")
        from veil.autonomy.investigation_checkpoint import InvestigationCheckpoint
        saved = json.loads(restarted.stdout)
        self.assertIsNone(saved["pending_action"])
        store = Store(state / "data")
        checkpoint = InvestigationCheckpoint(store, "peter")
        guard = checkpoint.tool_replay_guard(autonomy=True, checkpoint_resuming=False,
            history_events=[], regeneration_parent_message_id=None, retry_of_request_id=None,
            task_id=saved["task_id"])
        self.assertIn("do not replay", guard("write_file",
            {"path":"workspace/effect.txt","content":"effect"}, "write_file", True))
        self.assertIsNone(guard("write_file", {"path":"workspace/other.txt","content":"new"},
                                "write_file", True))
        self.assertEqual((state / "workspace" / "executions.jsonl").read_text().count("write-once"), 1)

    def test_real_process_kills_fail_closed_at_every_replace_switch_boundary(self):
        source, target, backups = self.root / "source", self.root / "target", self.root / "backups"
        _project(source, "new")
        backup, _ = backup_restore.create_backup(source, backups)
        for boundary in ("old-moved", "partial-new", "new-installed"):
            with self.subTest(boundary=boundary):
                if target.exists():
                    import shutil
                    shutil.rmtree(target)
                _project(target, "old")
                process = self._start("restore", backup, target, boundary)
                self._kill_at_boundary(process)
                marker = json.loads((target / backup_restore.RECOVERY_MARKER_NAME).read_text(encoding="utf-8"))
                safety = Path(marker["original_safety_copy"])
                self.assertIn("old chat", (safety / "data" / "peter" / "chat.jsonl").read_text())
                with self.assertRaises(UserError) as caught:
                    Store(target / "data")
                guidance = str(caught.exception)
                for part in (str(safety), "backup_restore.py restore --backup", "--replace"):
                    self.assertIn(part, guidance)
                messages = []
                _, second_safety = backup_restore.restore_backup(
                    backup, target, replace=True, confirm=lambda _: "RESTORE", notice=messages.append)
                self.assertNotEqual(safety, second_safety)
                self.assertTrue(safety.exists() and second_safety.exists())
                self.assertTrue(any(str(safety) in message for message in messages))
                self.assertFalse((target / backup_restore.RECOVERY_MARKER_NAME).exists())
                self.assertIn("new chat", (target / "data" / "peter" / "chat.jsonl").read_text())
                self.assertEqual((target / "data" / "costs.jsonl").read_text().count("settle"), 1)


if __name__ == "__main__":
    unittest.main()
