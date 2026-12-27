"""Text projection of diagnostic facts for the clipboard and offline CLI."""
from datetime import datetime
from itertools import islice
import json
import os
from pathlib import Path
import platform
import re
import time

from veil.brain.content_safety import redact_text
from veil.core.facts import UNCONFIRMED_STATES
from veil.tools.recorded_tools import recorded_tool_name

TAIL_ROWS = 4000
ID_PATTERN = re.compile(r'[A-Za-z0-9_:.+\-]{1,120}\Z')


def _text(value):
    return str(value) if value is not None else ''


def _gb(value):
    try:
        number = float(value or 0)
    except (TypeError, ValueError):
        return '?'
    return f'{number / 1024 ** 3:.2f} GB'


def _duration(seconds):
    try:
        seconds = int(seconds or 0)
    except (TypeError, ValueError):
        return '?'
    hours, rest = divmod(seconds, 3600)
    return f'{hours} 小时 {rest // 60} 分' if hours else f'{rest // 60} 分'


def _report_header(service, now, *, online):
    memory = service.get('memory') or {}
    mem = (f"{memory.get('percent')}%（可用 {_gb(memory.get('free'))} / 共 {_gb(memory.get('total'))}）"
           if memory.get('percent') is not None else '未知')
    uptime = service.get('uptime_seconds')
    state = '离线读取，实时状态未知'
    if online:
        state = '已停止' if service.get('stopped') else '运行中' if service.get('ready') else '启动中'
    lines = [
        'VEIL 诊断报告',
        f"时间：{now.isoformat(timespec='seconds')}",
        f"角色：{service.get('character') or service.get('role') or '?'}"
        f"　｜　代码：{service.get('commit') or '未知'}（{service.get('branch') or '?'}）"
        f"　｜　远端（上次已知）：{service.get('remote_commit') or '未知'}",
        f"服务：{state}" + (f"　｜　已运行 {_duration(uptime)}" if uptime else '')
        + (f"　｜　启动 {service['started_at']}" if service.get('started_at') else ''),
        f"系统：{service.get('platform') or '?'}　｜　{service.get('cpu_count') or '?'} 核　｜　内存 {mem}"
        f"　｜　Python {service.get('python') or '?'}",
        f"数据：{_gb(service.get('data_bytes'))}"
        + ('（至少；只统计到扫描上限）' if service.get('data_bytes_complete') is False else '')
        + f"　｜　模型：{service.get('model') or '未配置'}",
        f"上一次崩溃：{(service.get('error_file') or '无记录')[:300]}",
    ]
    if service.get('traceback'):
        lines.append('崩溃栈尾：' + service['traceback'][-1200:])
    return '\n'.join(lines)


def _module_line(module):
    parts = [module.get('name', '?'), module.get('state_label', '')]
    if module.get('last_ok_at'):
        parts.append('正常 ' + module['last_ok_at'].replace('T', ' ')[:19])
    if module.get('last_fail_at'):
        parts.append('失败 ' + module['last_fail_at'].replace('T', ' ')[:19])
    if module.get('upstream_issues'):
        parts.append('上游异常：' + '、'.join(module['upstream_issues']))
    elif module.get('depends_on_labels'):
        parts.append('依赖：' + '、'.join(module['depends_on_labels']))
    if module.get('reason'):
        parts.append(_text(module['reason'])[:120])
    parts.append('依据：' + _text(module.get('evidence'))[:80])
    return '  ｜  '.join(part for part in parts if part)


def _issue_line(issue):
    when = _text(issue.get('time')).replace('T', ' ')[:19]
    if not when:
        observed = _text(issue.get('observed_at')).replace('T', ' ')[:19]
        when = ('时间未知 · 本次运行内 ' + observed[11:] + ' 看到') if observed else '时间未知'
    badge = ('未确认关联' if not issue.get('confirmed')
             else '已恢复' if issue.get('recovery') == 'confirmed' else '恢复未知')
    ids = ' '.join(f'{key}={issue[key]}' for key in ('request_id', 'run_id', 'call_id') if issue.get(key))
    line = f"[{when}] {issue.get('module_label')} · {issue.get('title')} · {badge}"
    if ids:
        line += ' · ' + ids
    detail = ' '.join(_text(issue.get('detail')).split())
    return line + (f'\n      {detail[:300]}' if detail else '')


