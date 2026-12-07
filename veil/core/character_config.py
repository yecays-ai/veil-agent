"""Resolve a role's startup configuration and model/tool settings."""
from dataclasses import dataclass
from decimal import Decimal
import json
from pathlib import Path
import re
import tomllib

from veil.core.agent_types import UserError, character_name, user_name, identity_text
from veil.core.model_settings import SettingsError
from veil.persona import persona_versions
from veil.persona.background import background_path
from veil.persona.voice_style import voice_path
from veil.tools.tool_aliases import validate_tool_aliases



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
    desktop_file_read: dict = None
    screen_pop: dict = None
    glance: dict = None
    background: str = None
    voice_style: str = None  # ticket 355: local file next to the persona
    # Ticket 134: background memory work uses this model; None means the chat model.
    background_provider: dict = None
    models: object = None
    tool_aliases: dict = None
    # Ticket 237: optional workbench executor (OpenCode); None or enabled=False means the tool is not offered.
    executor: dict = None
    # Ticket 390: ordinary-chat work checkpoint (see [context] in character.toml).
    context: dict = None
    # Ticket 394: where the persona file is, for saving it from the Peter page.
    persona_path: str = None
    # Ticket 394: Lan's own persona, separate from Peter's notes about her.
    user_persona: dict = None
    # P2-B: the config/secret root of this instance; None means the repository root (normal launch).
    root: str = None
    user_name: str = '用户'


def semantic_role(value):
    """Legacy display names are read aliases, never replacements inside historical prose."""
    return {'Lan': 'user', 'lan': 'user', 'Peter': 'character', 'peter': 'character',
            'assistant': 'character'}.get(value, value) if isinstance(value, str) else value


def identity_fields(row):
    return {key: [identity_fields(item) if isinstance(item, dict) else item for item in value]
            if key == 'history' and isinstance(value, list) else
            semantic_role(value) if key in ('actor', 'owner', 'created_by', 'updated_by',
                                               'deleted_by', 'by', 'sender', 'recipient', 'source') else value
            for key, value in row.items()}


def preserve_identity_rows(rows, originals):
    """A normal save must not migrate untouched old rows from its read projection."""
    by_id = {row['id']: row for row in originals}
    return [by_id[row['id']] if row['id'] in by_id and identity_fields(by_id[row['id']]) == row
            else row for row in rows]


def positive_int(value):
    if type(value) is not int or value <= 0:
        raise ValueError('positive integer required')
    return value


def parse_quiet_hours(value):
    """'01:00-06:00' -> ((1, 0), (6, 0)); an empty value means no quiet hours."""
    if value in (None, ''):
        return None
    try:
        start, end = str(value).split('-')
        parsed = []
        for part in (start, end):
            hour, minute = part.strip().split(':')
            hour, minute = int(hour), int(minute)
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
    modalities = provider.get('input_modalities')
    if modalities is not None:
        if (not isinstance(modalities, list) or not modalities
                or any(item not in ('text', 'image') for item in modalities)
                or 'text' not in modalities):
            raise ValueError('input_modalities')
    if 'supports_tools' in provider and provider['supports_tools'] is not None:
        if type(provider['supports_tools']) is not bool:
            raise ValueError('supports_tools')
    return provider


# Ticket 317: a placeholder only for the "no API model configured" startup path. It is never listed as a
# model or treated as callable; requests fail with a clear "choose a model" message until Lan picks one.
MISSING_PROVIDER = {
    'model': '未选择模型', 'base_url': '', 'api_key_env': '', 'thinking': 'enabled',
    'max_input_tokens': 4096, 'input_cny_per_million': Decimal(0),
    'cached_input_cny_per_million': Decimal(0), 'output_cny_per_million': Decimal(0),
    'label': '未选择模型', 'missing': True,
}


def _executor_roots(value):
    if not isinstance(value, list) or not all(isinstance(r, str) and r.strip() for r in value):
        raise ValueError('executor.project_roots must be a list of folder paths')
    return [r.strip() for r in value]


