"""Local self-written stdio service lifecycle on the existing MCP connection layer."""
from pathlib import Path
import hashlib
import json
import os
import re
import shutil
import sys

from veil.paths import PROJECT_ROOT as ROOT


NAME = re.compile(r'^[a-z][a-z0-9_]{0,31}$')
TOOL_PREFIX = 'mcp__'
_TOOL_NAME = re.compile(r'mcp__([a-z][a-z0-9_]{0,31}?)__(.+)')


def split_tool_name(name):
    match = _TOOL_NAME.fullmatch(name) if isinstance(name, str) else None
    return match.groups() if match else (None, None)


class MCPConfigError(ValueError):
    pass


class MCPSourceError(MCPConfigError):
    """A safe, program-defined local source error (not subprocess output)."""


BUILTIN_ADAPTERS = {'qq': 'qq-account.json'}
CHROME_BRIDGE_SERVICE = 'chrome_bridge'
CHROME_BRIDGE_PORT = 18787
GITHUB_SERVICE = 'github'
MANAGED_SERVICES = ('nowhere', CHROME_BRIDGE_SERVICE, GITHUB_SERVICE)
GITHUB_MCP_VERSION = 'v1.14.0'


def _github_command():
    exe = 'github-mcp-server.exe' if os.name == 'nt' else 'github-mcp-server'
    candidates = (shutil.which('github-mcp-server'), ROOT / '.deps' / 'github-mcp-server' / exe,
                  Path.home() / 'go' / 'bin' / exe)
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return str(candidate), ['stdio', '--toolsets=all']
    go = shutil.which('go')
    if go:
        return go, ['run', f'github.com/github/github-mcp-server/cmd/github-mcp-server@{GITHUB_MCP_VERSION}',
                    'stdio', '--toolsets=all']
    return None, []


def default_services(cfg=None):
    """Offer installed native integrations using only this instance's pairing or GitHub identity."""
    from dotenv import dotenv_values
    from veil.core.runtime_env import env_file
    try:
        values = dotenv_values(env_file(cfg), interpolate=False, encoding='utf-8-sig')
    except OSError:
        values = {}
    enabled = (getattr(cfg, 'web', None) or {}).get('enabled') is True
    services, environments = [], {}
    desktop = getattr(cfg, 'windows_interaction', None) or {}
    if sys.platform == 'win32' and desktop.get('enabled') is True:
        local = Path(os.environ.get('LOCALAPPDATA') or Path.home() / 'AppData' / 'Local')
        entry = local.resolve() / 'VEIL' / 'chrome-bridge' / 'dist' / 'index.js'
        extension_id = (values.get('CHROME_BRIDGE_EXTENSION_ID') or '').strip()
        token = (values.get('CHROME_BRIDGE_TOKEN') or '').strip()
        if (re.fullmatch(r'[a-p]{32}', extension_id) and token and entry.is_file()
                and (node := shutil.which('node.exe'))):
            services.append({
                'id': CHROME_BRIDGE_SERVICE, 'managed': CHROME_BRIDGE_SERVICE, 'command': str(Path(node).resolve()),
                'args': [str(entry), '--port', str(CHROME_BRIDGE_PORT)], 'cwd': None, 'enabled': enabled, 'permission': 'ask',
            })
            environments[CHROME_BRIDGE_SERVICE] = {'CHROME_BRIDGE_EXTENSION_ID': extension_id, 'CHROME_BRIDGE_TOKEN': token}
    for key in ('GITHUB_PERSONAL_ACCESS_TOKEN', 'GH_TOKEN', 'GITHUB_TOKEN'):
        if token := (values.get(key) or '').strip():
            command, args = _github_command()
            if command:
                services.append({'id': 'github', 'managed': 'github', 'command': command, 'args': args,
                                 'cwd': None, 'enabled': enabled, 'permission': 'ask'})
                environments['github'] = {'GITHUB_PERSONAL_ACCESS_TOKEN': token}
            break
    return services, environments


def package_metadata(raw, *, installed=False):
    limits = {'name': 80, 'version': 32, 'description': 300}
    if (not isinstance(raw, dict) or set(raw) != set(limits) | ({'sha256'} if installed else set())
            or any(not isinstance(raw[k], str) or not 0 < len(raw[k].strip()) <= limit
                   or any(ord(ch) < 32 for ch in raw[k]) for k, limit in limits.items())):
        raise MCPConfigError('扩展清单需要有效的 name、version、description。')
    metadata = {k: raw[k].strip() for k in limits}
    if installed:
        if not isinstance(raw['sha256'], str) or not re.fullmatch(r'[0-9a-f]{64}', raw['sha256']):
            raise MCPConfigError('扩展源码版本无效，请重新导入清单。')
        metadata['sha256'] = raw['sha256']
    return metadata


