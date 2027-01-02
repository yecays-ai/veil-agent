"""Resolve a role's startup configuration and model/tool settings."""
import re
import tomllib
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from veil.brain.learned_context import _resolve_section_budgets
from veil.brain.relationship_base import settings as relationship_settings
from veil.core.agent_types import CHAT_MODEL_SLOT, UserError
from veil.core.model_settings import ModelSettings, SettingsError
from veil.paths import file_identity, lab_name_problem, path_key
from veil.persona import persona_versions
from veil.persona.background import background_path
from veil.persona.voice_style import voice_path
from veil.tools.tool_groups import TOOL_GROUPS


@dataclass
class Character:
    id: str
    name: str
    persona: str
    history_rounds: int
    max_output_tokens: int
    provider: dict
    provider_name: str
    memory: dict = None
    tools: dict = None
    autonomy: dict = None
    voice: dict = None
    profile: dict = None
    web: dict = None
    windows_observation: dict = None
    windows_interaction: dict = None
    screen_pop: dict = None
    glance: dict = None
    background: str = None
    voice_style: str = None
    models: object = None
    context: dict = None
    persona_path: str = None
    user_persona: dict = None
    # An isolated instance reads configuration and secrets from its own root.
    root: str = None
    user_name: str = '用户'
    model_revision: int = None
    _persona_file_id: tuple = None


def positive_int(value):
    if type(value) is not int or value <= 0:
        raise ValueError('positive integer required')
    return value


def step_limit(value):
    return 0 if type(value) is int and value == 0 else positive_int(value)


def _bool(value, name):
    if type(value) is not bool:
        raise ValueError(f'{name} must be boolean')
    return value


def _enabled_table(table, name):
    if not isinstance(table, dict):
        raise ValueError(f'{name} must be a table')
    return _bool(table.get('enabled', False), f'{name}.enabled')


def parse_quiet_hours(value):
    """'01:00-06:00' -> ((1, 0), (6, 0)); an empty value means no quiet hours."""
    if value in (None, ''):
        return None
    try:
        start, end = str(value).split('-')
        parsed = []
        for part in (start, end):
            hour, minute = (int(x) for x in part.strip().split(':'))
            if not (0 <= hour <= 23 and 0 <= minute <= 59):
                raise ValueError
            parsed.append((hour, minute))
    except ValueError as exc:
        raise ValueError('autonomy.quiet_hours must look like "01:00-06:00"') from exc
    if parsed[0] == parsed[1]:
        raise ValueError('autonomy.quiet_hours must not start and end at the same time')
    return tuple(parsed)


def price(value):
    result = Decimal(str(value))
    if not result.is_finite() or result <= 0:
        raise ValueError('positive finite price required')
    return result


def toml_provider(raw):
    provider = dict(raw)
    for key in ('model', 'base_url', 'api_key_env'):
        if not isinstance(provider[key], str) or not provider[key].strip():
            raise ValueError(key)
    if not provider['base_url'].startswith('https://'):
        raise ValueError('HTTPS required')
    for key in ('input_cny_per_million', 'cached_input_cny_per_million', 'output_cny_per_million'):
        provider[key] = price(provider[key])
    if provider['cached_input_cny_per_million'] > provider['input_cny_per_million']:
        raise ValueError('cached rate exceeds regular rate')
    provider['max_input_tokens'] = positive_int(provider['max_input_tokens'])
    from veil.core.model_settings import INPUT_MODALITIES, PROTOCOLS
    modalities = provider.get('input_modalities')
    if modalities is not None and (not isinstance(modalities, list) or not modalities
                                   or any(item not in INPUT_MODALITIES for item in modalities) or 'text' not in modalities):
        raise ValueError('input_modalities')
    if (proto := provider.get('protocol')) is not None and proto not in PROTOCOLS:
        raise ValueError('protocol')
    return provider


