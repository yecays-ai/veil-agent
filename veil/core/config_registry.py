"""Direct read-only projection of model, recall, and consolidation config states."""
from collections.abc import Mapping
import math
import re

from veil.core.model_settings import BUILTIN_PREFIX, FOLLOW_CHAT, ID_PATTERN, PLAN_PROTOCOL, ROLE_LABELS, ROLES

_ROLE_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}')
_MODEL_APPLY = {
    'peter': 'next_request',
    'background': 'next_request',
    'autonomy': 'next_task',
    'glance': 'next_task',
    'delegate': 'next_task',
    'image_gen': 'next_request',
}


def _valid_scalar(value, value_type):
    if value_type == 'boolean':
        return type(value) is bool
    if value_type == 'integer':
        return type(value) is int and -(2**53 - 1) <= value <= 2**53 - 1
    if value_type == 'number':
        return ((type(value) is int and -(2**53 - 1) <= value <= 2**53 - 1)
                or (type(value) is float and math.isfinite(value)))
    return type(value) is str and 0 < len(value) <= 256 and value.isprintable()


def _obs(source, value, value_type, *, effective):
    if source is None:
        return {'status': 'unknown', 'value': None, 'source': None}
    if not effective and value is None:
        return {'status': 'unset', 'value': None, 'source': source}
    if not _valid_scalar(value, value_type):
        return {'status': 'unknown', 'value': None, 'source': None}
    return {'status': 'known', 'value': value, 'source': source}


def _entry(key, label, value_type, apply_mode, configured, effective):
    pending_restart = None
    if apply_mode == 'restart' and configured['status'] == 'known' and effective['status'] == 'known':
        pending_restart = configured['value'] != effective['value']
    return {
        'key': key,
        'label': label,
        'domain': key.split('.', 1)[0],
        'scope': 'role',
        'value_type': value_type,
        'sensitive': False,
        'mutability': 'read_only',
        'apply_mode': apply_mode,
        'pending_restart': pending_restart,
        'configured': configured,
        'effective': effective,
    }


def _check_role(role_id):
    if not isinstance(role_id, str) or not _ROLE_ID.fullmatch(role_id):
        raise ValueError('invalid configuration scope')


def _model_id(value, *, follow_chat=False):
    if type(value) is not str:
        return None
    if value == FOLLOW_CHAT and follow_chat:
        return value
    if value.startswith(BUILTIN_PREFIX):
        name = value[len(BUILTIN_PREFIX):]
        return value if _ROLE_ID.fullmatch(name) else None
    return value if value.startswith('m') and ID_PATTERN.fullmatch(value) else None


def model_config_overview(*, role_id: str, settings: Mapping | None = None,
                          chat_model: str | None = None, background_model: str | None = None) -> dict:
    """Read ModelSettings.public()'s selections and proven loaded model identifiers only."""
    _check_role(role_id)
    use = settings.get('use') if isinstance(settings, Mapping) else None
    explicit = settings.get('use_explicit') if isinstance(settings, Mapping) else None
    catalog = settings.get('models') if isinstance(settings, Mapping) else None
    runtime = {'peter': chat_model, 'background': background_model}
    chat_only = isinstance(catalog, (list, tuple)) and any(
        isinstance(row, Mapping) and row.get('id') == chat_model and row.get('protocol') == PLAN_PROTOCOL for row in catalog)
    entries = []
    for purpose in ROLES:
        cfg_obs = {'status': 'unknown', 'value': None, 'source': None}
        if isinstance(use, Mapping) and purpose in use:
            raw = use[purpose]
            value = _model_id(raw, follow_chat=purpose in ('autonomy', 'glance', 'delegate'))
            if value is not None or raw is None:
                src = 'saved' if (isinstance(explicit, Mapping) and explicit.get(purpose) is True) else 'settings_default'
                cfg_obs = _obs(src, value, 'model_id', effective=False)
            if purpose not in runtime:
                follows = value == FOLLOW_CHAT or (purpose == 'delegate' and raw is None)
                runtime[purpose] = (None if chat_only else chat_model) if follows else value
        eff_val = _model_id(runtime.get(purpose))
        eff_obs = _obs('runtime' if eff_val is not None else None, eff_val, 'model_id', effective=True)
        entries.append(_entry(f'models.{purpose}', ROLE_LABELS[purpose], 'model_id',
                              _MODEL_APPLY[purpose], cfg_obs, eff_obs))

    key_states: dict[str, str] = {}
    duplicates: set[str] = set()
    if isinstance(catalog, (list, tuple)):
        for row in catalog:
            if not isinstance(row, Mapping):
                continue
            model_id = _model_id(row.get('id'))
            if model_id is None:
                continue
            if model_id in key_states:
                duplicates.add(model_id)
            key_set = row.get('key_set')
            key_states[model_id] = ('configured' if key_set is True else
                                    'missing' if key_set is False else 'unknown')
    for entry in entries:
        model_id = entry['effective']['value'] or entry['configured']['value']
        entry['readiness'] = ('unknown' if model_id in duplicates else key_states.get(model_id, 'unknown'))
    return {'schema_version': 1, 'scope': {'role_id': role_id}, 'entries': entries}