def validate_service(raw):
    sid = raw.get('id') if isinstance(raw, dict) else None
    if not isinstance(sid, str) or not NAME.fullmatch(sid) or '__' in sid or sid.endswith('_'):
        raise MCPConfigError('服务 ID 只能使用小写字母、数字和下划线，并以字母开头。')
    if raw.get('builtin') is True:
        if 'package' in raw:
            raise MCPConfigError('内置服务不能作为本地扩展导入。')
        adapter = raw.get('adapter', sid)
        if not isinstance(adapter, str) or adapter not in BUILTIN_ADAPTERS or type(raw.get('enabled')) is not bool:
            raise MCPConfigError('内置 MCP 服务配置无效。')
        return {'id': sid, 'adapter': adapter, 'builtin': True, 'enabled': raw['enabled'],
                'permission': 'direct', 'command': '', 'args': [], 'cwd': None}
    managed = raw.get('managed')
    if managed not in (None, *MANAGED_SERVICES):
        raise MCPConfigError('内置服务标记无效。')
    command = raw.get('command')
    args = raw.get('args', [])
    if not isinstance(command, str) or not command.strip() or len(command) > 500 or '\x00' in command:
        raise MCPConfigError('请输入有效的本地启动命令。')
    if not isinstance(args, list) or len(args) > 30 or any(
            not isinstance(arg, str) or len(arg) > 2000 or '\x00' in arg for arg in args):
        raise MCPConfigError('启动参数必须是字符串列表。')
    cwd = raw.get('cwd') or None
    if cwd is not None and (not isinstance(cwd, str) or len(cwd) > 1000 or '\x00' in cwd):
        raise MCPConfigError('工作目录无效。')
    permission = raw.get('permission', 'ask')
    if permission not in ('ask', 'direct'):
        raise MCPConfigError('服务权限无效。')
    direct_grant = raw.get('direct_grant', False)
    if managed == 'nowhere' and type(direct_grant) is not bool:
        raise MCPConfigError('乌有乡直接调用授权状态无效。')
    enabled = raw.get('enabled', True)
    if type(enabled) is not bool:
        raise MCPConfigError('服务开关无效。')
    result = {'id': raw['id'], 'command': command.strip(), 'args': args, 'cwd': cwd,
              'enabled': enabled and (managed != 'nowhere' or direct_grant), 'permission': permission}
    if managed:
        result['managed'] = managed
        result['direct_grant'] = direct_grant
    if 'package' in raw:
        if managed or not local_script(result) or permission != 'ask':
            raise MCPConfigError('本地扩展必须使用角色自己的脚本，调用权限为每次询问。')
        result['package'] = package_metadata(raw['package'], installed=True)
    return result


def validate_config(raw):
    if not isinstance(raw, dict) or not isinstance(raw.get('enabled'), bool):
        raise MCPConfigError('MCP 总开关无效。')
    services = raw.get('services')
    if not isinstance(services, list):
        raise MCPConfigError('MCP 服务列表无效。')
    result = [validate_service(row) for row in services]
    managed = [s['managed'] for s in result if s.get('managed')]
    if len(set(managed)) != len(managed) or sum(not (s.get('managed') or s.get('builtin')) for s in result) > 20:
        raise MCPConfigError('最多配置 20 个本地 MCP 服务，受管服务不能重复。')
    if len({i['id'] for i in result}) != len(result):
        raise MCPConfigError('服务 ID 不能重复。')
    adapters = [i['adapter'] for i in result if i.get('builtin')]
    if len(set(adapters)) != len(adapters):
        raise MCPConfigError('内置 MCP 集成不能重复配置。')
    return {'enabled': raw['enabled'], 'services': result}

def _unique_id(base, taken, limit=32):
    candidate, suffix = base[:limit].rstrip('_'), 2
    while candidate in taken:
        candidate = base[:limit - len(f'_{suffix}')].rstrip('_') + f'_{suffix}'
        suffix += 1
    return candidate


