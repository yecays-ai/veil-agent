"""The settings page reads only role choices and scalar runtime values."""
import re

from veil.brain.consolidation_state import DEFAULTS, load_persisted
from veil.brain.recall.brain_retrieval import load_settings
from veil.brain.recall.recall_rotation import settings as recall_settings
from veil.core.agent_types import CHAT_MODEL_SLOT
from veil.core.model_settings import FOLLOW_CHAT, ROLE_LABELS, SettingsError


def _entry(key, label, configured, effective, *, saved, timing, known=True):
    return {
        'key': key, 'label': label, 'apply_mode': timing,
        'configured': {
            'status': 'unknown' if not known else 'unset' if configured is None else 'known',
            'source': 'saved' if saved else 'settings_default', 'value': configured,
        },
        'effective': {'status': 'unknown' if effective is None else 'known', 'source': 'runtime', 'value': effective},
    }


def _model_id(value):
    if isinstance(value, str) and re.fullmatch(r'builtin:[A-Za-z0-9][A-Za-z0-9_-]{0,63}|m[0-9a-f]{6}', value):
        return value
    return None


def _model_entries(cfg):
    models = getattr(cfg, 'models', None)
    view, current = {}, None
    if models is not None:
        try:
            view = models.public()
            mid, _, provider = models.chosen(CHAT_MODEL_SLOT)
            if provider == cfg.provider:
                current = _model_id(mid)
        except SettingsError:
            pass
    choices = view.get('use', {})
    keys = {m['id']: m.get('key_set') for m in view.get('models', ())}
    for role, label in ROLE_LABELS.items():
        raw = choices.get(role)
        selected = FOLLOW_CHAT if raw == FOLLOW_CHAT and role != CHAT_MODEL_SLOT else _model_id(raw)
        follows = selected == FOLLOW_CHAT or (role == 'delegate' and selected is None)
        active = current if role == CHAT_MODEL_SLOT or follows else selected
        timing = 'next_task' if role in ('autonomy', 'dream', 'glance', 'delegate') else 'next_request'
        entry = _entry('models.' + role, label, selected, active, known=role in choices and (raw is None or selected is not None),
                       saved=view.get('use_explicit', {}).get(role, False), timing=timing)
        ready = keys.get(active or selected)
        entry['readiness'] = 'unknown' if ready is None else 'configured' if ready else 'missing'
        yield entry


def config_overview(chat):
    cfg = chat.cfg
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}', cfg.id):
        raise ValueError('invalid configuration scope')
    entries = list(_model_entries(cfg))
    if getattr(cfg, 'memory', None) is not None:
        memory = getattr(chat, 'memory', None)
        retrieval = load_settings(cfg.memory.get('retrieval'))
        raw_ret = cfg.memory.get('retrieval')
        live_ret = getattr(memory, 'retrieval_settings', {})
        for key, label in (('stopwords_enabled', '检索中文停用词过滤（候选开关）'), ('candidate_k', '混合检索候选数 K')):
            entries.append(_entry(f'memory.retrieval.{key}', label, retrieval[key], live_ret.get(key),
                                  saved=isinstance(raw_ret, dict) and key in raw_ret, timing='next_request'))
        raw_recall = cfg.memory.get('recall')
        assoc = memory.association_status() if hasattr(memory, 'association_status') else None
        persisted = bool(assoc and getattr(memory, 'store', None) and (memory.store.root / assoc['persistence_path']).is_file())
        configured = assoc['enabled'] if assoc else recall_settings(cfg.memory)['association_enabled']
        effective = (assoc['effective_mode'] != 'disabled') if assoc else None
        entries.append(_entry('memory.recall.association_enabled', '自然联想总开关', configured, effective,
                              saved=persisted or (isinstance(raw_recall, dict) and 'association_enabled' in raw_recall),
                              timing='next_request'))
    if getattr(chat, 'consolidation', None):
        saved = load_persisted(chat.store, cfg.id)
        for key, label in (('enabled', '后台认知巩固开关（默认关闭）'), ('interval_hours', '认知巩固执行间隔（小时）')):
            value = saved.get(key, DEFAULTS[key])
            entries.append(_entry('memory.consolidation.' + key, label, value, value, saved=key in saved, timing='next_task'))
    return {'schema_version': 1, 'scope': {'role_id': cfg.id}, 'entries': entries}
