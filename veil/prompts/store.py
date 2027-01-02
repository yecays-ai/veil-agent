"""Per-role instruction and tool description overrides ahead of repository defaults."""
import hashlib
import json
import re
import threading
import uuid
from pathlib import Path

from veil.core.agent_types import UserError
from veil.paths import atomic_write_bytes
from veil.tools.recorded_tools import LEGACY_NAMES

from .registry import get

MAX_BYTES = 40000
TOOL_MAX_BYTES = 4000
TOOL_NAME = re.compile(r'^[A-Za-z0-9_-]{1,80}$')
BASE = '.base.json'


def _read_md(path):
    try:
        value = path.read_text(encoding='utf-8').rstrip('\n')
        return value if value.strip() else None
    except (OSError, UnicodeDecodeError):
        return None


def _archive_reset(path):
    if path.exists():
        path.replace(path.with_name(path.name + '.before-reset-' + uuid.uuid4().hex))


class PromptStore:
    def __init__(self, defaults_dir, overrides_dir, *, legacy_dir=None, max_bytes=MAX_BYTES, source_prefix=None):
        self.defaults = Path(defaults_dir)
        self.overrides = Path(overrides_dir)
        self.max_bytes = int(max_bytes)
        self.source_prefix = source_prefix or 'persona/instructions/'
        self.lock = threading.RLock()
        if legacy_dir and Path(legacy_dir).resolve() != self.overrides.resolve():
            self._migrate_legacy(Path(legacy_dir))

    def _migrate_legacy(self, legacy_dir):
        try:
            items = [p for p in sorted(legacy_dir.iterdir())
                     if p.is_file() and (p.name == BASE or p.suffix == '.md')]
            if not items:
                return
            self.overrides.mkdir(parents=True, exist_ok=True)
        except OSError:
            return
        for item in items:
            target, archived = self.overrides / item.name, item.with_name(item.name + '.migrated')
            try:
                if not target.exists():
                    atomic_write_bytes(target, item.read_bytes(), mode=None, sync_parent=False)
                if archived.exists():
                    archived = item.with_name(f'{item.name}.migrated-{uuid.uuid4().hex[:8]}')
                item.replace(archived)
            except OSError:
                continue

    def _write_override(self, filename, text, limit, *, blank_error, size_label, write_error):
        if not isinstance(text, str):
            raise UserError('内容必须是文字。')
        data = text.replace('\r\n', '\n').rstrip('\n')
        if not data.strip():
            raise UserError(blank_error)
        size = len(data.encode('utf-8'))
        if size > limit:
            raise UserError(f'{size_label}最多 {limit} 字节，现在 {size} 字节。')
        with self.lock:
            self.overrides.mkdir(parents=True, exist_ok=True)
            try:
                atomic_write_bytes(self.overrides / filename, (data + '\n').encode('utf-8'), mode=None, sync_parent=False)
            except OSError as exc:
                raise UserError(f'{write_error}：{exc}。') from exc
        return data

    def _reset_files(self, filenames):
        with self.lock:
            for name in filenames:
                _archive_reset(self.overrides / name)

    def default_path(self, entry_id):
        return self.defaults / (entry_id + '.md')

    def override_path(self, entry_id):
        return self.overrides / (entry_id + '.md')

    def baseline(self):
        try:
            data = json.loads((self.overrides / BASE).read_text(encoding='utf-8'))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _remember_base(self, entry_id, digest):
        with self.lock:
            data = self.baseline()
            data[entry_id] = digest
            try:
                self.overrides.mkdir(parents=True, exist_ok=True)
                payload = json.dumps(data, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
                atomic_write_bytes(self.overrides / BASE, payload, mode=None, sync_parent=False)
            except OSError:
                pass

    @staticmethod
    def _digest(text):
        return hashlib.sha1(text.encode('utf-8')).hexdigest()

    def default(self, entry_id):
        try:
            return self.default_path(entry_id).read_text(encoding='utf-8').rstrip('\n')
        except FileNotFoundError:
            raise UserError(f'指令默认文本缺失：{entry_id}（veil/prompts/defaults/{entry_id}.md）。') from None
        except OSError as exc:
            raise UserError(f'读不到指令默认文本：{entry_id}（{exc}）。') from exc

    def _find_override(self, names):
        for name in names:
            if (value := _read_md(self.overrides / name)) is not None:
                return value, self.source_prefix + name
        return None, None

    def overridden(self, entry_id):
        return self._find_override((entry_id + '.md',))[0] is not None

    def text(self, entry_id):
        return self._find_override((entry_id + '.md',))[0] or self.default(entry_id)

    def source_label(self, entry_id):
        return self._find_override((entry_id + '.md',))[1] or ('veil/prompts/defaults/' + entry_id + '.md')

    def status(self, entry_id, baseline):
        override, origin = self._find_override((entry_id + '.md',))
        changed = False
        if override and baseline.get(entry_id):
            try:
                changed = baseline[entry_id] != self._digest(self.default(entry_id))
            except (UserError, UnicodeError):
                pass
        return {'text': override or self.default(entry_id), 'overridden': bool(override),
                'default_changed': changed, 'source': origin or ('veil/prompts/defaults/' + entry_id + '.md')}

    def save(self, entry_id, value):
        entry = get(entry_id)
        if not entry.editable:
            raise UserError('这一条不允许在界面上修改。')
        if isinstance(value, str):
            missing = [name for name in entry.placeholders if '{' + name + '}' not in value]
            if missing:
                raise UserError('保存失败：这一条要保留 ' + '、'.join('{' + name + '}' for name in missing)
                                + '，那是程序填真实数据的位置。删掉它，角色收到的这一段就没有时间、'
                                  '金额或日程内容了。其他文字可以随便改。')
        self._write_override(
            entry_id + '.md', value, min(entry.max_bytes, self.max_bytes),
            blank_error='内容不能为空；如需恢复默认，请使用恢复默认。',
            size_label='这一条', write_error=f'写 {entry_id}.md 失败',
        )
        try:
            self._remember_base(entry_id, self._digest(self.default(entry_id)))
        except (UserError, OSError, UnicodeError):
            pass

    def reset(self, entry_id):
        if not get(entry_id).editable:
            raise UserError('这一条不允许在界面上修改。')
        self._reset_files((entry_id + '.md',))

    def _tool_aliases(self, name):
        if not isinstance(name, str) or not TOOL_NAME.fullmatch(name):
            raise UserError('工具名无效。')
        return tuple(f'tool.{alias}.md' for alias in (name, *(old for old, cur in LEGACY_NAMES.items() if cur == name)))

    def tool_overrides(self):
        found = {}
        try:
            paths = list(self.overrides.glob('tool.*.md'))
        except OSError:
            return found
        for path in sorted(paths, key=lambda p: p.name[5:-3] in LEGACY_NAMES):
            name = path.name[5:-3]
            if TOOL_NAME.fullmatch(name) and (text := _read_md(path)) is not None:
                found.setdefault(LEGACY_NAMES.get(name, name), text)
        return found

    def tool_source_label(self, name):
        return self._find_override(self._tool_aliases(name))[1] or '工具定义（代码默认）'

    def save_tool(self, name, text):
        self._tool_aliases(name)
        self._write_override(
            f'tool.{name}.md', text, TOOL_MAX_BYTES,
            blank_error='工具说明不能是空的。', size_label='一条工具说明', write_error='写工具说明失败',
        )

    def reset_tool(self, name):
        self._reset_files(self._tool_aliases(name))