WORKBENCH_LOCAL_KEYS = {'enabled': bool, 'project_roots': list, 'container_image': str, 'web_hosts': list}
REMOVED_WORKBENCH_KEYS = {'host_mode', 'host_keep_old_tools', 'host_desktop_handover'}


def _web_hosts(value):
    """Sites the workbench's headless browser may open (host names only; empty = no browsing)."""
    if not isinstance(value, list) or len(value) > 50 or any(
            not isinstance(h, str) or not re.fullmatch(r'[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?', h.casefold()) for h in value):
        raise ValueError('executor.web_hosts must be a list of host names')
    return [h.casefold() for h in value]


def workbench_local_path(root, character_id):
    return Path(root) / 'data' / character_id / 'workbench.json'


def workbench_local_settings(root, character_id):
    """Ticket 239: the workbench switch lives in data/<character>/workbench.json (git-ignored, survives updates), so
    turning it on never edits a tracked file. Only enabled, project_roots and container_image may be set here."""
    path = workbench_local_path(root, character_id)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding='utf-8-sig'))
    except (OSError, ValueError) as exc:
        raise UserError('工作台本地设置读不了，请删掉或修好 data 里的 workbench.json。') from exc
    if isinstance(data, dict):  # host-path switches (tickets 329-334) were removed; old files may still carry them
        data = {k: v for k, v in data.items() if k not in REMOVED_WORKBENCH_KEYS}
    if not isinstance(data, dict) or any(k not in WORKBENCH_LOCAL_KEYS or type(v) is not WORKBENCH_LOCAL_KEYS[k]
                                         for k, v in data.items()):
        raise UserError('工作台本地设置字段无效，请删掉或修好 data 里的 workbench.json。')
    return data


def _startup_models(root, character_id, cfg):
    providers = cfg.get('providers')
    if not isinstance(providers, dict):
        providers = {}
    default_name = cfg.get('provider')
    provider = None
    selected = providers.get(default_name)
    if isinstance(selected, dict) and selected.get('kind') != 'claude_agent':
        # A normal default must stay explicit: a broken one is a real config error, not a cue
        # to silently switch Peter to another paid provider.
        provider = toml_provider(selected)
    elif isinstance(selected, dict) or not providers:
        # Ticket 317: an old character.toml may point at the removed channel or have no provider
        # table. Use the first provider that actually parses; skip invalid ones.
        for name, raw in providers.items():
            if not isinstance(raw, dict) or raw.get('kind') == 'claude_agent':
                continue
            try:
                candidate = toml_provider(raw)
            except (KeyError, ValueError, TypeError, ArithmeticError):
                continue
            default_name, provider = name, candidate
            break
    else:
        raise ValueError(f'provider {default_name!r} does not exist')
    if provider is None:
        # No API provider exists at all. Start with an explicit non-callable placeholder so Lan can
        # still open settings and add one; it is never listed or used as an available model.
        default_name = '__missing__'
        provider = dict(MISSING_PROVIDER)
        builtins = {}
    else:
        builtins = {default_name: provider}
        for name, raw in providers.items():
            if not isinstance(raw, dict) or name in builtins or raw.get('kind') == 'claude_agent':
                continue
            try:
                builtins[name] = toml_provider(raw)
            except (KeyError, ValueError, TypeError, ArithmeticError):
                continue  # an unused, broken profile must not stop Peter
    from veil.core.model_settings import ModelSettings
    # Ticket 134: Lan's own model list on this computer picks Peter's and the background's models.
    models = ModelSettings(root, character_id, builtins, default_name)
    default_output = positive_int(cfg.get('max_output_tokens', 1024))
    raw_tools = cfg.get('tools') or {}
    models.output_defaults = {'chat': default_output,
                              'tools': positive_int(raw_tools.get('max_output_tokens', default_output))}
    model_limits = models.effective_output_limits()
    peter_choice = models.startup_choice('peter')
    if peter_choice is None:
        provider_name, provider = '', dict(MISSING_PROVIDER)
    else:
        _, provider_name, provider = peter_choice
    provider_output = provider.get('max_output_tokens')
    chat_output_limit = provider_output or model_limits['chat']
    tools_output_limit = min(model_limits['tools'], provider_output) if provider_output else model_limits['tools']
    background_choice = models.startup_choice('background')
    background_provider = (dict(MISSING_PROVIDER) if background_choice is None
                           else background_choice[2])
    return models, provider_name, provider, background_provider, chat_output_limit, tools_output_limit