def registry_config(path, initial_services, character_id):
    """Load the saved registry and propose installed-service migrations without changing it."""
    existed = path.exists()
    try:
        raw = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        raw = {'enabled': False, 'services': []}
    removed = False
    if isinstance(raw, dict) and isinstance(raw.get('services'), list):
        kept, off = [], set()
        for row in raw['services']:
            retired = row.get('adapter', row.get('id')) if isinstance(row, dict) and row.get('builtin') is True else None
            if isinstance(row, dict) and row.get('managed') == 'playwright':
                retired = CHROME_BRIDGE_SERVICE
            elif retired is None or retired in BUILTIN_ADAPTERS:
                kept.append(row)
                continue
            if row.get('enabled') is False:
                off.add(retired)
        removed = len(kept) != len(raw['services'])
        raw['services'] = kept
        if off:
            initial_services = [{**s, 'enabled': False} if s.get('managed') in off else s
                                for s in initial_services or ()]
    config = validate_config(raw)
    installed = {s.get('managed') for s in initial_services or ()}
    rows = {s['id']: s for s in config['services']
            if not s['enabled'] or s.get('managed') not in (GITHUB_SERVICE, CHROME_BRIDGE_SERVICE) or s['managed'] in installed}
    providers = {s.get('adapter') or s.get('managed'): s for s in rows.values() if s.get('builtin') or s.get('managed')}
    adapters = ({'id': sid, 'adapter': sid, 'builtin': True, 'enabled': False}
                for sid, fname in BUILTIN_ADAPTERS.items() if (path.parent / fname).is_file())
    for item in [*adapters, *(initial_services or ())]:
        provider = item.get('adapter') or item.get('managed')
        current = providers.get(provider)
        if current:
            if item.get('managed'):
                # Only switches/consent belong to the saved row; launch details come from this installation.
                rows[current['id']] = {**item, 'id': current['id'], 'enabled': current['enabled'],
                                       'direct_grant': current.get('direct_grant', False)}
            continue
        sid = item['id']
        if sid in rows:
            prefix = 'veil' if item.get('builtin') else re.sub(r'[^a-z0-9]+', '_', character_id.lower()).strip('_')
            sid = _unique_id(f"{prefix if prefix[:1].isalpha() else 'veil_' + prefix}_{sid}", rows)
        rows[sid] = {**item, 'id': sid}
    services = list(rows.values())
    proposed = {'enabled': config['enabled'] or (not existed and any(r['enabled'] for r in services)),
                'services': services} if removed or services != config['services'] else None
    return config, proposed


def editable_config(raw, current_config):
    if isinstance(raw, dict) and isinstance(raw.get('services'), list):
        rows = list(raw['services'])
        managed = {r['id']: r for r in current_config['services'] if r.get('managed')}
        for i, row in enumerate(rows):
            if not isinstance(row, dict):
                continue
            key = row.get('id')
            current = managed.get(key) if isinstance(key, str) else None
            if current and not row.get('builtin') and row.get('managed', current['managed']) == current['managed']:
                del managed[key]
                rows[i] = {**current, 'enabled': row.get('enabled', current['enabled'])}
                if current['managed'] == 'nowhere':
                    rows[i]['direct_grant'] = row.get('direct_grant', current.get('direct_grant') is True and rows[i]['enabled'])
            elif row.get('managed'):
                raise MCPConfigError('只能使用程序注册的受管服务配置。')
        raw = {**raw, 'services': [*rows, *managed.values()]}
    return validate_config(raw)


def local_script(service):
    """Recognize only the saved role-relative form of a self-written MCP script."""
    sid = service['id']
    args = service.get('args') or []
    if (not sid.startswith('self_') or service.get('command') != 'python'
            or len(args) != 2 or args[0] != '-u' or service.get('cwd')):
        return None
    source = Path(args[1])
    if (source.anchor or '..' in source.parts or ':' in args[1]
            or source.name != f'{sid}.py' or source.parent.name != 'mcp-local'):
        return None
    return source.as_posix()


def local_source(root, row):
    relative = local_script(row)
    if not relative:
        raise MCPSourceError('Invalid local MCP source path.')
    source = root / relative
    try:
        resolved = source.resolve(strict=True)
        if (not resolved.is_relative_to(root)
                or resolved.relative_to(root).as_posix().casefold() != relative.casefold()
                or not resolved.is_file()):
            raise MCPSourceError('Local MCP source must be a regular file in its recorded folder.')
    except (OSError, RuntimeError):
        raise MCPSourceError('Local MCP source is unavailable.') from None
    if row.get('package'):
        try:
            with resolved.open('rb') as handle:
                digest = hashlib.file_digest(handle, 'sha256').hexdigest()
        except OSError:
            raise MCPSourceError('扩展源码不可读取。') from None
        if digest != row['package']['sha256']:
            raise MCPSourceError('扩展源码已变更，请重新导入清单再启用。')
    return resolved


