"""Local self-written stdio service lifecycle on the existing MCP connection layer."""
from concurrent.futures import TimeoutError as FutureTimeout
from pathlib import Path
import re
import sys
import time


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


def wait_for_local_worker(worker, timeout, should_stop):
    if not should_stop:
        worker.ready.result(timeout=timeout)
        return
    deadline = time.monotonic() + timeout
    while not worker.ready.done():
        if should_stop():
            raise ValueError('Task stopped.')
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            worker.ready.result(timeout=min(0.2, remaining))
        except FutureTimeout:
            pass
    worker.ready.result(timeout=0)


def change_local(services, args, stop, *, folder=None):
    from veil.integrations.mcp_services import MCPConfigError, NAME, open_stdio_client

    sid = args.get('id')
    action = args.get('action')
    if (set(args) != {'id', 'revision', 'action'} or type(args['revision']) is not int
            or not isinstance(sid, str) or not NAME.fullmatch(sid) or not sid.startswith('self_')
            or '__' in sid or sid.endswith('_') or action not in ('install', 'enable', 'disable', 'remove')):
        raise MCPConfigError('Use action, revision and a valid self_ service id.')
    with services.lock:
        if '_config' in services.errors or services.revision != args['revision']:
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
        if row['enabled']:
            if services.local_blocked(row):
                raise MCPConfigError('Host execution is disabled.')
            if old and old['enabled']:
                raise MCPConfigError('Already enabled. Use retry or disable first.')
            retiring = services.retiring.get(sid)
            if retiring and retiring.thread.is_alive():
                raise MCPConfigError('Old MCP process is still closing. Retry later.')
            services.retiring.pop(sid, None)
            services._validate(updated)
            source = local_source(services.path.parent.resolve(), row)
    if not row['enabled']:
        services.save(updated, expected_revision=args['revision'])
        return f'{sid}: {action} complete. Script retained locally.'
    try:
        worker = open_stdio_client(sid, sys.executable, ['-u', str(source)],
                                   cwd=str(services.path.parent.resolve()), should_stop=stop.is_set)
    except Exception as exc:
        if stop.is_set():
            raise MCPConfigError('Task stopped.') from None
        raise MCPConfigError('Local MCP startup failed: ' + local_failure(sid, str(exc))) from None
    try:
        names = [services._usable_name(row, tool) for tool in worker.tools]
        if not names or not all(names) or len(set(names)) != len(names):
            raise MCPConfigError('No usable tools or invalid/duplicate schema.')
        with services.lock:
            if services.local_blocked(row) or stop.is_set() or not worker.thread.is_alive() or sid in services.retiring:
                raise MCPConfigError('Stopped or service closing. Retry later.')
            # Adopt the tested worker before discovery can start another one.
            services.save(updated, expected_revision=args['revision'])
            services.workers[sid], worker = worker, None
        return f'Connected {sid}. Expand mcp_{sid} if hidden, then call: ' + ', '.join(names)
    finally:
        if worker:
            worker.close()