def _tool_settings(root, cfg, character_id, tools_output_limit):
    tools = dict(cfg['tools']) if 'tools' in cfg else None
    raw_tools = dict(tools) if tools is not None else {}
    if tools is not None:
        enabled = tools.get('enabled', True)
        if type(enabled) is not bool:
            raise ValueError('tools.enabled must be boolean')
        python_sandbox = tools.get('python_sandbox', False)
        if type(python_sandbox) is not bool:
            raise ValueError('tools.python_sandbox must be boolean')
        split_paragraphs = tools.get('split_bubbles', True)
        if type(split_paragraphs) is not bool:
            raise ValueError('tools.split_bubbles must be boolean')
        tools = {
            'enabled': enabled,
            'python_sandbox': python_sandbox,
            'split_bubbles': split_paragraphs,
            'folder': str(tools.get('folder', f'data/{character_id}/workspace')),
            'max_steps': positive_int(tools.get('max_steps', 6)),
            'max_result_bytes': positive_int(tools.get('max_result_bytes', 8192)),
            'max_output_tokens': tools_output_limit,
            'persistent_append_file': tools.get('persistent_append_file'),
            'lab': tools.get('lab', 'lab'),
            'lab_max_write_bytes': positive_int(tools.get('lab_max_write_bytes', 200000)),
            'reply_later_max_hours': positive_int(tools.get('reply_later_max_hours', 24)),
            'reply_later_max_deferrals': positive_int(tools.get('reply_later_max_deferrals', 2)),
            'reply_later_max_pending': positive_int(tools.get('reply_later_max_pending', 3)),
            'reply_later_daily_wakes': positive_int(tools.get('reply_later_daily_wakes', 20)),
        }
        from veil.tools.tool_groups import TOOL_GROUPS
        groups = tuple(raw_tools.get('tool_groups', ()))
        if any(not isinstance(item, str) or item not in TOOL_GROUPS for item in groups):
            raise ValueError('tools.tool_groups may only list: ' + ', '.join(TOOL_GROUPS))
        tools['tool_groups'] = groups
        if tools['max_steps'] < 2:
            raise ValueError('tools.max_steps must allow a tool call and a final response')
        folder = Path(tools['folder'])
        if folder.is_absolute() or '..' in folder.parts:
            raise ValueError('tools folder must be a safe relative path')
        grant_file = tools['persistent_append_file']
        if grant_file is not None and (not isinstance(grant_file, str) or
                                      Path(grant_file).name != grant_file or
                                      grant_file in ('', '.', '..')):
            raise ValueError('persistent append file must be a filename')
        from veil.tools.tools_agent import lab_name_problem
        lab = tools['lab']
        if lab is not False and (lab_name_problem(lab) or
                (isinstance(grant_file, str) and lab.casefold() == grant_file.casefold())):
            raise ValueError('lab must be a safe folder name distinct from the journal')
    memory_mode_setting = (cfg.get('memory') or {}).get('mode', 'native')
    if memory_mode_setting != 'native':
        # The background "extract" mode was retired in ticket 090.
        raise ValueError('memory mode must be "native"')
    windows_observation = cfg.get('windows_observation')
    if windows_observation is not None:
        if not isinstance(windows_observation, dict):
            raise ValueError('windows_observation must be a table')
        enabled = windows_observation.get('enabled', False)
        if type(enabled) is not bool:
            raise ValueError('windows_observation.enabled must be boolean')
        windows_observation = {'enabled': enabled}
    windows_interaction = cfg.get('windows_interaction')
    if windows_interaction is not None:
        if not isinstance(windows_interaction, dict):
            raise ValueError('windows_interaction must be a table')
        enabled = windows_interaction.get('enabled', False)
        if type(enabled) is not bool:
            raise ValueError('windows_interaction.enabled must be boolean')
        apps_file = windows_interaction.get('apps_file', 'windows-apps.toml')
        if (not isinstance(apps_file, str) or Path(apps_file).name != apps_file
                or apps_file in ('', '.', '..') or not apps_file.endswith('.toml')):
            raise ValueError('windows_interaction.apps_file must be a local TOML filename')
        idle_seconds = positive_int(windows_interaction.get('idle_seconds', 3))
        if not 1 <= idle_seconds <= 30:
            raise ValueError('windows_interaction.idle_seconds must be from 1 to 30')
        if enabled:
            character_root = (root / 'characters' / character_id).resolve()
            app_file = (character_root / apps_file).resolve()
            if not app_file.is_relative_to(character_root) or not app_file.is_file():
                raise ValueError('the Windows app allowlist must exist inside this character folder')
        windows_interaction = {
            'enabled': enabled,
            'apps_file': apps_file,
            'idle_seconds': idle_seconds,
        }
    desktop_file_read = cfg.get('desktop_file_read')
    if desktop_file_read is not None:
        if not isinstance(desktop_file_read, dict):
            raise ValueError('desktop_file_read must be a table')
        enabled = desktop_file_read.get('enabled', False)
        if type(enabled) is not bool:
            raise ValueError('desktop_file_read.enabled must be boolean')
        desktop_file_read = {'enabled': enabled}
    tool_aliases = validate_tool_aliases(cfg.get('tool_aliases'))
    screen_pop = cfg.get('screen_pop')
    if screen_pop is not None:
        if not isinstance(screen_pop, dict):
            raise ValueError('screen_pop must be a table')
        enabled = screen_pop.get('enabled', False)
        if type(enabled) is not bool:
            raise ValueError('screen_pop.enabled must be boolean')
        screen_pop = {'enabled': enabled}
    if tools is None and ((cfg.get('memory') or {}).get('mode') == 'native'
                          or (windows_observation or {}).get('enabled')
                          or (windows_interaction or {}).get('enabled')
                          or (desktop_file_read or {}).get('enabled')
                          or (screen_pop or {}).get('enabled')):
        # Native memory runs on the tool loop; files stay off unless [tools] says otherwise.
        tools = {'enabled': False, 'folder': f'data/{character_id}/workspace',
                 'max_steps': 6, 'max_result_bytes': 8192}
    return tools, windows_observation, windows_interaction, desktop_file_read, tool_aliases, screen_pop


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
        persona_versions.snapshot(persona_path)  # ticket 214: never raises
        (models, provider_name, provider, background_provider,
         chat_output_limit, tools_output_limit) = _startup_models(root, character_id, cfg)
        (tools, windows_observation, windows_interaction, desktop_file_read,
         tool_aliases, screen_pop) = _tool_settings(root, cfg, character_id, tools_output_limit)
        autonomy = dict(cfg.get('autonomy', {}))
        interval = positive_int(autonomy.get('interval_minutes', 180))
        daily_runs = positive_int(autonomy.get('daily_max_runs', 6))
        min_alarm_gap = positive_int(autonomy.get('min_alarm_gap_minutes', 15))
        autonomy_daily = price(autonomy.get('daily_budget_cny', '2'))
        quiet_hours = parse_quiet_hours(autonomy.get('quiet_hours', ''))
        quiet_enabled = autonomy.get('quiet_hours_enabled', quiet_hours is not None)
        if type(quiet_enabled) is not bool:
            raise ValueError('autonomy.quiet_hours_enabled must be boolean')
        threads = autonomy.get('threads', True)
        if type(threads) is not bool:
            raise ValueError('autonomy.threads must be boolean')
        autonomy_input = autonomy.get('max_input_tokens')
        run_budget = autonomy.get('run_budget_cny')
        max_tool_steps = autonomy.get('max_tool_steps')
        autonomy = {'interval_minutes': interval, 'daily_max_runs': daily_runs,
                    'daily_budget_cny': autonomy_daily,
                    'min_alarm_gap_minutes': min_alarm_gap,
                    'quiet_hours': quiet_hours, 'quiet_hours_enabled': quiet_enabled,
                    'threads': threads}
        if autonomy_input is not None:
            autonomy['max_input_tokens'] = positive_int(autonomy_input)
        # Ticket 217: a wake stops by what it has spent, with a step count only as a safety ceiling.
        if run_budget is not None:
            autonomy['run_budget_cny'] = price(run_budget)
        if max_tool_steps is not None or run_budget is not None:
            autonomy['max_tool_steps'] = positive_int(max_tool_steps if max_tool_steps is not None else 60)
        glance_config = dict(cfg.get('glance') or {})
        glance = None
        if glance_config:
            enabled = glance_config.get('enabled', False)
            minimum = positive_int(glance_config.get('min_interval_minutes', 15))
            maximum = positive_int(glance_config.get('max_interval_minutes', 40))
            idle_seconds = positive_int(glance_config.get('idle_seconds', 300))
            max_steps = positive_int(glance_config.get('max_steps', 4))
            glance_daily = price(glance_config.get('daily_budget_cny', '1'))
            if type(enabled) is not bool or maximum < minimum or max_steps > 4:
                raise ValueError('invalid glance configuration')
            glance = {'enabled': enabled, 'min_interval_minutes': minimum,
                      'max_interval_minutes': maximum, 'idle_seconds': idle_seconds,
                      'max_steps': max_steps, 'daily_budget_cny': glance_daily}
        voice = dict(cfg.get('voice') or {}) or None
        if voice is not None and voice.get('provider') != 'minimax':
            raise ValueError('unsupported voice provider')
        memory = dict(cfg.get('memory') or {})
        if memory.get('enabled', False):
            # P3-2: no Ombre listener/port; Brain is the memory backend.
            memory.pop('ombre_port', None)
        profile = cfg.get('profile')
        if profile is not None:
            raw_profile = profile
            profile_file = profile.get('file')
            learned = profile.get('learned', False)
            if type(learned) is not bool:
                raise ValueError('profile.learned must be boolean')
            allowed = ('.md', '.json') if learned else ('.md',)
            if (not isinstance(profile_file, str) or Path(profile_file).name != profile_file
                    or profile_file in ('', '.', '..') or not profile_file.endswith(allowed)):
                raise ValueError('profile.file has an invalid name')
            profile = {'file': profile_file, 'max_bytes': positive_int(profile.get('max_bytes', 3000))}
            if learned:
                from veil.brain.learned_context import SECTION_BUDGETS
                profile['learned'] = True
                section_budgets = dict(SECTION_BUDGETS)
                raw_budgets = raw_profile.get('section_budgets')
                if isinstance(raw_budgets, dict):
                    for sec in section_budgets:
                        if sec in raw_budgets:
                            section_budgets[sec] = positive_int(raw_budgets[sec])
                for sec in section_budgets:
                    key = f'{sec}_max_bytes'
                    if key in raw_profile:
                        section_budgets[sec] = positive_int(raw_profile[key])
                if 'max_bytes' in raw_profile:
                    profile['legacy_max_bytes'] = positive_int(raw_profile['max_bytes'])
                profile['section_budgets'] = section_budgets
                profile['max_bytes'] = sum(section_budgets.values())
                raw_budget = raw_profile.get('evidence_budget_ms')
                if raw_budget is not None:
                    if type(raw_budget) is not int or not 100 <= raw_budget <= 10000:
                        raise ValueError('profile.evidence_budget_ms must be an integer from 100 to 10000')
                    profile['evidence_budget_ms'] = raw_budget
                legacy = profile.get('legacy_file', 'about-lan.md')
                if (not isinstance(legacy, str) or Path(legacy).name != legacy
                        or not legacy.endswith('.md')):
                    raise ValueError('profile.legacy_file must be a .md filename')
                profile['legacy_file'] = legacy
                nested = raw_profile.get('relationship_base')
                if isinstance(nested, dict):
                    from veil.brain.relationship_base import settings as relationship_settings
                    profile['relationship_base'] = relationship_settings({'relationship_base': nested})
        user_persona = cfg.get('user_persona')
        if user_persona is not None:
            user_file = user_persona.get('file')
            if (not isinstance(user_file, str) or Path(user_file).name != user_file
                    or user_file in ('', '.', '..') or not user_file.endswith('.md')):
                raise ValueError('user_persona.file must be a .md filename')
            user_persona = {'file': user_file,
                            'max_bytes': positive_int(user_persona.get('max_bytes', 4000))}
        web = cfg.get('web')
        if web is not None:
            enabled = web.get('enabled', False)
            if type(enabled) is not bool:
                raise ValueError('web.enabled must be boolean')
            github_readonly = web.get('github_readonly', False)
            browser_interaction = web.get('browser_interaction', False)
            xiaohongshu_readonly = web.get('xiaohongshu_readonly', False)
            if type(xiaohongshu_readonly) is not bool:
                raise ValueError('web.xiaohongshu_readonly must be boolean')
            if type(browser_interaction) is not bool:
                raise ValueError('web.browser_interaction must be boolean')
            github_repository = web.get('github_repository', '')
            if type(github_readonly) is not bool or not isinstance(github_repository, str):
                raise ValueError('Invalid public GitHub research settings')
            if github_repository and not re.fullmatch(
                    r'[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}', github_repository):
                raise ValueError('Invalid public GitHub repository')
            web = {'enabled': enabled, 'github_readonly': github_readonly,
                   'browser_interaction': browser_interaction,
                   'xiaohongshu_readonly': xiaohongshu_readonly,
                   'github_repository': github_repository}
        executor = cfg.get('executor')
        local = workbench_local_settings(root, character_id)  # ticket 239: lan's own switch, kept out of the repo
        if local:
            executor = {**(executor or {}), **local}
        if executor is not None:
            if type(executor.get('enabled', False)) is not bool:
                raise ValueError('executor.enabled must be boolean')
            executor = {'enabled': executor.get('enabled', False),
                        'command': str(executor.get('command', '')),
                        'max_seconds': positive_int(executor.get('max_seconds', 600)),
                        'repeat_limit': positive_int(executor.get('repeat_limit', 3)),
                        'run_budget_cny': str(price(executor.get('run_budget_cny', '0.5'))),
                        'wake_budget_cny': str(price(executor.get('wake_budget_cny', '0.3'))),
                        'project_roots': _executor_roots(executor.get('project_roots', [])),
                        'container_image': str(executor.get('container_image', '')),
                        'web_hosts': _web_hosts(executor.get('web_hosts', [])),
                        'maintenance_repo': str(executor.get('maintenance_repo') or root),
                        'worktree_root': str(executor.get('worktree_root') or (Path(root).parent / 'worktrees')),
                        'github_repo': str(executor.get('github_repo') or 'yecays-ai/veil-agent'),
                        'github_token_file': str(executor.get('github_token_file') or ''),
                        'maintenance_hours': positive_int(executor.get('maintenance_hours', 2))}
        context_cfg = dict(cfg.get('context') or {})
        keep_checkpoint = context_cfg.get('work_checkpoint', True)
        if type(keep_checkpoint) is not bool:
            raise ValueError('context.work_checkpoint must be boolean')
        return Character(character_id, str(cfg['name']), persona,
                         positive_int(cfg.get('history_rounds', 20)),
                         chat_output_limit, provider, provider_name,
                         memory, tools, autonomy, voice, profile, web, windows_observation,
                         windows_interaction, desktop_file_read, screen_pop, glance,
                         persona_path=str(persona_path),
                         background=str(background_path(persona_path)),
                         voice_style=str(voice_path(persona_path)),
                         background_provider=background_provider, models=models,
                         tool_aliases=tool_aliases, executor=executor,
                         context={'work_checkpoint': keep_checkpoint},
                         user_persona=user_persona, root=str(root), user_name=str(cfg.get('user_name') or '用户'))
    except UserError:
        raise
    except SettingsError as exc:
        raise UserError(str(exc)) from None
    except (OSError, KeyError, ValueError, TypeError, ArithmeticError) as exc:
        raise UserError('角色配置无法读取或字段无效，请检查 character.toml。') from exc
