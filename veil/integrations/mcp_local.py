"""Local self-written stdio service lifecycle on the existing MCP connection layer."""
from pathlib import Path
import os
import re
import shutil
import sys

from veil.paths import PROJECT_ROOT as ROOT


NAME = re.compile(r'^[a-z][a-z0-9_]{0,31}$')


class MCPConfigError(ValueError):
    pass


BUILTIN_ADAPTERS = {'xiaohongshu', 'qq'}
CHROME_BRIDGE_SERVICE = 'chrome_bridge'
CHROME_BRIDGE_PORT = 18787
MANAGED_SERVICES = ('nowhere', CHROME_BRIDGE_SERVICE, 'github')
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
    """Seed the two native MCP services; any role with its web setting on gets them enabled."""
    web = getattr(cfg, 'web', None) or {}
    enabled = web.get('enabled') is True
    services = []
    desktop = getattr(cfg, 'windows_interaction', None) or {}
    if sys.platform == 'win32' and desktop.get('enabled') is True:
        local_app_data = Path(os.environ.get('LOCALAPPDATA') or Path.home() / 'AppData' / 'Local')
        entry = local_app_data.resolve() / 'VEIL' / 'chrome-bridge' / 'dist' / 'index.js'
        node = shutil.which('node.exe')
        services.append({
            'id': CHROME_BRIDGE_SERVICE, 'managed': CHROME_BRIDGE_SERVICE,
            'command': str(Path(node).resolve()) if node else 'node.exe',
            'args': [str(entry), '--port', str(CHROME_BRIDGE_PORT)],
            'cwd': None, 'enabled': enabled, 'permission': 'ask',
        })
    command, args = _github_command()
    if command:
        services.append({
            'id': 'github', 'managed': 'github', 'command': command, 'args': args,
            'cwd': None, 'enabled': enabled, 'permission': 'ask',
        })
    return services


def _instance_env(cfg):
    from dotenv import dotenv_values
    from veil.core.runtime_env import env_file
    try:
        return dotenv_values(env_file(cfg), interpolate=False, encoding='utf-8-sig')
    except OSError:
        return {}


def _env_value(cfg, names):
    values = _instance_env(cfg)
    for name in names:
        value = values.get(name) or os.environ.get(name)
        if value and str(value).strip():
            return str(value).strip()
    return ''


def github_environment(cfg=None):
    """Standard GitHub MCP secret from the instance .env; never written to mcp-services.json."""
    token = _env_value(cfg, ('GITHUB_PERSONAL_ACCESS_TOKEN', 'GH_TOKEN', 'GITHUB_TOKEN'))
    return {'GITHUB_PERSONAL_ACCESS_TOKEN': token} if token else {}


def chrome_bridge_environment(cfg=None):
    """A dedicated local pairing, never inherited from another MCP client's environment."""
    values = _instance_env(cfg)
    extension_id = (values.get('CHROME_BRIDGE_EXTENSION_ID') or '').strip()
    token = (values.get('CHROME_BRIDGE_TOKEN') or '').strip()
    if not (re.fullmatch(r'[a-p]{32}', extension_id) and token):
        return {}
    return {'CHROME_BRIDGE_EXTENSION_ID': extension_id, 'CHROME_BRIDGE_TOKEN': token}


def validate_service(raw):
    if isinstance(raw, dict) and raw.get('builtin') is True:
        service_id = raw.get('id')
        adapter_id = raw.get('adapter', service_id)
        if (not isinstance(service_id, str) or not NAME.fullmatch(service_id)
                or '__' in service_id or service_id.endswith('_')
                or not isinstance(adapter_id, str) or adapter_id not in BUILTIN_ADAPTERS
                or type(raw.get('enabled')) is not bool):
            raise MCPConfigError('内置 MCP 服务配置无效。')
        return {'id': service_id, 'adapter': adapter_id, 'builtin': True, 'enabled': raw['enabled'],
                'permission': 'direct', 'command': '', 'args': [], 'cwd': None}
    if not isinstance(raw, dict) or not NAME.fullmatch(str(raw.get('id', ''))) or '__' in raw.get('id', '') or raw['id'].endswith('_'):
        raise MCPConfigError('服务 ID 只能使用小写字母、数字和下划线，并以字母开头。')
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
    if managed == 'nowhere' and raw.get('enabled', True) and not direct_grant:
        raise MCPConfigError('启用乌有乡直接调用前，必须由用户明确授权。')
    if not isinstance(raw.get('enabled', True), bool):
        raise MCPConfigError('服务开关无效。')
    result = {'id': raw['id'], 'command': command.strip(), 'args': args, 'cwd': cwd,
              'enabled': raw.get('enabled', True), 'permission': permission}
    if managed:
        result['managed'] = managed
        result['direct_grant'] = direct_grant
    return result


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
        raise ValueError('Invalid local MCP source path.')
    source = root / relative
    try:
        resolved = source.resolve(strict=True)
        if (not resolved.is_relative_to(root)
                or resolved.relative_to(root).as_posix().casefold() != relative.casefold()
                or not resolved.is_file()):
            raise ValueError('Local MCP source must be a regular file in its recorded folder.')
    except (OSError, RuntimeError):
        raise ValueError('Local MCP source is unavailable.') from None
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
            root = services.path.parent.resolve()
            source = (folder or root / 'workspace' / 'mcp-local') / f'{sid}.py'
            relative = source.relative_to(root).as_posix()
            row = dict(id=sid, command='python', args=['-u', relative], cwd=None,
                       enabled=True, permission='direct')
            rows.append(row)
        else:
            if not old or not local_script(old):
                raise MCPConfigError('Unknown self-written service.')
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
