"""Per-role instruction and tool description overrides ahead of repository defaults."""
import hashlib
import json
import re
import threading
import uuid
from pathlib import Path

from veil.core.agent_types import UserError
from veil.paths import atomic_write_bytes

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


class PromptStore:
    def __init__(self, defaults_dir, overrides_dir, *, source_prefix=None):
        self.defaults = Path(defaults_dir)
        self.overrides = Path(overrides_dir) if overrides_dir is not None else None
        self.source_prefix = source_prefix or 'instructions/'
        self.lock = threading.RLock()

    def _write_override(self, filename, text, limit):
        if self.overrides is None:
            raise UserError('没有已绑定的角色。')
        if not isinstance(text, str):
            raise UserError('内容必须是文字。')
        data = text.replace('\r\n', '\n').rstrip('\n')
        if not data.strip():
            raise UserError('内容不能为空；如需恢复默认，请使用恢复默认。')
        size = len(data.encode('utf-8'))
        if size > limit:
            raise UserError(f'最多 {limit} 字节，现在 {size} 字节。')
        with self.lock:
            self.overrides.mkdir(parents=True, exist_ok=True)
            try:
                atomic_write_bytes(self.overrides / filename, (data + '\n').encode('utf-8'), mode=None, sync_parent=False)
            except OSError as exc:
                raise UserError(f'写 {filename} 失败：{exc}。') from exc

    def _reset_file(self, name):
        if self.overrides is None:
            raise UserError('没有已绑定的角色。')
        with self.lock:
            path = self.overrides / name
            if path.exists():
                path.replace(path.with_name(path.name + '.before-reset-' + uuid.uuid4().hex))

    def default_path(self, entry_id):
        return self.defaults / (entry_id + '.md')

    def override_path(self, entry_id):
        return self.overrides / (entry_id + '.md')

    def baseline(self):
        if self.overrides is None:
            return {}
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

    def _find_override(self, name):
        if self.overrides is not None and (value := _read_md(self.overrides / name)) is not None:
            return value, self.source_prefix + name
        return None, None

    def overridden(self, entry_id):
        return self._find_override(entry_id + '.md')[0] is not None

    def text(self, entry_id):
        return self._find_override(entry_id + '.md')[0] or self.default(entry_id)

    def source_label(self, entry_id):
        return self._find_override(entry_id + '.md')[1] or ('veil/prompts/defaults/' + entry_id + '.md')

    def status(self, entry_id, baseline):
        override, origin = self._find_override(entry_id + '.md')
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
        self._write_override(entry_id + '.md', value, min(entry.max_bytes, MAX_BYTES))
        try:
            self._remember_base(entry_id, self._digest(self.default(entry_id)))
        except (UserError, OSError, UnicodeError):
            pass

    def reset(self, entry_id):
        if not get(entry_id).editable:
            raise UserError('这一条不允许在界面上修改。')
        self._reset_file(entry_id + '.md')

    def _tool_filename(self, name):
        if not isinstance(name, str) or not TOOL_NAME.fullmatch(name):
            raise UserError('工具名无效。')
        return f'tool.{name}.md'

    def tool_overrides(self):
        found = {}
        if self.overrides is None:
            return found
        try:
            paths = list(self.overrides.glob('tool.*.md'))
        except OSError:
            return found
        for path in paths:
            name = path.name[5:-3]
            if TOOL_NAME.fullmatch(name) and (text := _read_md(path)) is not None:
                found[name] = text
        return found

    def tool_source_label(self, name):
        return self._find_override(self._tool_filename(name))[1] or '工具定义（代码默认）'

    def save_tool(self, name, text):
        self._write_override(self._tool_filename(name), text, TOOL_MAX_BYTES)

    def reset_tool(self, name):
        self._reset_file(self._tool_filename(name))