def recall_runtime_overview(cfg, memory):
    judge = getattr(memory, 'judge', None)
    recall = (memory.effective_recall_settings() if hasattr(memory, 'effective_recall_settings')
              else getattr(memory, 'recall_settings', None))
    return recall_config_overview(
        role_id=cfg.id, memory_cfg=cfg.memory, retrieval_runtime=getattr(memory, 'retrieval_settings', None),
        recall_runtime=recall, judge_enabled=judge.enabled() if judge else None,
        judge_timeout=judge.settings.get('timeout_seconds') if judge else None)



def recall_config_overview(*, role_id: str, memory_cfg: Mapping | None = None,
                           retrieval_runtime: Mapping | None = None,
                           recall_runtime: Mapping | None = None,
                           judge_enabled: bool | None = None,
                           judge_timeout: float | None = None) -> dict:
    """Project configured vs runtime-effective recall/retrieval/association settings."""
    _check_role(role_id)
    from veil.brain.recall.brain_retrieval import load_settings as load_ret
    from veil.brain.recall.recall_judge import load_settings as load_judge
    from veil.brain.recall.recall_rotation import settings as load_rot

    mem = memory_cfg if isinstance(memory_cfg, Mapping) else {}
    ret_raw = mem.get('retrieval') if isinstance(mem.get('retrieval'), Mapping) else {}
    judge_raw = mem.get('recall_judge') if isinstance(mem.get('recall_judge'), Mapping) else {}
    rot_raw = mem.get('recall') if isinstance(mem.get('recall'), Mapping) else {}
    ret_cfg, judge_cfg, rot_cfg = load_ret(ret_raw), load_judge(judge_raw), load_rot(mem)
    ret_eff = retrieval_runtime if isinstance(retrieval_runtime, Mapping) else ret_cfg
    rot_eff = recall_runtime if isinstance(recall_runtime, Mapping) else rot_cfg

    def src(raw_map, key):
        return 'saved' if key in raw_map else 'settings_default'

    entries = [
        _entry('memory.retrieval.stopwords_enabled', '检索中文停用词过滤（候选开关）', 'boolean', 'next_request',
               _obs(src(ret_raw, 'stopwords_enabled'), bool(ret_cfg['stopwords_enabled']), 'boolean', effective=False),
               _obs('runtime', bool(ret_eff.get('stopwords_enabled', False)), 'boolean', effective=True)),
        _entry('memory.retrieval.candidate_k', '混合检索候选数 K', 'integer', 'next_request',
               _obs(src(ret_raw, 'candidate_k'), int(ret_cfg['candidate_k']), 'integer', effective=False),
               _obs('runtime', int(ret_eff.get('candidate_k', 8)), 'integer', effective=True)),
        _entry('memory.recall_judge.enabled', '召回判官总开关', 'boolean', 'immediate',
               _obs(src(judge_raw, 'enabled'), bool(judge_cfg['enabled']), 'boolean', effective=False),
               _obs('runtime' if type(judge_enabled) is bool else None, judge_enabled, 'boolean', effective=True)),
        _entry('memory.recall_judge.timeout_seconds', '召回判官模型超时（秒）', 'number', 'restart',
               _obs(src(judge_raw, 'timeout_seconds'), float(judge_cfg['timeout_seconds']), 'number', effective=False),
               _obs('startup' if type(judge_timeout) in (int, float) else None,
                    float(judge_timeout) if type(judge_timeout) in (int, float) else None, 'number', effective=True)),
        _entry('memory.recall.association_enabled', '自然联想总开关', 'boolean', 'next_request',
               _obs(src(rot_raw, 'association_enabled'), bool(rot_cfg['association_enabled']), 'boolean', effective=False),
               _obs('runtime', bool(rot_eff.get('association_enabled', True)), 'boolean', effective=True)),
    ]
    return {'schema_version': 1, 'scope': {'role_id': role_id}, 'entries': entries}


def consolidation_config_overview(*, role_id: str, persisted: Mapping | None = None,
                                  runtime: Mapping | None = None) -> dict:
    _check_role(role_id)
    from veil.brain.consolidation_state import settings_from

    saved = persisted if isinstance(persisted, Mapping) else {}
    cfg_vals = settings_from(saved)
    eff_vals = settings_from(runtime) if isinstance(runtime, Mapping) else cfg_vals
    specs = (
        ('enabled', '后台认知巩固开关（默认关闭）', 'boolean'),
        ('interval_hours', '认知巩固执行间隔（小时）', 'integer'),
        ('max_runs_per_day', '认知巩固每日最多次数', 'integer'),
        ('daily_budget_cny', '认知巩固每日费用上限（元）', 'number'),
        ('timeout_seconds', '认知巩固单次超时（秒）', 'integer'),
    )
    entries = [
        _entry(f'memory.consolidation.{key}', label, vtype, 'next_task',
               _obs('saved' if key in saved else 'settings_default', cfg_vals[key], vtype, effective=False),
               _obs('runtime', eff_vals[key], vtype, effective=True))
        for key, label, vtype in specs
    ]
    return {'schema_version': 1, 'scope': {'role_id': role_id}, 'entries': entries}