# Startup placeholder only. Requests still require a configured provider.
MISSING_PROVIDER = {
    'model': '未选择模型', 'base_url': '', 'api_key_env': '', 'thinking': 'enabled',
    'max_input_tokens': 4096, 'input_cny_per_million': Decimal(0),
    'cached_input_cny_per_million': Decimal(0), 'output_cny_per_million': Decimal(0),
    'label': '未选择模型', 'missing': True,
}


def _startup_models(root, character_id, cfg):
    providers = cfg.get('providers') if isinstance(cfg.get('providers'), dict) else {}
    default_name = cfg.get('provider')
    selected = providers.get(default_name)
    if providers and not isinstance(selected, dict):
        raise ValueError(f'provider {default_name!r} does not exist')
    builtins = {}
    for name, raw in {default_name: selected, **providers}.items():
        if not isinstance(raw, dict) or raw.get('kind') == 'claude_agent':
            continue
        try:
            builtins[name] = toml_provider(raw)
        except (KeyError, ValueError, TypeError, ArithmeticError):
            if name == default_name:
                raise  # Never silently switch a broken default to another paid provider.
    models = ModelSettings(root, character_id, builtins, next(iter(builtins), '__missing__'))
    default_output = positive_int(cfg.get('max_output_tokens', 1024))
    raw_tools = cfg.get('tools') or {}
    models.output_defaults = {'chat': default_output,
                              'tools': positive_int(raw_tools.get('max_output_tokens', default_output))}
    chat_choice = models.startup_choice(CHAT_MODEL_SLOT)
    provider_name, provider = ('', dict(MISSING_PROVIDER)) if chat_choice is None else chat_choice[1:]
    chat_output_limit, tools_output_limit = models.output_for(provider)
    return models, provider_name, provider, chat_output_limit, tools_output_limit


def _tool_settings(root, cfg, character_id, tools_output_limit):
    raw_tools = dict(cfg['tools']) if 'tools' in cfg else None
    tools = None
    if raw_tools is not None:
        tools = {
            'enabled': _bool(raw_tools.get('enabled', True), 'tools.enabled'),
            'host_execution': _bool(raw_tools.get('host_execution', False), 'tools.host_execution'),
            'split_bubbles': _bool(raw_tools.get('split_bubbles', True), 'tools.split_bubbles'),
            'folder': str(raw_tools.get('folder', f'data/{character_id}/workspace')),
            'max_steps': step_limit(raw_tools.get('max_steps', 6)),
            'max_result_bytes': positive_int(raw_tools.get('max_result_bytes', 8192)),
            'max_output_tokens': tools_output_limit,
            'persistent_append_file': raw_tools.get('persistent_append_file'),
            'desktop_file_read': _enabled_table(cfg['desktop_file_read'], 'desktop_file_read') if 'desktop_file_read' in cfg else False,
            'lab': raw_tools.get('lab', 'lab'),
            'lab_max_write_bytes': positive_int(raw_tools.get('lab_max_write_bytes', 200000)),
            'reply_later_daily_wakes': positive_int(raw_tools.get('reply_later_daily_wakes', 20)),
        }
        groups = tuple(raw_tools.get('tool_groups', ()))
        if any(not isinstance(item, str) or item not in TOOL_GROUPS for item in groups):
            raise ValueError('tools.tool_groups may only list: ' + ', '.join(TOOL_GROUPS))
        tools['tool_groups'] = tuple(dict.fromkeys(groups))
        if tools['max_steps'] == 1:
            raise ValueError('tools.max_steps must allow a tool call and a final response')
        folder = Path(tools['folder'])
        if folder.is_absolute() or '..' in folder.parts:
            raise ValueError('tools folder must be a safe relative path')
        grant_file = tools['persistent_append_file']
        if grant_file is not None and (not isinstance(grant_file, str) or Path(grant_file).name != grant_file or grant_file in ('', '.', '..')):
            raise ValueError('persistent append file must be a filename')
        lab = tools['lab']
        if lab is not False and (lab_name_problem(lab) or (isinstance(grant_file, str) and lab.casefold() == grant_file.casefold())):
            raise ValueError('lab must be a safe folder name distinct from the journal')
    if (cfg.get('memory') or {}).get('mode', 'native') != 'native':
        raise ValueError('memory mode must be "native"')
    windows_observation = {'enabled': _enabled_table(cfg['windows_observation'], 'windows_observation')} if 'windows_observation' in cfg else None
    screen_pop = {'enabled': _enabled_table(cfg['screen_pop'], 'screen_pop')} if 'screen_pop' in cfg else None
    windows_interaction = None
    if 'windows_interaction' in cfg:
        raw_wi = cfg['windows_interaction']
        idle_seconds = positive_int(raw_wi.get('idle_seconds', 3))
        if not 1 <= idle_seconds <= 30:
            raise ValueError('windows_interaction.idle_seconds must be from 1 to 30')
        windows_interaction = {'enabled': _enabled_table(raw_wi, 'windows_interaction'), 'idle_seconds': idle_seconds}
    if tools is None and any(d.get('enabled') for d in (cfg.get('memory') or {}, windows_observation or {},
                                                        windows_interaction or {}, screen_pop or {})):
        tools = {'enabled': False, 'folder': f'data/{character_id}/workspace', 'max_steps': 6, 'max_result_bytes': 8192}
    return tools, windows_observation, windows_interaction, screen_pop


