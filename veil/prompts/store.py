"""Ticket 400: the default text and Lan's override for one instruction entry.

Defaults live in the repository and change with git. Overrides live in persona/instructions
(outside git, never touched by update-main), one file per entry, so editing one instruction
never rewrites the others. An override always wins, whole.
"""
import hashlib
import json
import os
import re
import threading
import uuid
from pathlib import Path

from veil.core.agent_types import UserError

ID = re.compile(r'^[a-z][a-z0-9]*(?:[._][a-z0-9_]+)*$')
MAX_BYTES = 40000
BASE = '.base.json'

_LEGACY_SEND_MESSAGE_PATTERNS = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r'\bSend her a chat message\.(?=\s|$)',
        r'\bWrite the way you actually text her:\s*one thought per message\.(?=\s|$)',
        r'\bWhen a reply has more than one beat,\s*send them as separate messages in the same step instead of packing paragraphs into one\.(?=\s|$)',
        r"\bIf you have several things to say,\s*send them as separate messages in the same step;\s*"
        r"if it['’]s one thing,\s*send one;\s*don['’]t bundle everything into one block\.(?=\s|$)",
        r"\bShort replies can be one message,\s*and sticker-only moments don't need text\.(?=\s|$)",
        r"\bWhen you're done,\s*don't write text after your last message \(it isn't shown\)(?:,\s*or set done to true on that message and your turn ends there)?\.(?=\s|$)",
        r"\bDon't write text after your last message \(it isn't shown\)\.(?=\s|$)",
        r'\bSet done to true on (?:that|your final) message and your turn ends there\.(?=\s|$)',
    )
)


def reconcile_legacy_override(entry_id, text, default_text):
    """Strip retired pre-P2-1b send_message rules from local overrides while keeping user customizations."""
    if not isinstance(text, str) or not text.strip():
        return default_text
    if entry_id == 'chat.send_message':
        updated = text
        changed = False
        for pattern in _LEGACY_SEND_MESSAGE_PATTERNS:
            cleaned, count = pattern.subn('', updated)
            if count:
                updated = cleaned
                changed = True
        if not changed:
            return text
        lines = [re.sub(r' {2,}', ' ', line).strip() for line in updated.splitlines()]
        remainder = re.sub(r'\n{3,}', '\n\n', '\n'.join(lines)).strip()
        if not remainder:
            return default_text
        base = (default_text or '').rstrip()
        if base and base not in remainder:
            return f'{base}\n\n{remainder}'
        return remainder
    if entry_id == 'voice.frame':
        for legacy in ('(one send_message call per line)',
                       '(reply naturally; paragraphs become separate bubbles without calling send_message)'):
            text = text.replace(legacy, '(in ordinary chat, paragraphs become separate bubbles)')
    return text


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

    def _base(self):
        try:
            data = json.loads(self._base_path().read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _remember_base(self, entry_id, digest):
        with self.lock:
            data = self._base()
            data[entry_id] = digest
            try:
                self.overrides.mkdir(parents=True, exist_ok=True)
                temporary = self._base_path().with_name(BASE + '.' + uuid.uuid4().hex + '.tmp')
                with temporary.open('w', encoding='utf-8', newline='\n') as handle:
                    handle.write(json.dumps(data, ensure_ascii=False, separators=(',', ':')))
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, self._base_path())
            except OSError:
                pass

    def _ensure_base(self, entry_id):
        """Baseline for an override saved before fingerprints existed; writes only the fingerprint file."""
        try:
            digest = self._digest(self.default(entry_id))
        except (UserError, OSError, UnicodeError):
            return None
        self._remember_base(entry_id, digest)
        return digest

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

    def overridden(self, entry_id):
        try:
            return bool(self.override_path(entry_id).read_text(encoding='utf-8').strip())
        except (FileNotFoundError, OSError, UnicodeDecodeError):
            return False

    def text(self, entry_id):
        """Override when present and non-empty, otherwise the shipped default."""
        try:
            value = self.override_path(entry_id).read_text(encoding='utf-8').rstrip('\n')
        except FileNotFoundError:
            return self.default(entry_id)
        except (OSError, UnicodeDecodeError):
            # A damaged override must not stop Peter; the default keeps him talking.
            return self.default(entry_id)
        if not value.strip():
            return self.default(entry_id)
        if entry_id in ('chat.send_message', 'voice.frame'):
            return reconcile_legacy_override(entry_id, value, self.default(entry_id))
        return value

    def status(self, entry_id):
        value = self.text(entry_id)
        path = self.override_path(entry_id)
        overridden = self.overridden(entry_id)
        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = 0
        default_changed = False
        if overridden:
            try:
                remembered = self._base().get(entry_id)
                if not remembered:
                    # Ticket 404: an override saved before fingerprints existed gets the current
                    # default as its baseline. The override text is never touched.
                    remembered = self._ensure_base(entry_id)
                default_changed = bool(remembered) and remembered != self._digest(self.default(entry_id))
            except (UserError, OSError, UnicodeError):
                default_changed = False
        return {'id': entry_id, 'text': value, 'bytes': len(value.encode('utf-8')),
                'overridden': overridden, 'default_changed': default_changed, 'mtime': mtime,
                'path': str(path), 'default_path': str(self.default_path(entry_id))}

    def save(self, entry_id, value, *, editable=True):
        from . import registry
        entry = registry.get(entry_id)
        if not isinstance(value, str):
            raise UserError('内容必须是文字。')
        if not editable or not entry.editable:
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
        if entry_id == 'memory.experience.prompt':
            try:
                data.format(example_date='date', max_entries=1, entry_chars=1, update_chars=1, user_name='user', character_name='character')
            except (AttributeError, IndexError, KeyError, ValueError) as exc:
                raise UserError('保存失败：请保留日期和条数占位符；JSON 示例里的普通花括号要写成双括号。') from exc
        with self.lock:
            self.overrides.mkdir(parents=True, exist_ok=True)
            target = self.override_path(entry_id)
            temporary = target.with_name(target.name + '.' + uuid.uuid4().hex + '.tmp')
            try:
                with temporary.open('w', encoding='utf-8', newline='\n') as handle:
                    handle.write(data + '\n')
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, target)
            except OSError as exc:
                try:
                    temporary.unlink()
                except OSError:
                    pass
                raise UserError('写 ' + target.name + ' 失败：' + str(exc) + '。') from exc
            try:
                # A fingerprint that cannot be computed must never turn a saved edit into a failure.
                self._remember_base(entry_id, self._digest(self.default(entry_id)))
            except (UserError, OSError, UnicodeError):
                pass
        return self.status(entry_id)

    def reset(self, entry_id):
        from . import registry
        entry = registry.get(entry_id)
        if not entry.editable:
            raise UserError('这一条不允许在界面上修改。')
        with self.lock:
            target = self.override_path(entry_id)
            if target.exists():
                target.replace(target.with_name(target.name + '.before-reset-' + uuid.uuid4().hex))
        return self.status(entry_id)
