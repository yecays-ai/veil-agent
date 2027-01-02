"""Load per-role instruction and tool description overrides ahead of repository defaults."""
import re
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from . import registry
from .store import PromptStore

DEFAULTS = Path(__file__).with_name('defaults')

_default_store = None  # Process default bound by web_agent / CLI startup.
_fallback_store = PromptStore(DEFAULTS, None)
_active_store = ContextVar('veil_prompt_store', default=None)


def for_role(data_root, role_id, config_root=None):
    """Read only the role's own instruction directory."""
    if role_id == 'peter' and config_root is not None and Path(data_root).resolve() == (Path(config_root) / 'data').resolve():
        legacy = Path(config_root) / 'persona' / 'instructions'
        if any(legacy.glob('*.md')) or (legacy / '.base.json').exists():
            from veil.core.agent_types import UserError
            raise UserError('请先按使用文档完成旧指令的一次性离线迁移。')
    return PromptStore(DEFAULTS, Path(data_root) / role_id / 'instructions', source_prefix=f'data/{role_id}/instructions/')


def set_default_store(prompt_store):
    global _default_store
    _default_store = prompt_store


def store(chat=None):
    if chat is not None and (bound := getattr(chat, 'prompts', None)) is not None:
        return bound
    if (active := _active_store.get()) is not None:
        return active
    if _default_store is not None:
        return _default_store
    return _fallback_store


@contextmanager
def scoped(chat_or_store):
    target = chat_or_store if isinstance(chat_or_store, PromptStore) else store(chat_or_store)
    token = _active_store.set(target)
    try:
        yield target
    finally:
        _active_store.reset(token)


def tool_overrides(chat=None):
    return store(chat).tool_overrides()


def text(entry_id, chat=None):
    """The text for one registered entry: role edit if saved, otherwise the default."""
    return store(chat).text(entry_id)


PLACEHOLDER = re.compile(r'\{([a-z_]+)\}')


def fill(template, values):
    """Fill named placeholders once; an unknown name stays visible instead of vanishing."""
    return PLACEHOLDER.sub(lambda match: str(values.get(match.group(1), match.group(0))), template)


def validate():
    """Raise ValueError when the registry cannot be served. Called at startup and in tests."""
    return registry.validate(DEFAULTS)