def format_report(data, now, *, online, hours, issue_id):
    issues = data.get('issues') or []
    if issue_id:
        issue = next((row for row in issues if row.get('id') == issue_id), None)
        return redact_text('问题详情\n' + _issue_line(issue)) if issue else ''

    blocks = [_report_header(data['service'], now, online=online)]
    if not online and data.get('snapshot_at'):
        blocks.append(f"（版本与配置来自最后一次在线快照：{data['snapshot_at']}；模块与问题按本地记录重算）")

    for title, rows in (
        ('模块状态', [_module_line(item) for item in data.get('modules') or []]),
        ('配置检查', [' · '.join(str(item[key]) for key in ('title', 'detail', 'evidence', 'hint') if item.get(key))
                     for item in data.get('config') or []]),
        (f'最近 {hours} 小时的异常与拒绝', [_issue_line(item) for item in issues]),
    ):
        blocks.extend(['', f'【{title}】', *(rows or ['无记录'])])
    return redact_text('\n'.join(blocks))


def _parse_time(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return datetime.fromtimestamp(value).astimezone()
        except (OSError, OverflowError, ValueError):
            return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.astimezone()


def _now():
    return datetime.now().astimezone()


def read_observations(path, limit=None, predicate=None, deadline=None, *, tail_bytes=None, strict=False):
    """Read dated observations forward or recent ones backward; distinguish I/O failure from absence."""
    rows = []
    try:
        with Path(path).open('rb') as handle:
            def tail_lines():
                pos = handle.seek(0, os.SEEK_END)
                floor = max(0, pos - tail_bytes) if tail_bytes is not None else 0
                remainder = []
                while pos > floor:
                    if deadline is not None and time.monotonic() >= deadline:
                        raise TimeoutError
                    size = min(pos - floor, 64 * 1024)
                    pos -= size
                    handle.seek(pos)
                    head, *lines = handle.read(size).split(b'\n')
                    if lines:
                        yield lines.pop() + b''.join(reversed(remainder))
                        yield from reversed(lines)
                        remainder.clear()
                    remainder.append(head)
                if not floor:
                    yield b''.join(reversed(remainder))

            for raw in (tail_lines() if limit else handle):
                if deadline is not None and time.monotonic() >= deadline:
                    raise TimeoutError
                try:
                    row = json.loads(raw.decode('utf-8'))
                    if strict and not isinstance(row, dict):
                        return [], True
                except (ValueError, UnicodeError):
                    if strict and raw.strip():
                        return [], True
                    continue
                if isinstance(row, dict) and (predicate is None or predicate(row)):
                    rows.append(row)
                    if limit and len(rows) == limit:
                        break
    except FileNotFoundError:
        return [], False
    except OSError:
        return (rows[::-1] if limit else rows), True
    return (rows[::-1] if limit else rows), False


def _rows(path, limit=TAIL_ROWS):
    rows, failed = read_observations(path, limit=limit, tail_bytes=8 * 1024 * 1024)
    return [] if failed else rows


def _json(path, default=None):
    try:
        with Path(path).open(encoding='utf-8') as handle:
            value = json.load(handle)
    except (OSError, ValueError, UnicodeError):
        return default
    return value if isinstance(value, (dict, list)) else default


def _guard(function):
    """Never let a reader raise into the page, the ledger or the report."""
    try:
        return function()
    except Exception:
        return None


def valid_id(value):
    return bool(ID_PATTERN.match(_text(value)))


def _time_text(value):
    parsed = _parse_time(value)
    return parsed.isoformat(timespec='seconds') if parsed else ''


def _role_dir(root, role):
    return Path(root) / str(role)


TOOLS_LOG = 'tools.jsonl'
CONTEXT_LOG = 'context-log.jsonl'
PROVIDER_LOG = 'provider-errors.jsonl'
AUTONOMY_LOG = 'autonomy.jsonl'
MEMORY_DIAGNOSTICS = 'memory/_agent/diagnostics.jsonl'
EXPERIENCE_LOG = 'experience-memory.jsonl'
CHECKPOINT = 'investigation-checkpoint.json'
RUNTIME_STATUS = 'runtime-status.json'
CONSOLIDATION_STATE = 'cognitive-consolidation-state.json'


def provider_path(root, role):
    return _role_dir(root, role) / PROVIDER_LOG


def service_error_path(root):
    return Path(root) / 'web_service_error.txt'


# --------------------------------------------------------------- denials

def _state_files(root, role, tool_rows, *, include_unconfirmed=True):
    base = _role_dir(root, role)
    runtime = _json(base / RUNTIME_STATUS, {}) or {}
    if not include_unconfirmed:
        return runtime, []
    checkpoint = _json(base / CHECKPOINT, {})
    evidence = checkpoint.get('evidence') if isinstance(checkpoint, dict) else None
    unconfirmed = [item for item in evidence or []
                   if isinstance(item, dict) and item.get('read_only') is not True
                   and item.get('state') in UNCONFIRMED_STATES]
    if unconfirmed:
        from veil.tools.tool_facts import tool_fact_rows

        terminal = {(row.get('request_id'), row.get('call_id')): (recorded_tool_name(row), row['state'])
                    for row, orphaned in tool_fact_rows(tool_rows)
                    if not orphaned and row.get('request_id') and row.get('call_id')}
        unconfirmed = [item for item in unconfirmed
                       if (fact := terminal.get((item.get('request_id'), item.get('call_id')))) is None
                       or not fact[0] or fact[0] != recorded_tool_name(item) or fact[1] not in (
                           '成功', '被拒绝', '已核实执行', '已核实未执行')]
    return runtime, unconfirmed


def trace(root, role, request_id='', run_id='', call_id=''):
    request_id, run_id, call_id = _text(request_id), _text(run_id), _text(call_id)
    if not (request_id or run_id or call_id):
        return None
    base = _role_dir(root, role)
    tools = _rows(base / TOOLS_LOG, TAIL_ROWS)
    contexts = _rows(base / CONTEXT_LOG, 400)

    if call_id:
        matched = next((row for row in reversed(tools) if _text(row.get('call_id')) == call_id), None)
        if matched:
            request_id = request_id or _text(matched.get('request_id'))
            run_id = run_id or _text(matched.get('autonomy_run_id'))

    ids = dict.fromkeys([request_id] if request_id and not run_id else [])
    if run_id:
        for row in (*tools, *contexts):
            if _text(row.get('autonomy_run_id')) == run_id:
                rid = _text(row.get('request_id'))
                if rid:
                    ids[rid] = None
    conflict = bool(request_id and run_id and request_id not in ids)
    if conflict:
        ids.clear()
    request_ids = list(ids)
    if not request_id and request_ids:
        request_id = request_ids[-1]

    wake = next((row for row in _rows(base / AUTONOMY_LOG, 200) if _text(row.get('started_at')) == run_id), None) if run_id else None
    chain = {'request_id': request_id, 'request_ids': request_ids, 'run_id': run_id,
             'call_id': call_id, 'confirmed': False, 'note': '',
             'messages': [], 'context': [], 'recall': None, 'tools': [],
             'model_calls': [], 'autonomy': None}

    if conflict:
        return {**chain, 'request_id': '', 'note': '请求与这次自主活动没有可确认的关联。'}

    def matches(row):
        if ids:
            return _text(row.get('request_id')) in ids
        return bool(run_id) and _text(row.get('autonomy_run_id')) == run_id

    if ids:
        chats = _rows(base / 'chat.jsonl', 2000)
        chain['messages'] = [{'time': _time_text(row.get('time')), 'user': row.get('role') == 'user',
                              'chars': len(_text(row.get('content'))), 'message_id': row.get('message_id') or ''}
                             for row in chats if _text(row.get('request_id')) in ids]
    context_keys = ('time', 'kind', 'step', 'sent', 'usage_status', 'latency_seconds', 'finish_reason',
                    'estimated_input_tokens', 'actual_input_tokens', 'completion_tokens', 'cached_tokens',
                    'history_rounds', 'context_modules', 'p7_experience_hints', 'empty_memory_notices_omitted')
    for row in contexts:
        if not matches(row):
            continue
        entry = {key: row.get(key) for key in context_keys}
        entry['trim_note'] = redact_text(row.get('trim_note'))
        chain['context'].append(entry)
        if row.get('kind') in ('tool_step_context', 'chat', 'autonomy', 'glance', 'qq', 'codex'):
            chain['model_calls'].append(entry)
    if ids:
        costs = [{key: row.get(key) for key in ('type', 'category', 'amount', 'model')}
                 for row in _rows(base.parent / 'costs.jsonl', 400)
                 if _text(row.get('request_id') or row.get('id')) in ids]
        if costs:
            chain['costs'] = costs
        keep = ('ombre', 'hidden', 'judge', 'dropped', 'injected', 'budget_dropped', 'failure',
                'query_chars', 'retrieval', 'degraded', 'relationship_base', 'budget', 'association',
                'opening', 'relevant_recall', 'vector', 'items', 'final_trim', 'reused', 'retrieval_mode')
        for row in _rows(base / 'recall-diagnostics.jsonl', 400):
            if _text(row.get('request_id')) in ids:
                chain['recall'] = {key: row.get(key) for key in keep if key in row}
                break

    def tool_row(row):
        return {'time': _time_text(row.get('time')), 'tool': recorded_tool_name(row), 'state': row.get('state'),
                'call_id': row.get('call_id') or '', 'detail': redact_text(row.get('detail'))[:400],
                'arguments_hash': row.get('arguments_hash') or '',
                'result_hash': row.get('result_hash') or ''}

    if ids or run_id:
        chain['tools'] = [tool_row(row) for row in tools if matches(row)]
    else:
        chain['tools'] = [tool_row(row) for row in tools if _text(row.get('call_id')) == call_id]
    chain['confirmed'] = bool(wake or (ids and any(
        chain.get(key) for key in ('messages', 'context', 'recall', 'tools', 'costs'))))
    if not chain['confirmed']:
        chain['note'] = '未找到能确认关联的记录。'
    if wake is not None:
        keys = ('started_at', 'finished_at', 'decision', 'reason', 'result', 'result_reason',
                'current_focus', 'next_step', 'cost_cny')
        redacted = ('decision', 'reason', 'result_reason', 'current_focus', 'next_step')
        chain['autonomy'] = {key: redact_text(wake.get(key)) if key in redacted else wake.get(key)
                             for key in keys}
    return chain


# -------------------------------------------------------------- overview

def _git_info(project_root):
    """Read (commit, branch, origin/main) from a regular repo or git worktree."""
    git_dir = Path(project_root) / '.git'
    if git_dir.is_file():
        text = _guard(lambda: git_dir.read_text(encoding='utf-8').strip()) or ''
        git_dir = (git_dir.parent / text.split(':', 1)[1].strip()).resolve() if text.startswith('gitdir:') else git_dir
    common_rel = _guard(lambda: (git_dir / 'commondir').read_text(encoding='utf-8').strip()) or ''
    common_dir = (git_dir / common_rel).resolve() if common_rel else git_dir
    head = _guard(lambda: (git_dir / 'HEAD').read_text(encoding='utf-8').strip()) or ''
    if not head:
        return '', '', ''

    def read_ref(ref):
        for base in (git_dir, common_dir):
            val = _guard(lambda b=base: (b / ref).read_text(encoding='utf-8').strip())
            if val:
                return val[:12]
        packed = _guard(lambda: (common_dir / 'packed-refs').read_text(encoding='utf-8').splitlines()) or ()
        return next((line.split(' ', 1)[0][:12] for line in packed if line.endswith(' ' + ref)), '')

    branch = head.split('refs/heads/', 1)[1] if 'refs/heads/' in head else 'detached'
    commit = read_ref(head.split(' ', 1)[1].strip()) if head.startswith('ref:') else head[:12]
    return commit, branch, read_ref('refs/remotes/origin/main')


def _memory_bytes():
    if os.name == 'nt':
        try:
            import win32api
        except ImportError:
            return {}
        status = _guard(win32api.GlobalMemoryStatusEx)
        if status:
            return {'total': status['TotalPhys'], 'free': status['AvailPhys'], 'percent': status['MemoryLoad']}
        return {}
    load = _guard(lambda: os.getloadavg()[0])
    return {'load1': round(load, 2)} if load is not None else {}


_DIR_CACHE = {}


def _dir_size(root, limit=4000):
    """Bound the walk and mark a capped total as a lower bound."""
    key = str(root)
    cached = _DIR_CACHE.get(key)
    if cached and time.monotonic() - cached[0] < 300:
        return cached[1]
    files = (Path(base) / name for base, _, names in os.walk(root) for name in names)
    sizes = (stat.st_size for path in files if (stat := _guard(path.stat)) is not None)
    sample = list(islice(sizes, limit))
    result = sum(sample), len(sample) < limit
    _DIR_CACHE[key] = time.monotonic(), result
    return result


def service_info(root, role, hub=None):
    from veil.paths import PROJECT_ROOT
    head, branch, remote = _git_info(PROJECT_ROOT)
    data_bytes, data_complete = _dir_size(root)
    news = {'commit': head, 'branch': branch, 'remote_commit': remote,
            'python': platform.python_version(),
            'platform': f'{platform.system()} {platform.release()} {platform.machine()}',
            'cpu_count': os.cpu_count() or 0, 'memory': _memory_bytes(),
            'data_bytes': data_bytes, 'data_bytes_complete': data_complete, 'character': role,
            'error_file': redact_text(_guard(lambda: service_error_path(root).read_text(encoding='utf-8').strip()[:400]) or ''),
            'traceback': redact_text(_guard(lambda: (Path(root) / 'web_service_traceback.txt').read_text(encoding='utf-8').strip()[-600:]) or '')}
    if hub is not None:
        started = getattr(hub, 'started_at', None)
        news['started_at'] = _time_text(started)
        news['uptime_seconds'] = int(time.time() - started) if isinstance(started, (int, float)) else None
        news['ready'] = bool(getattr(hub, 'ready', False))
        news['stopped'] = bool(getattr(hub, 'stopped', False))
        cfg = getattr(getattr(hub, 'chat', None), 'cfg', None)
        provider = getattr(cfg, 'provider', None) if cfg is not None else None
        if isinstance(provider, dict):
            news['model'] = provider.get('label') or provider.get('model') or ''
    return news
