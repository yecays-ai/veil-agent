"""Per-instruction overrides take precedence over repository defaults."""
import hashlib
import json
import threading
import uuid
from pathlib import Path

from veil.core.agent_types import UserError
from veil.paths import atomic_write_bytes

from .registry import get

MAX_BYTES = 40000
BASE = '.base.json'

class PromptStore:
    def __init__(self, defaults_dir, overrides_dir, *, max_bytes=MAX_BYTES):
        self.defaults = Path(defaults_dir)
        self.overrides = Path(overrides_dir)
        self.max_bytes = int(max_bytes)
        self.lock = threading.RLock()

    def default_path(self, entry_id):
        return self.defaults / (entry_id + '.md')

    def _base_path(self):
        return self.overrides / BASE

    def baseline(self):
        try:
            data = json.loads(self._base_path().read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _remember_base(self, entry_id, digest):
        with self.lock:
            data = self.baseline()
            data[entry_id] = digest
            try:
                self.overrides.mkdir(parents=True, exist_ok=True)
                payload = json.dumps(data, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
                atomic_write_bytes(self._base_path(), payload, mode=None, sync_parent=False)
            except OSError:
                pass

    @staticmethod
    def _digest(text):
        return hashlib.sha1(text.encode('utf-8')).hexdigest()

    def override_path(self, entry_id):
        return self.overrides / (entry_id + '.md')

    def default(self, entry_id):
        try:
            return self.default_path(entry_id).read_text(encoding='utf-8').rstrip('\n')
        except FileNotFoundError:
            raise UserError('指令默认文本缺失：' + entry_id + '（veil/prompts/defaults/' + entry_id + '.md）。') from None
        except OSError as exc:
            raise UserError('读不到指令默认文本：' + entry_id + '（' + str(exc) + '）。') from exc

    def _override(self, entry_id):
        try:
            value = self.override_path(entry_id).read_text(encoding='utf-8').rstrip('\n')
            return value if value.strip() else None
        except (OSError, UnicodeDecodeError):
            return None

    def overridden(self, entry_id):
        return self._override(entry_id) is not None

    def text(self, entry_id):
        return self._override(entry_id) or self.default(entry_id)

    def status(self, entry_id, baseline):
        override = self._override(entry_id)
        changed = False
        if override and baseline.get(entry_id):
            try:
                changed = baseline[entry_id] != self._digest(self.default(entry_id))
            except (UserError, UnicodeError):
                pass
        folder = 'persona/instructions/' if override else 'veil/prompts/defaults/'
        return {'text': override or self.default(entry_id), 'overridden': bool(override),
                'default_changed': changed, 'source': folder + entry_id + '.md'}

    def save(self, entry_id, value):
        entry = get(entry_id)
        if not isinstance(value, str):
            raise UserError('内容必须是文字。')
        if not entry.editable:
            raise UserError('这一条不允许在界面上修改。')
        data = value.replace('\r\n', '\n').rstrip('\n')
        size = len(data.encode('utf-8'))
        limit = min(entry.max_bytes, self.max_bytes)
        if size > limit:
            raise UserError('这一条最多 ' + str(limit) + ' 字节，现在 ' + str(size) + ' 字节。')
        missing = [name for name in entry.placeholders if '{' + name + '}' not in data]
        if missing:
            raise UserError('保存失败：这一条要保留 ' + '、'.join('{' + name + '}' for name in missing)
                            + '，那是程序填真实数据的位置。删掉它，角色收到的这一段就没有时间、'
                              '金额或日程内容了。其他文字可以随便改。')
        with self.lock:
            self.overrides.mkdir(parents=True, exist_ok=True)
            target = self.override_path(entry_id)
            try:
                atomic_write_bytes(target, (data + '\n').encode('utf-8'), mode=None, sync_parent=False)
            except OSError as exc:
                raise UserError('写 ' + target.name + ' 失败：' + str(exc) + '。') from exc
            try:
                # A fingerprint that cannot be computed must never turn a saved edit into a failure.
                self._remember_base(entry_id, self._digest(self.default(entry_id)))
            except (UserError, OSError, UnicodeError):
                pass

    def reset(self, entry_id):
        entry = get(entry_id)
        if not entry.editable:
            raise UserError('这一条不允许在界面上修改。')
        with self.lock:
            target = self.override_path(entry_id)
            if target.exists():
                target.replace(target.with_name(target.name + '.before-reset-' + uuid.uuid4().hex))
