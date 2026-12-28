"""Owner-provided persona text stored separately from learned memories."""
from pathlib import Path

from veil import prompts
from veil.core.agent_types import UserError, identity_text
from veil.persona import persona_versions


class UserPersona:
    def __init__(self, persona_dir, settings, cfg=None):
        self.cfg = cfg
        self.path = Path(persona_dir) / settings['file']
        self.max_bytes = int(settings['max_bytes'])

    def read(self):
        try:
            return self.path.read_text(encoding='utf-8-sig').strip()
        except FileNotFoundError:
            return ''
        except OSError as exc:
            raise UserError(f'读不到 {self.path.name}：{exc}') from exc

    def context(self):
        text = self.read()
        return {'role': 'system', 'content': prompts.text('identity.user_frame') + '\n' + text} if text else None

    def save(self, text):
        if not isinstance(text, str):
            raise UserError('内容必须是文字。')
        if len(text.encode('utf-8')) > self.max_bytes:
            raise UserError(identity_text(f'关于你（{{user_name}} 的人设）超出上限：{len(text.encode("utf-8"))} / {self.max_bytes} 字节。', self.cfg))
        persona_versions.write_page_file(self.path, text)
        return self.status()

    def status(self):
        text = self.read()
        try:
            mtime = self.path.stat().st_mtime
        except OSError:
            mtime = 0
        return {'text': text, 'bytes': len(text.encode('utf-8')), 'max_bytes': self.max_bytes,
                'mtime': mtime, 'path': str(self.path)}
