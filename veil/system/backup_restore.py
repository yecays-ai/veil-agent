"""Manual, offline cold backup and guarded restore for VEIL Agent local state."""

import argparse
import hashlib
import hmac
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import tomllib
import uuid
from contextlib import ExitStack, contextmanager, suppress
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from veil.core.facts import long_task_rows
from veil.core.runtime_env import lock_file
from veil.paths import atomic_write_bytes
from veil.system import ledger_recovery
from veil.system.ledger_recovery import RECOVERY_MARKER_NAME, utc_stamp

FORMAT_VERSION = 1
DATA_LAYOUT_VERSION = 1
PAYLOAD_ROOTS = ("data", "characters", "persona", ".env")
# Old backups may contain wallpaper files. New desktops store wallpaper in browser storage.
DESKTOP_COMPONENT = "desktop-data"
DESKTOP_FILES = ("desktop.json",) + tuple(
    "appearance-background" + extension for extension in (".png", ".jpg", ".jpeg", ".webp")
)
_AVATAR_FILE = re.compile(r"^avatar(?:-[a-z0-9][a-z0-9_-]*)?\.(?:png|jpg|jpeg|webp|gif)$")


def _is_desktop_file(name):
    return name in DESKTOP_FILES or bool(_AVATAR_FILE.fullmatch(name))
BACKUP_DIR_KEY = "VEIL_BACKUP_DIR"
_AUTO = object()
MANIFEST_NAME = "manifest.json"
MANIFEST_HASH_NAME = "manifest.sha256"
README_NAME = "README.txt"


class BackupError(Exception):
    """A safe, user-displayable backup or restore failure."""


