"""Load per-role instruction and tool description overrides ahead of repository defaults."""
from contextlib import contextmanager
from contextvars import ContextVar
import re
from pathlib import Path

from veil.paths import PROJECT_ROOT as ROOT

from . import registry
from .store import PromptStore

DEFAULTS = Path(__file__).with_name('defaults')
OVERRIDES = ROOT / 'persona' / 'instructions'

_store = None  # Explicit global override (used by isolated unit tests).
_default_store = None  # Process default bound by web_agent startup.
_fallback_store = None
_active_store = ContextVar('veil_prompt_store', default=None)


def for_role(data_root, role_id, config_root=None):
    """Per-role override store; only legacy peter reads persona/instructions fallback."""
    legacy = (Path(config_root) / 'persona' / 'instructions') if (role_id == 'peter' and config_root is not None) else None
    return PromptStore(DEFAULTS, Path(data_root) / role_id / 'instructions',
                       legacy_dir=legacy, source_prefix=f'data/{role_id}/instructions/')


def set_default_store(prompt_store):
    global _default_store
    _default_store = prompt_store


def store(chat=None):
    global _fallback_store
    if _store is not None:
        return _store
    if chat is not None and (bound := getattr(chat, 'prompts', None)) is not None:
        return bound
    if (active := _active_store.get()) is not None:
        return active
    if _default_store is not None:
        return _default_store
    if _fallback_store is None:
        _fallback_store = PromptStore(DEFAULTS, OVERRIDES)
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