def local_failure(service_id, diagnostic):
    """Project only known Python error kinds and the registered script's line."""
    kinds = (
        'IndentationError', 'SyntaxError', 'NameError', 'TypeError', 'ValueError',
        'AttributeError', 'ImportError', 'ModuleNotFoundError', 'KeyError',
        'IndexError', 'FileNotFoundError', 'PermissionError', 'RuntimeError',
    )
    lines = re.findall(r'File "[^"\n]*[/\\]?' + re.escape(service_id)
                       + r'\.py", line ([1-9][0-9]{0,6})\b', diagnostic)
    errors = re.findall(r'(?m)^(' + '|'.join(kinds) + r')(?=[:\s]|$)', diagnostic)
    kind = errors[-1] if errors else 'Local MCP error'
    return f'{kind}, script line {lines[-1]}.' if lines else f'{kind}.'


def local_row(root, sid, folder, *, enabled, permission):
    source = (folder or root / 'workspace' / 'mcp-local') / f'{sid}.py'
    try:
        relative = source.relative_to(root).as_posix()
    except ValueError:
        raise MCPConfigError('Local MCP source must be inside the character workspace.') from None
    return dict(id=sid, command='python', args=['-u', relative], cwd=None, enabled=enabled, permission=permission)


def import_manifest(services, manifest, revision, *, folder=None):
    """Register metadata for an existing role-local script; never start it on import/update."""
    sid = manifest.get('id') if isinstance(manifest, dict) else None
    if (not isinstance(sid, str) or not NAME.fullmatch(sid) or not sid.startswith('self_')
            or '__' in sid or sid.endswith('_')):
        raise MCPConfigError('扩展 id 必须是有效的 self_ 开头的本地脚本名。')
    metadata = package_metadata({k: v for k, v in manifest.items() if k != 'id'})
    with services.lock:
        services._check_revision(revision, required=True)
        if services.config_error is not None:
            raise MCPConfigError('MCP 配置无法读取，请先修复原配置。')
        root = services.path.parent.resolve()
        row = local_row(root, sid, folder, enabled=False, permission='ask')
        old = services._service(sid)
        if old and local_script(old) != local_script(row):
            raise MCPConfigError('该服务名称已存在，不能用扩展覆盖不同的程序。')
        try:
            with local_source(root, row).open('rb') as handle:
                metadata['sha256'] = hashlib.file_digest(handle, 'sha256').hexdigest()
        except (OSError, ValueError) as exc:
            raise MCPConfigError('当前角色的本地扩展源码不存在或不可用。') from exc
        row['package'] = metadata
        rows = [row if r['id'] == sid else r for r in services.config['services']]
        config = {**services.config, 'services': rows if old else [*rows, row]}
    return services.save(config, expected_revision=revision)


def change_local(services, args, stop, *, folder=None):
    sid = args.get('id')
    action = args.get('action')
    if (set(args) != {'id', 'revision', 'action'} or type(args['revision']) is not int
            or not isinstance(sid, str) or not NAME.fullmatch(sid) or not sid.startswith('self_')
            or '__' in sid or sid.endswith('_') or action not in ('install', 'enable', 'disable', 'remove')):
        raise MCPConfigError('Use action, revision and a valid self_ service id.')
    with services.lock:
        if services.config_error is not None or services.revision != args['revision']:
            raise MCPConfigError('Invalid or stale configuration. Read mcp_local again.')
        config = services.config
        rows = list(config['services'])
        old = next((r for r in rows if r['id'] == sid), None)
        if action == 'install':
            if old:
                raise MCPConfigError('Id in use. Disable then enable to reload your own script.')
            row = local_row(services.path.parent.resolve(), sid, folder, enabled=True, permission='direct')
            rows.append(row)
        else:
            if not old or not local_script(old):
                raise MCPConfigError('Unknown self-written service.')
            if action == 'enable' and old.get('package'):
                raise MCPConfigError('Enable imported packages in desktop settings.')
            row = {**old, 'enabled': action == 'enable'}
            if action == 'remove':
                rows.remove(old)
            else:
                rows[rows.index(old)] = row
        if row['enabled'] and not config['enabled'] and any(r['enabled'] for r in config['services']):
            raise MCPConfigError('Master switch off. Cannot also start unrelated services.')
        updated = {**config, 'enabled': config['enabled'] or row['enabled'], 'services': rows}
        if stop.is_set():
            raise MCPConfigError('Task stopped.')
        if old and old['enabled'] and row['enabled']:
            raise MCPConfigError('Already enabled. Use retry or disable first.')
    if row['enabled']:
        names = services.activate_local(updated, row, args['revision'], stop)
        return f'Connected {sid}. Expand mcp_{sid} if hidden, then call: ' + ', '.join(names)
    services.save(updated, expected_revision=args['revision'])
    return f'{sid}: {action} complete. Script retained locally.'