def _write_recovery_marker(target, backup, safety=None, original_safety=None):
    """Keep the startup block outside data/ so it survives directory replacement."""
    payload = {
        "status": "restore-incomplete",
        "backup": str(backup),
        "safety_copy": str(safety) if safety else None,
        # The first safety copy of an interrupted restore holds the user's real data;
        # later copies may only hold half-restored files.
        "original_safety_copy": str(original_safety or safety) if (original_safety or safety) else None,
    }
    atomic_write_bytes(target / RECOVERY_MARKER_NAME,
                       (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8"), sync_parent=False)


def default_desktop_dir():
    """Where the packaged desktop app keeps its own settings (Windows only)."""
    base = os.environ.get("APPDATA")
    return Path(base) / "VEIL Desktop" if base and os.name == "nt" else None


def _desktop_files(desktop_dir):
    if desktop_dir is None or not Path(desktop_dir).is_dir():
        return []
    names = []
    for item in sorted(Path(desktop_dir).iterdir(), key=lambda p: p.name):
        if not (item.name == 'desktop.json' or _AVATAR_FILE.fullmatch(item.name)):
            continue
        if item.is_symlink() or not item.is_file():
            raise BackupError(f'桌面端设置不是普通文件，已停止：{item.name}')
        names.append(item.name)
    return names


def _desktop_app_running():
    if os.name != "nt":
        return False
    try:
        result = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq VEIL.exe"], capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return True  # cannot tell: treat the desktop app as running and write nothing live
    if result.returncode != 0:
        return True  # the check itself failed: do not assume the desktop app is closed
    return "VEIL.exe" in (result.stdout or "")


def sha256_file(path):
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _entry_is_excluded(relative):
    parts = PurePosixPath(relative).parts
    name = parts[-1]
    if relative in ("data/session.lock", "data/web_service.json"):
        return True
    if parts[0].casefold() == "data" and len(parts) >= 3:
        if parts[2].casefold() == "xiaohongshu" or (len(parts) == 3 and name.casefold() == "experience-feedback.jsonl"):
            return True  # Retired sidecar and feedback are not current role state.
    # Leftover write-temp files of the data layer sit directly in data/ or data/<role>/.
    # Anything deeper (workspace, media...) is the user's own file and is kept.
    if parts[0] == "data" and len(parts) <= 3 and name.endswith(".tmp"):
        return True
    if parts[0] != "data" or parts[2:4] != ("memory", "_agent") or len(parts) < 5:
        return False
    # Never repackage old process receipts; other _agent files are current data.
    return parts[4] == "tmp" or len(parts) == 5 and (name.endswith(".tmp") or name in (
        "ombre.lock", "ombre.process.json", "ombre.stop", "ombre-http-ready.json", "process.log",
    ))


def _payload_entries(root):
    files, directories = [], []
    for component in PAYLOAD_ROOTS:
        source = root / component
        if not source.exists() and not source.is_symlink():
            raise BackupError(f"缺少必要数据项：{component}")
        if source.is_symlink():
            raise BackupError(f"数据项是符号链接，已停止：{component}")
        if source.is_file():
            files.append(component)
            continue
        if not source.is_dir():
            raise BackupError(f"必要数据项类型不正确：{component}")
        directories.append(component)
        for current, dirnames, filenames in os.walk(source, followlinks=False):
            current_path = Path(current)
            safe_dirs = []
            for name in sorted(dirnames):
                path = current_path / name
                relative = path.relative_to(root).as_posix()
                if path.is_symlink():
                    raise BackupError(f"数据目录含符号链接，已停止：{relative}")
                if _entry_is_excluded(relative):
                    continue
                safe_dirs.append(name)
                directories.append(relative)
            dirnames[:] = safe_dirs
            for name in sorted(filenames):
                path = current_path / name
                relative = path.relative_to(root).as_posix()
                if _entry_is_excluded(relative):
                    continue
                if path.is_symlink() or not path.is_file():
                    raise BackupError(f"数据文件类型不受支持，已停止：{relative}")
                files.append(relative)
    return sorted(set(files)), sorted(set(directories))


def _git_revision(root):
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=root, check=True, capture_output=True,
            text=True, timeout=3,
        )
        value = result.stdout.strip()
        return value if len(value) == 40 and all(c in "0123456789abcdef" for c in value) else "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


class _FileLock:
    def __init__(self, path, create):
        self.handle = None
        if path.is_symlink():
            raise BackupError("服务锁文件是符号链接，已停止。")
        if not create and not path.exists():
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.handle = path.open("a+b")
            self.handle.seek(0, os.SEEK_END)
            if self.handle.tell() == 0:
                self.handle.write(b"0")
                self.handle.flush()
            lock_file(self.handle)
        except OSError as exc:
            if self.handle:
                self.handle.close()
                self.handle = None
            raise BackupError("VEIL 仍在运行或正在写入，请先完整关闭服务后重试。") from exc

    def close(self):
        if self.handle is None:
            return
        self.handle.close()
        self.handle = None


def _acquire_cold_lock(root, *, create_session=False):
    data = root / "data"
    if data.is_symlink():
        raise BackupError("data 目录是符号链接，已停止。")
    return _FileLock(data / "session.lock", create=create_session and data.exists())


@contextmanager
def cold_lock(root, *, create_session=False):
    with ExitStack() as lock:
        lock.callback(_acquire_cold_lock(root, create_session=create_session).close)
        yield lock


def _validate_character_files(staged_payload):
    characters = staged_payload / "characters"
    configs = sorted(characters.glob("*/character.toml"))
    if not configs:
        raise BackupError("备份中没有角色配置（characters/<id>/character.toml）。")
    for config_path in configs:
        try:
            config = tomllib.loads(config_path.read_text(encoding="utf-8-sig"))
            persona = config["persona"]
            relative = PurePosixPath(persona)
            if not isinstance(persona, str) or relative.is_absolute() or ".." in relative.parts:
                raise ValueError("invalid persona path")
            if not relative.parts or relative.parts[0] != "persona":
                raise ValueError("persona must be inside persona/")
            persona_path = staged_payload.joinpath(*relative.parts)
            if not persona_path.is_file() or persona_path.is_symlink():
                raise ValueError("persona file is missing")
        except (OSError, KeyError, TypeError, ValueError, tomllib.TOMLDecodeError) as exc:
            raise BackupError(f"角色配置无法被当前程序读取：{config_path.name}") from exc


def _check_free_space(destination, needed):
    probe = destination
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        free = shutil.disk_usage(probe).free
    except OSError:
        return
    required = needed + max(64 * 1024 * 1024, needed // 10)
    if free < required:
        raise BackupError(
            f"备份位置磁盘空间不足：需要约 {required // (1024 * 1024)} MB，"
            f"现有 {free // (1024 * 1024)} MB。未创建备份，原有数据未改动。"
        )


def create_backup(root, destination, desktop_dir=_AUTO):
    if desktop_dir is _AUTO:
        desktop_dir = default_desktop_dir()
    root = Path(root).resolve()
    destination = Path(destination).expanduser()
    if destination.is_symlink():
        raise BackupError("备份位置不能是符号链接。")
    destination = destination.resolve()
    if destination.is_relative_to(root):
        raise BackupError("备份位置必须在 VEIL 项目目录之外，建议使用另一块磁盘。")
    if destination.exists() and (destination.is_symlink() or not destination.is_dir()):
        raise BackupError("备份位置必须是普通目录。")

    stage = destination / f".veil-backup-{uuid.uuid4().hex}.tmp"
    final = destination / f"VEIL-Agent-Backup-{utc_stamp()}-{uuid.uuid4().hex[:8]}"
    try:
        with cold_lock(root, create_session=True):
            destination.mkdir(parents=True, exist_ok=True)
            files, directories = _payload_entries(root)
            desktop_names = _desktop_files(desktop_dir)
            sources = {relative: root / Path(*PurePosixPath(relative).parts) for relative in files}
            components = list(PAYLOAD_ROOTS)
            if desktop_names:
                components.append(DESKTOP_COMPONENT)
                directories.append(DESKTOP_COMPONENT)
                sources.update({f"{DESKTOP_COMPONENT}/{name}": Path(desktop_dir) / name for name in desktop_names})
            _check_free_space(destination, sum(source.stat().st_size for source in sources.values()))
            payload = stage / "payload"
            payload.mkdir(parents=True)
            for relative in directories:
                (payload / Path(*PurePosixPath(relative).parts)).mkdir(parents=True, exist_ok=True)
            manifest_files = []
            for relative, source in sources.items():
                target = payload / Path(*PurePosixPath(relative).parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
                if relative == f"{DESKTOP_COMPONENT}/desktop.json":
                    try:
                        json.loads(target.read_text(encoding="utf-8-sig"))
                    except (OSError, ValueError, UnicodeError) as exc:
                        raise BackupError(
                            "桌面端设置文件正在写入或已损坏；请先完全关闭 VEIL 桌面版后重试。"
                        ) from exc
                manifest_files.append({
                    "path": f"payload/{relative}", "size": target.stat().st_size,
                    "sha256": sha256_file(target),
                })
            manifest = {
                "application": "veil-agent",
                "backup_format_version": FORMAT_VERSION,
                "data_layout_version": DATA_LAYOUT_VERSION,
                "created_at_utc": datetime.now(timezone.utc).isoformat(),
                "source_revision": _git_revision(root),
                "components": components,
                "directories": [f"payload/{path}" for path in directories],
                "files": manifest_files,
                "excluded_runtime_items": [
                    "data/session.lock", "data/web_service.json", "data/*.tmp", "data/<role>/*.tmp",
                    "data/<role>/experience-feedback.jsonl", "data/<role>/xiaohongshu/",
                    "data/<role>/memory/_agent/process.log",
                    "data/<role>/memory/_agent/tmp/", "*.tmp",
                ],
            }
            manifest_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            (stage / MANIFEST_NAME).write_bytes(manifest_bytes)
            (stage / MANIFEST_HASH_NAME).write_text(
                hashlib.sha256(manifest_bytes).hexdigest() + "  " + MANIFEST_NAME + "\n", encoding="ascii"
            )
            (stage / README_NAME).write_text(
                "VEIL Agent cold backup. This folder contains plaintext personal data and may contain API keys in .env.\n"
                "Store it only on an encrypted local drive or other access-controlled offline media. Do not put it in\n"
                "cloud-synced folders, GitHub, logs, or third-party services. The backup program does not encrypt or upload it.\n",
                encoding="utf-8",
            )
            verify_backup(stage)
            os.replace(stage, final)
            return final, len(manifest_files)
    except BaseException:  # includes Ctrl+C: never leave a half-written staging folder behind
        if stage.exists() and stage.resolve().is_relative_to(destination):
            shutil.rmtree(stage, ignore_errors=True)
        raise


def _safe_manifest_path(value):
    if not isinstance(value, str) or "\\" in value:
        raise BackupError("备份清单含无效路径。")
    path = PurePosixPath(value)
    if path.is_absolute() or not path.parts or any(part in ("", ".", "..") for part in path.parts):
        raise BackupError("备份清单含越界路径。")
    if path.parts[0] != "payload":
        raise BackupError("备份清单含越界路径。")
    return path


def verify_backup(backup):
    from veil.brain.storage.brain_events import RETIRED_EVENT_FILES

    backup = Path(backup).expanduser()
    if backup.is_symlink():
        raise BackupError("备份目录不能是符号链接。")
    backup = backup.resolve()
    if not backup.is_dir():
        raise BackupError("备份目录不存在或不是普通目录。")
    if {path.name for path in backup.iterdir()} != {
        MANIFEST_NAME, MANIFEST_HASH_NAME, README_NAME, "payload"
    }:
        raise BackupError("备份根目录含缺失或未登记的项目。")
    for name in (MANIFEST_NAME, MANIFEST_HASH_NAME, README_NAME, "payload"):
        path = backup / name
        if not path.exists() or path.is_symlink():
            raise BackupError(f"备份缺少必要项目：{name}")
        if name == "payload" and not path.is_dir():
            raise BackupError("备份 payload 必须是目录。")
    raw = (backup / MANIFEST_NAME).read_bytes()
    recorded = (backup / MANIFEST_HASH_NAME).read_text(encoding="ascii").split()
    if len(recorded) != 2 or recorded[1] != MANIFEST_NAME or not hmac.compare_digest(
        hashlib.sha256(raw).hexdigest(), recorded[0]
    ):
        raise BackupError("备份清单校验失败。")
    try:
        manifest = json.loads(raw.decode("utf-8"))
    except (UnicodeError, ValueError) as exc:
        raise BackupError("备份清单格式损坏。") from exc
    if not isinstance(manifest, dict):
        raise BackupError("备份清单格式损坏。")
    if (manifest.get("application") != "veil-agent" or
            manifest.get("backup_format_version") != FORMAT_VERSION or
            manifest.get("data_layout_version") != DATA_LAYOUT_VERSION):
        raise BackupError("此备份格式或数据布局版本不受当前程序支持，未改动目标目录。")
    if manifest.get("components") not in (
        list(PAYLOAD_ROOTS), list(PAYLOAD_ROOTS) + [DESKTOP_COMPONENT],
    ):
        raise BackupError("备份组件清单与当前程序不兼容。")
    has_desktop = DESKTOP_COMPONENT in manifest["components"]

    file_entries = manifest.get("files")
    directory_entries = manifest.get("directories")
    if not isinstance(file_entries, list) or not isinstance(directory_entries, list):
        raise BackupError("备份清单缺少文件或目录列表。")
    expected_files, expected_dirs = set(), set()
    casefold_paths = set()
    for entry in file_entries:
        if not isinstance(entry, dict):
            raise BackupError("备份文件清单格式损坏。")
        path = _safe_manifest_path(entry.get("path"))
        if len(path.parts) == 4 and path.parts[1].casefold() == "data" and path.name.casefold() in RETIRED_EVENT_FILES:
            raise BackupError("不支持仍含旧事件账本的数据布局；请使用事件已迁入 Brain 的备份。")
        if path.as_posix() in expected_files:
            raise BackupError("备份清单含重复文件。")
        if path.as_posix().casefold() in casefold_paths:
            raise BackupError("备份含 Windows 不兼容的大小写重复路径。")
        casefold_paths.add(path.as_posix().casefold())
        expected_files.add(path.as_posix())
        if (type(entry.get("size")) is not int or entry["size"] < 0 or
                not isinstance(entry.get("sha256"), str) or len(entry["sha256"]) != 64 or
                any(ch not in "0123456789abcdef" for ch in entry["sha256"])):
            raise BackupError("备份文件清单格式损坏。")
    for value in manifest.get("directories", []):
        path = _safe_manifest_path(value)
        if path.as_posix().casefold() in casefold_paths:
            raise BackupError("备份含 Windows 不兼容的大小写重复路径。")
        casefold_paths.add(path.as_posix().casefold())
        expected_dirs.add(path.as_posix())
    if expected_files & expected_dirs:
        raise BackupError("备份清单将同一路径登记为文件和目录。")
    if "payload/.env" not in expected_files or "payload/data" not in expected_dirs:
        raise BackupError("备份缺少必要的环境或角色数据。")
    desktop_root = f"payload/{DESKTOP_COMPONENT}"
    desktop_paths = {path for path in expected_files if path.startswith(desktop_root + "/")}
    if has_desktop != (desktop_root in expected_dirs) or (desktop_paths and not has_desktop):
        raise BackupError("备份清单中的桌面端数据登记不一致。")
    if any(not _is_desktop_file(PurePosixPath(path).name) or len(PurePosixPath(path).parts) != 3
           for path in desktop_paths):
        raise BackupError("备份清单含未登记的桌面端文件。")

    payload = backup / "payload"
    actual_files, actual_dirs = set(), {"payload"}
    for current, dirnames, filenames in os.walk(payload, followlinks=False):
        current_path = Path(current)
        for name in list(dirnames):
            path = current_path / name
            if path.is_symlink():
                raise BackupError("备份含符号链接，拒绝恢复。")
            actual_dirs.add(path.relative_to(backup).as_posix())
        for name in filenames:
            path = current_path / name
            if path.is_symlink() or not path.is_file():
                raise BackupError("备份含不支持的文件类型，拒绝恢复。")
            actual_files.add(path.relative_to(backup).as_posix())
    if actual_files != expected_files or actual_dirs != expected_dirs | {"payload"}:
        raise BackupError("备份内容与清单不一致，拒绝恢复。")
    for entry in manifest["files"]:
        path = backup / Path(*PurePosixPath(entry["path"]).parts)
        if path.stat().st_size != entry["size"] or not hmac.compare_digest(
            sha256_file(path), entry["sha256"]
        ):
            raise BackupError(f"备份文件完整性校验失败：{PurePosixPath(entry['path']).name}")
    _validate_character_files(payload)
    return manifest


def _validate_target_paths(target, manifest):
    files = [entry["path"] for entry in manifest["files"]]
    dirs = manifest["directories"]
    conflicts = []
    for relative in sorted(dirs + files):
        safe = _safe_manifest_path(relative)
        parts = safe.parts[1:]
        current = target
        for index, part in enumerate(parts):
            current = current / part
            if not current.exists() and not current.is_symlink():
                continue
            if current.is_symlink():
                raise BackupError("恢复目标路径含符号链接，已停止以避免写到目标目录之外。")
            is_expected_dir = index < len(parts) - 1 or relative in dirs
            if is_expected_dir and not current.is_dir():
                raise BackupError("恢复目标中有文件占用了备份所需的目录位置，未改动目标。")
            if not is_expected_dir and current.exists():
                if not current.is_file():
                    raise BackupError("恢复目标中文件类型与备份冲突，未改动目标。")
                conflicts.append((relative, current))
    return conflicts


def _copy_atomic(source, destination):
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".restore-{uuid.uuid4().hex}.tmp")
    try:
        shutil.copy2(source, temporary)
        with temporary.open("r+b") as handle:
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def _reconcile_ledger(target, sources, notice):
    """After a replace restore, keep the cost records the backup does not have.

    ``sources`` are folders holding the pre-restore data (the safety copies). Every request
    keeps its whole reserve/dispatch/settle lifecycle; anything that cannot be reconciled is
    kept as evidence and pauses paid requests until a person verifies the costs."""
    restored = target / "data" / "costs.jsonl"
    for source in sources:
        current = Path(source) / "data" / "costs.jsonl"
        try:
            ledger_recovery.carry_unverified(Path(source) / "data", target / "data")
        except (ValueError, OSError) as exc:
            raise BackupError(f"恢复前的待核实标记无法带入：{exc}") from exc
        if current.is_symlink():
            raise BackupError("恢复前的费用账本是符号链接，已停止。")
        if not current.is_file():
            continue
        if restored.is_symlink():
            raise BackupError("恢复后的账本是符号链接，已停止。")
        restored_raw = restored.read_bytes() if restored.is_file() else b""
        current_raw = current.read_bytes()
        if current_raw == restored_raw:
            continue
        result = ledger_recovery.merge_cost_ledgers(restored_raw, current_raw)
        try:
            ledger_recovery.validate_cost_ledger(result.merged)
        except ValueError as exc:
            raise BackupError(f"费用账本对账后无法通过校验（{exc}），正在回滚整个目标数据集。") from exc
        if result.merged != restored_raw:
            atomic_write_bytes(restored, result.merged)
        notice(
            f"费用账本已与恢复前的账本对账：补回备份之后的 {result.new_requests} 个请求、"
            f"{result.completed} 个后续结算/发出记录（每个请求的完整过程都保留）。"
        )
        if result.evidence:
            name = ledger_recovery.UNVERIFIED_EVIDENCE
            if ledger_recovery.append_evidence(target / "data", result.evidence) or \
                    not ledger_recovery.is_unverified(target / "data"):
                ledger_recovery.mark_unverified(target / "data", "restore-reconciliation",
                                                len(result.evidence), name)
            notice(
                f"有 {len(result.evidence)} 处无法确认（两份账本不一致或有损坏的行）：已原样保存在 data/{name}，"
                "没有按零元处理，也没有丢弃；所有付费请求已暂停。请核对供应商账单后运行 "
                "python -m veil.system.data_repair ledger-verify。"
            )


def _restore_desktop(backup, names, live_dir, side_parent, running, notice):
    """Put saved desktop settings back without ever overwriting a desktop config in use.

    The live folder is written only when it has none of these files yet and the desktop
    app is not running; otherwise the files are placed in a new folder beside the restored
    project and the user is told how to apply them. Failures never undo the data restore.
    """
    source = backup / "payload" / DESKTOP_COMPONENT
    reason = None
    if live_dir is None:
        reason = "无法确定桌面端数据位置"
    elif running():
        reason = "VEIL 桌面版正在运行"
    elif any((Path(live_dir) / name).exists() or (Path(live_dir) / name).is_symlink() for name in set(DESKTOP_FILES) | set(names)):
        reason = "当前桌面端已有设置文件"
    use_live = reason is None
    destination = Path(live_dir) if use_live else side_parent / f"restored-desktop-data-{utc_stamp()}"
    try:
        destination.mkdir(parents=True, exist_ok=True)
        for name in names:
            _copy_atomic(source / name, destination / name)
    except OSError as exc:
        notice(f"桌面端设置没有恢复（{exc}）；备份里的 payload/{DESKTOP_COMPONENT}/ 完好，可手动复制。")
        return None
    if use_live:
        notice(f"桌面端设置已恢复到：{destination}")
    else:
        notice(
            f"{reason}，为避免覆盖正在使用的桌面配置，桌面端设置没有写入当前位置，"
            f"已放在：{destination}。要使用它们：先完全关闭 VEIL，再把里面的文件复制到 "
            f"{live_dir if live_dir else '%APPDATA%/VEIL Desktop'}。"
        )
    return destination


def _verify_restored_files(root, files, failure):
    for entry in files:
        path = root.joinpath(*PurePosixPath(entry["path"]).parts[1:])
        if path.stat().st_size != entry["size"] or sha256_file(path) != entry["sha256"]:
            raise BackupError(failure)


def _apply_brain_tombstones(stage, sources, manifest, *, replacing):
    """Apply SQLite privacy deletions before installing a historical role snapshot."""
    from veil.brain.storage.brain_read import BrainRead
    from veil.brain.storage.brain_writer import apply_restore_tombstones

    existing = {file.relative_to(stage) for file in (stage / "data").glob("*/brain.db")}
    carried = {file.relative_to(source) for source in sources
               for file in (Path(source) / "data").glob("*/brain.db")} if replacing else set()
    changed = False
    for relative in sorted(existing | carried):
        staged = stage / relative
        markers = {}
        try:
            for source in (*sources, stage):
                source = Path(source)
                current = source / relative
                paths = (source, source / "data", current.parent, current,
                         current.with_name("brain.db-wal"), current.with_name("brain.db-shm"))
                if any(path.is_symlink() for path in paths):
                    raise BackupError("恢复的记忆删除依据含链接。")
                if not current.is_file():
                    continue
                with BrainRead(current) as brain:
                    for row in brain.restore_tombstones():
                        markers.setdefault(row[0], row)
            if not markers:
                continue
            if relative not in existing:
                raise BackupError(f"此备份缺少 {relative.parent.name} 的记忆库，替换会丢失永久删除记录。"
                                  "未改动原数据，请先恢复到单独目录。")
            apply_restore_tombstones(staged, markers.values())
        except sqlite3.Error as exc:
            raise BackupError("记忆永久删除标记无法核验或应用，恢复未安装。") from exc
        payload = f"payload/{relative.as_posix()}"
        for entry in manifest["files"][:]:
            if entry["path"] == payload:
                entry.update(size=staged.stat().st_size, sha256=sha256_file(staged))
            elif entry["path"] in (payload + "-wal", payload + "-shm"):
                manifest["files"].remove(entry)
        changed = True
    return changed


def _check_task_restore(payload):
    """Only restore checks legacy task compatibility; backup/verify check integrity."""
    for role in (payload / "data").iterdir() if (payload / "data").is_dir() else ():
        try:
            # Anonymous records cannot safely supersede one another.
            latest = {}
            if (history := role / "long-task-history.jsonl").is_file():
                with history.open(encoding="utf-8") as stream:
                    for line in stream:
                        if line.strip():
                            row = json.loads(line)
                            latest[row.get("task_id") or object()] = row
            if (current := role / "long-task.json").is_file():
                for row in long_task_rows(json.loads(current.read_text(encoding="utf-8"))):
                    latest[row.get("task_id") or object()] = row
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            raise BackupError("Long-task backup is unreadable; restore stopped.") from exc
        if any(row.get("pending_action") is not None for row in latest.values()):
            raise BackupError("Legacy pending task actions require recovery with VEIL 322d299c before restore.")
        if any(row.get("tool_events") for row in latest.values()):
            raise BackupError("Legacy task receipts require conversion with VEIL 41d7e65b before restore.")


def _restore_inputs(backup, target):
    full_manifest = verify_backup(backup)
    _check_task_restore(Path(backup).expanduser().resolve() / "payload")
    desktop_prefix = f"payload/{DESKTOP_COMPONENT}"
    desktop_names = [PurePosixPath(entry["path"]).name for entry in full_manifest["files"]
                     if entry["path"].startswith(desktop_prefix + "/")]
    manifest = dict(full_manifest)
    manifest["files"] = [entry for entry in full_manifest["files"]
                         if not entry["path"].startswith(desktop_prefix + "/")
                         and not _entry_is_excluded(entry["path"].removeprefix("payload/"))]
    manifest["directories"] = [path for path in full_manifest["directories"] if path != desktop_prefix
                               and not _entry_is_excluded(path.removeprefix("payload/"))]
    backup = Path(backup).expanduser().resolve()
    target = Path(target).expanduser()
    if target.is_symlink():
        raise BackupError("恢复目标不能是符号链接。")
    target = target.resolve()
    if target.is_relative_to(backup) or backup.is_relative_to(target):
        raise BackupError("备份与恢复目标不能互相包含。")
    if target.exists() and (target.is_symlink() or not target.is_dir()):
        raise BackupError("恢复目标必须是普通目录或尚不存在的目录。")
    if not target.parent.is_dir():
        raise BackupError("恢复目标的上级目录不存在。")
    return backup, target, manifest, desktop_names


def _stage_restore(backup, stage, manifest):
    for directory in manifest["directories"]:
        stage.joinpath(*_safe_manifest_path(directory).parts[1:]).mkdir(parents=True, exist_ok=True)
    for entry in manifest["files"]:
        path = _safe_manifest_path(entry["path"])
        staged = stage.joinpath(*path.parts[1:])
        staged.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(backup.joinpath(*path.parts), staged)
    _verify_restored_files(stage, manifest["files"], "备份在校验后发生变化，恢复已取消。")


def _check_database_restore(stage):
    from contextlib import closing

    from veil.brain.storage.brain_migrate import UPGRADE_REQUIRED, require_current
    from veil.brain.storage.brain_read import connect_readonly
    from veil.life.calendar_db import check_calendar_restore

    for role in (stage / "data").glob("*/"):
        try:
            check_calendar_restore(role / "calendar.sqlite3")
        except (OSError, ValueError, sqlite3.Error) as exc:
            raise BackupError(f"{role.name}/calendar.sqlite3: {exc}") from exc

    for path in (stage / "data").glob("*/brain.db"):
        try:
            with closing(connect_readonly(path, row_factory=None)) as db:
                require_current(db, path.parent)
        except ValueError as exc:
            raise BackupError(str(exc)) from exc
        except sqlite3.Error as exc:
            raise BackupError(UPGRADE_REQUIRED) from exc


def _prepare_destination(target, manifest, replace, confirm):
    existing_components, safety = [], None
    if replace and target.exists():
        for name in PAYLOAD_ROOTS:
            component = target / name
            if component.is_symlink():
                raise BackupError(f"恢复目标的 {name} 不能是符号链接。")
            if component.exists():
                existing_components.append(name)
    if existing_components:
        if confirm(
            "将把目标现有的 data/、characters/、persona/ 和 .env 整体移入安全副本，"
            "再恢复干净备份。输入 RESTORE 确认："
        ) != "RESTORE":
            raise BackupError("未确认替换，目标目录未改动。")
        safety = target.parent / f"{target.name}.before-restore-{utc_stamp()}-{uuid.uuid4().hex[:8]}"
        safety.mkdir()
    elif target.exists() and (conflicts := _validate_target_paths(target, manifest)):
        raise BackupError(
            f"恢复目标已有 {len(conflicts)} 个同名数据文件；未覆盖任何内容。"
            "若确认覆盖，请使用 --replace 并在提示时输入 RESTORE。"
        )
    return existing_components, safety


def restore_backup(backup, target, *, replace=False, confirm=input, desktop_dir=_AUTO,
                   desktop_running=_desktop_app_running, notice=None):
    if desktop_dir is _AUTO:
        desktop_dir = default_desktop_dir()
    notice = notice or (lambda message: None)
    backup, target, manifest, desktop_names = _restore_inputs(backup, target)
    marker = target / RECOVERY_MARKER_NAME
    previous_marker = ledger_recovery.read_recovery_marker(marker) if target.exists() else None
    original_safety = None
    if previous_marker:
        original_safety = previous_marker.get("original_safety_copy") or previous_marker.get("safety_copy")
        notice(
            "检测到上一次恢复没有完成。"
            + (f"你原来的数据保存在：{original_safety}（请不要删除）。" if original_safety else "")
            + "本次会重新完成恢复。"
        )

    def remove_empty(directory):
        with suppress(OSError):
            directory.rmdir()

    def restore_original(saved, original):
        if original.exists() or original.is_symlink():
            raise FileExistsError(original)
        os.replace(saved, original)

    stage = Path(tempfile.mkdtemp(prefix=".veil-restore-stage-", dir=target.parent))
    target_created = not target.exists()
    undo = ExitStack()
    safety = None
    marker_written = False
    lock_released = False
    try:
        with cold_lock(target, create_session=True) as lock:
            _stage_restore(backup, stage, manifest)
            _check_database_restore(stage)
            tombstone_sources = [target]
            if original_safety is not None:
                tombstone_sources.append(original_safety)
            if _apply_brain_tombstones(stage, tombstone_sources, manifest, replacing=replace):
                notice("已按既有永久删除标记过滤旧记忆。")

            existing_components, safety = _prepare_destination(target, manifest, replace, confirm)

            try:
                target.mkdir(exist_ok=True)
                _write_recovery_marker(target, backup, safety, original_safety)
                marker_written = True
                if replace:
                    # Startup sees the marker while Windows releases the lock to move data/.
                    lock.close()
                    lock_released = True
                    for name in existing_components:
                        component, saved = target / name, safety / name
                        os.replace(component, saved)
                        undo.callback(restore_original, saved, component)
                    for name in PAYLOAD_ROOTS:
                        staged, destination = stage / name, target / name
                        if staged.exists():
                            os.replace(staged, destination)
                            undo.callback(os.replace, destination, staged)
                else:
                    for relative in sorted(manifest["directories"], key=lambda path: (path.count("/"), path)):
                        destination = target / Path(*PurePosixPath(relative).parts[1:])
                        if not destination.exists():
                            destination.mkdir()
                            undo.callback(remove_empty, destination)
                    for entry in manifest["files"]:
                        relative = Path(*PurePosixPath(entry["path"]).parts[1:])
                        destination = target / relative
                        _copy_atomic(stage / relative, destination)
                        undo.callback(destination.unlink, missing_ok=True)
                _verify_restored_files(target, manifest["files"], "恢复后完整性复核失败，正在回滚。")
                if replace and (sources := tuple(dict.fromkeys(str(item) for item in (original_safety, safety) if item))):
                    _reconcile_ledger(target, sources, notice)
            except Exception:
                # If a reversal fails, the marker remains and the safety copy is not discarded.
                try:
                    undo.close()
                except OSError as rollback_error:
                    detail = (f"；原有数据安全副本保留在：{safety}" if safety
                              else "；目标仍标记为恢复未完成。")
                    raise BackupError("恢复失败且回滚未能全部完成" + detail) from rollback_error
                if marker_written:
                    if previous_marker:
                        atomic_write_bytes(
                            marker,
                            (json.dumps(previous_marker, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
                            sync_parent=False,
                        )
                    else:
                        marker.unlink(missing_ok=True)
                raise
            finally:
                data = target / "data"
                if lock_released and data.is_dir() and not data.is_symlink():
                    try:
                        lock.callback(_acquire_cold_lock(target, create_session=True).close)
                    except (OSError, BackupError) as exc:
                        raise BackupError(f"恢复后无法重新锁定 data/；原有数据安全副本位置：{safety}") from exc
            marker.unlink(missing_ok=True)
        if previous_marker and original_safety:
            if safety is not None and str(safety) != str(original_safety):
                notice(
                    f"最早的安全副本 {original_safety} 才是你原来的数据；本次新生成的 {safety} "
                    "可能只含上次中断时的半恢复内容。程序不会删除其中任何一个。"
                )
            else:
                notice(f"你原来的数据仍保存在：{original_safety}，程序不会删除它。")
        if desktop_names:
            _restore_desktop(backup, desktop_names, desktop_dir, target.parent, desktop_running, notice)
        return len(manifest["files"]), safety
    except Exception:
        if target_created and target.exists() and not target.is_symlink():
            shutil.rmtree(target, ignore_errors=True)
        if safety is not None and safety.exists() and not any(safety.iterdir()):
            safety.rmdir()
        raise
    finally:
        if stage.exists():
            shutil.rmtree(stage, ignore_errors=True)


def read_env_value(root, key):
    """A plain KEY=value lookup in the process environment, then the project's .env."""
    value = os.environ.get(key)
    if value and value.strip():
        return value.strip()
    try:
        lines = (Path(root) / ".env").read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return None
    found = None
    for line in lines:
        text = line.strip()
        if not text or text.startswith("#") or "=" not in text:
            continue
        name, _, raw = text.partition("=")
        if name.strip() == key:
            raw = raw.strip()
            if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
                raw = raw[1:-1]
            found = raw.strip() or None
    return found


def pre_update_backup(root):
    """Back up before an update; any problem raises BackupError so the update stops."""
    destination = read_env_value(root, BACKUP_DIR_KEY)
    if not destination:
        raise BackupError(
            f"没有设置备份位置。请在 .env 里加一行 {BACKUP_DIR_KEY}=X:\\VEIL-backups（另一块磁盘），"
            "然后重新运行刚才的更新脚本。"
        )
    return create_backup(root, destination)


def _tree_size(path):
    with suppress(OSError):
        if path.is_file():
            return path.lstat().st_size
    total = 0
    for current, _dirs, names in os.walk(path, followlinks=False):
        for name in names:
            try:
                total += (Path(current) / name).lstat().st_size
            except OSError:
                pass
    return total


def _mb(size):
    return f"{size / (1024 * 1024):.1f} MB"


def usage_report(root, destination=None):
    """Counts and sizes of files that pile up. Read-only: nothing is ever deleted here."""
    root = Path(root).resolve()
    lines = []
    copies = sorted((root / "data").glob("*/memory.backup-*"))
    lines.append(f"旧版自动留的记忆副本（data/<角色>/memory.backup-*）：{len(copies)} 份，"
                 f"共 {_mb(sum(_tree_size(path) for path in copies))}")
    data = root / "data"
    stray = [*data.glob("*.tmp"), *data.glob("*/*.tmp")]
    lines.append(f"数据目录里遗留的 .tmp 文件：{len(stray)} 个，共 {_mb(sum(_tree_size(path) for path in stray))}")
    safety = sorted(root.parent.glob(root.name + ".before-restore-*"))
    lines.append(f"恢复时留下的安全副本（{root.name}.before-restore-*，位于项目目录旁）：{len(safety)} 份，"
                 f"共 {_mb(sum(_tree_size(path) for path in safety))}")
    destination = destination or read_env_value(root, BACKUP_DIR_KEY)
    if destination and Path(destination).expanduser().is_dir():
        folder = Path(destination).expanduser()
        backups = sorted(folder.glob("VEIL-Agent-Backup-*"))
        leftovers = sorted(folder.glob(".veil-backup-*.tmp"))
        lines.append(f"备份位置 {folder} 里的备份：{len(backups)} 份，共 {_mb(sum(_tree_size(path) for path in backups))}；"
                     f"中断留下的临时目录：{len(leftovers)} 个")
    else:
        lines.append(f"备份位置未设置或不存在（.env 的 {BACKUP_DIR_KEY}）。")
    return lines


def _parser():
    parser = argparse.ArgumentParser(description="VEIL Agent 手动冷备份与恢复（离线）")
    sub = parser.add_subparsers(dest="command", required=True)
    create = sub.add_parser("create", help="VEIL 完全关闭后创建一份新备份")
    create.add_argument("--destination", required=True, help="备份根目录，必须位于项目目录之外")
    verify = sub.add_parser("verify", help="检查备份清单、格式版本和每个文件的 SHA-256")
    verify.add_argument("--backup", required=True, help="备份目录")
    restore = sub.add_parser("restore", help="校验并恢复至明确指定的目录")
    restore.add_argument("--backup", required=True, help="备份目录")
    restore.add_argument("--target", required=True, help="明确指定的项目根目录")
    restore.add_argument("--replace", action="store_true", help="确认后先整体保存现有角色数据，再恢复干净备份")
    sub.add_parser("pre-update", help="更新前备份到 .env 里 VEIL_BACKUP_DIR 指定的位置（由 update.bat 调用）")
    usage = sub.add_parser("usage", help="只统计备份、安全副本、记忆副本和临时文件占用，不删除任何东西")
    usage.add_argument("--destination", help="备份根目录；默认读 .env 的 VEIL_BACKUP_DIR")
    return parser


def main(argv=None):
    args = _parser().parse_args(argv)
    from veil.paths import PROJECT_ROOT as root
    try:
        if args.command == "create":
            path, count = create_backup(root, args.destination)
            print(f"备份成功：{path}（{count} 个文件）")
            print("安全提示：备份未加密，包含人设、记忆和 .env；只存放在加密的本地磁盘/受保护离线介质。")
        elif args.command == "verify":
            manifest = verify_backup(args.backup)
            print(f"校验通过：{len(manifest['files'])} 个文件；数据布局 v{manifest['data_layout_version']}。")
        elif args.command == "pre-update":
            path, count = pre_update_backup(root)
            print(f"更新前备份成功：{path}（{count} 个文件）")
        elif args.command == "usage":
            print("\n".join(usage_report(root, args.destination)))
        else:
            count, safety = restore_backup(args.backup, args.target, replace=args.replace, notice=print)
            print(f"恢复成功：{args.target}（{count} 个文件）")
            if safety:
                print(f"原有角色数据安全副本：{safety}")
    except (BackupError, OSError) as exc:
        print(f"操作失败：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    # Use canonical BackupError types shared with the ledger recovery module.
    from veil.system.backup_restore import main as backup_main

    raise SystemExit(backup_main())