def _plain_filename(value, suffixes, error):
    if not isinstance(value, str) or Path(value).name != value or value in ('', '.', '..') or not value.endswith(suffixes):
        raise ValueError(error)
    return value


def load_character(root, character_id):
    if not re.fullmatch(r'[a-z0-9][a-z0-9_-]*', character_id):
        raise UserError('角色编号只能用小写英文、数字、下划线和短横线。')
    root = Path(root).resolve()
    try:
        with (root / 'characters' / character_id / 'character.toml').open('rb') as handle:
            cfg = tomllib.load(handle)
        persona_path = (root / cfg['persona']).resolve()
        if not persona_path.is_relative_to(root / 'persona'):
            raise ValueError('persona must stay in persona directory')
        try:
            persona = persona_path.read_text(encoding='utf-8-sig').strip()
        except OSError as exc:
            raise UserError('读不到人设：请按 README 在 persona 文件夹放好本机人设后重开。') from exc
        if not persona:
            raise UserError('人设文件为空，请填写后重开。')
        persona_versions.snapshot(persona_path)
        models, provider_name, provider, chat_output_limit, tools_output_limit = _startup_models(root, character_id, cfg)
        tools, windows_observation, windows_interaction, screen_pop = _tool_settings(root, cfg, character_id, tools_output_limit)

        raw_auto = dict(cfg.get('autonomy', {}))
        quiet_hours = parse_quiet_hours(raw_auto.get('quiet_hours', ''))
        autonomy = {
            'interval_minutes': positive_int(raw_auto.get('interval_minutes', 180)),
            'daily_max_runs': positive_int(raw_auto.get('daily_max_runs', 6)),
            'daily_budget_cny': price(raw_auto.get('daily_budget_cny', '2')),
            'quiet_hours': quiet_hours,
            'quiet_hours_enabled': _bool(raw_auto.get('quiet_hours_enabled', quiet_hours is not None), 'autonomy.quiet_hours_enabled'),
            'threads': _bool(raw_auto.get('threads', True), 'autonomy.threads'),
            'garden_wake_enabled': _bool(raw_auto.get('garden_wake_enabled', False), 'autonomy.garden_wake_enabled'),
        }
        if raw_auto.get('max_input_tokens') is not None:
            autonomy['max_input_tokens'] = positive_int(raw_auto['max_input_tokens'])
        if raw_auto.get('max_tool_steps') is not None:
            autonomy['max_tool_steps'] = step_limit(raw_auto['max_tool_steps'])

        glance = None
        if raw_glance := dict(cfg.get('glance') or {}):
            minimum, maximum = positive_int(raw_glance.get('min_interval_minutes', 15)), positive_int(raw_glance.get('max_interval_minutes', 40))
            if maximum < minimum:
                raise ValueError('invalid glance configuration')
            glance = {'enabled': _bool(raw_glance.get('enabled', False), 'glance.enabled'),
                      'min_interval_minutes': minimum, 'max_interval_minutes': maximum,
                      'idle_seconds': positive_int(raw_glance.get('idle_seconds', 300)),
                      'max_steps': positive_int(raw_glance.get('max_steps', 4)),
                      'daily_budget_cny': price(raw_glance.get('daily_budget_cny', '1'))}

        voice = dict(cfg.get('voice') or {}) or None
        if voice is not None:
            if voice.get('provider') != 'minimax':
                raise ValueError('unsupported voice provider')
            for key in ('voice_id', 'model'):
                if key in voice:
                    if not isinstance(voice[key], str) or not voice[key].strip():
                        raise ValueError(f'voice.{key} must be a non-empty string')
                    voice[key] = voice[key].strip()

        memory = dict(cfg.get('memory') or {})
        memory.pop('mode', None)
        memory.pop('ombre_port', None)

        profile = None
        if (raw_profile := cfg.get('profile')) is not None:
            if not _bool(raw_profile.get('learned', True), 'profile.learned'):
                raise UserError('旧版 Markdown 档案（profile.learned = false）已停用，磁盘原文件已保留；请迁移到习得档案并移除 learned = false。')
            profile = {
                'file': _plain_filename(raw_profile.get('file'), ('.md', '.json'), 'profile.file has an invalid name'),
                'section_budgets': _resolve_section_budgets(raw_profile, strict=True),
            }
            if (raw_budget := raw_profile.get('evidence_budget_ms')) is not None:
                if type(raw_budget) is not int or not 100 <= raw_budget <= 10000:
                    raise ValueError('profile.evidence_budget_ms must be an integer from 100 to 10000')
                profile['evidence_budget_ms'] = raw_budget
            if isinstance(nested := raw_profile.get('relationship_base'), dict):
                profile['relationship_base'] = relationship_settings(profile | {'relationship_base': nested})

        user_persona = None
        if (raw_user := cfg.get('user_persona')) is not None:
            user_persona = {
                'file': _plain_filename(raw_user.get('file'), ('.md',), 'user_persona.file must be a .md filename'),
                'max_bytes': positive_int(raw_user.get('max_bytes', 4000)),
            }

        bg_path, vs_path = background_path(persona_path), voice_path(persona_path)
        role_files = [('人设 (persona)', persona_path), ('背景资料 (background)', bg_path), ('说话样例 (voice_style)', vs_path)]
        if user_persona is not None:
            role_files.append(('关于你 (user_persona)', (persona_path.parent / user_persona['file']).resolve()))
        seen = {}
        for label, candidate in role_files:
            if (key := path_key(candidate)) in seen:
                raise UserError(f'角色配置路径冲突：{seen[key]} 与 {label} 不能指向同一个文件（{candidate.name}）。')
            seen[key] = label

        web = {'enabled': _enabled_table(cfg['web'], 'web')} if 'web' in cfg else None
        keep_checkpoint = _bool(dict(cfg.get('context') or {}).get('work_checkpoint', True), 'context.work_checkpoint')
        return Character(
            character_id, str(cfg['name']), persona, positive_int(cfg.get('history_rounds', 20)),
            chat_output_limit, provider, provider_name, memory, tools, autonomy, voice, profile, web,
            windows_observation, windows_interaction, screen_pop, glance,
            persona_path=str(persona_path), background=str(bg_path), voice_style=str(vs_path),
            models=models, model_revision=models.revision, context={'work_checkpoint': keep_checkpoint},
            user_persona=user_persona, root=str(root), user_name=str(cfg.get('user_name') or '用户'),
            _persona_file_id=file_identity(persona_path.stat()),
        )
    except UserError:
        raise
    except SettingsError as exc:
        raise UserError(str(exc)) from None
    except (OSError, KeyError, ValueError, TypeError, ArithmeticError) as exc:
        raise UserError('角色配置无法读取或字段无效，请检查 character.toml。') from exc
