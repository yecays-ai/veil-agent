"""Text projection of diagnostic facts for the clipboard and offline CLI."""
import json
import os
import platform
import re
import time
from datetime import datetime
from itertools import islice
from pathlib import Path

from veil.brain.content_safety import redact_text
from veil.system.ledger_recovery import reverse_lines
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
    for title, rows in (
        ('模块状态', [_module_line(item) for item in data.get('modules') or []]),
        ('配置检查', [' · '.join(str(item[key]) for key in ('title', 'detail') if item.get(key))
                     for item in data.get('config') or []]),
        (f'最近 {hours} 小时的异常与拒绝', [_issue_line(item) for item in issues]),
    ):
        if rows or title.endswith('异常与拒绝'):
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
            lines = reverse_lines(handle, tail_bytes=tail_bytes, deadline=deadline) if limit else handle
            for raw in lines:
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
CHECKPOINT = 'investigation-checkpoint.json'
CONSOLIDATION_STATE = 'cognitive-consolidation-state.json'


def provider_path(root, role):
    return _role_dir(root, role) / PROVIDER_LOG


def service_error_path(root):
    return Path(root) / 'web_service_error.txt'


def tool_evidence(base, rows, *, checkpoints=True):
    """One outcome per ledger call; an old checkpoint can fill a missing receipt, not override it."""
    from veil.core.facts import ToolHistory, tool_call_outcome, tool_fact_status

    def identity(row):
        key = row.get('request_id'), row.get('call_id'), recorded_tool_name(row)
        return key if all(isinstance(v, str) and v for v in key) else None

    seen = set()
    history = ToolHistory(rows)
    for positions in history.calls.values():
        by_tool = {}
        for pos in positions:
            raw = history.rows[pos]
            by_tool.setdefault(recorded_tool_name(raw), []).append(raw)
        # A provider can repeat a call id within a step. Do not let a different tool's
        # terminal receipt overwrite an unconfirmed action in the diagnostic view.
        for records in by_tool.values():
            row, orphaned = tool_call_outcome(records)
            if not row:
                continue
            if checkpoints and (key := identity(row)):
                seen.add(key)
            yield {**row, 'diagnostic_status': tool_fact_status(row, orphaned=orphaned), 'checkpoint_only': False}
    if not checkpoints:
        return
    saved = _json(base / CHECKPOINT, {})
    if not isinstance(saved, dict) or not isinstance(saved.get('evidence'), list):
        return
    for row in saved['evidence']:
        if not isinstance(row, dict) or row.get('read_only') is True or tool_fact_status(row) != 'unconfirmed':
            continue
        if key := identity(row):
            if key in seen:
                continue
            seen.add(key)
        yield {**row, 'diagnostic_status': 'unconfirmed', 'checkpoint_only': True}


def project_wakes(base, rows):
    from veil.core.facts import ToolHistory, project_activity_rows
    return project_activity_rows(rows, lambda: read_observations(base / 'chat.jsonl')[0],
                                 lambda: ToolHistory(read_observations(base / TOOLS_LOG)[0]))


def trace(root, role, request_id='', run_id='', call_id=''):
    request_id, run_id, call_id = _text(request_id), _text(run_id), _text(call_id)
    if not (request_id or run_id or call_id):
        return None
    base = _role_dir(root, role)
    tools = _rows(base / TOOLS_LOG, TAIL_ROWS)
    contexts = _rows(base / CONTEXT_LOG, 400)
    failures = _rows(base / PROVIDER_LOG, 400)

    evidence = list(tool_evidence(base, tools))
    checkpoint = [row for row in evidence if row['checkpoint_only']]
    conflict = False
    if call_id:
        owners = {(_text(row.get('request_id')), _text(row.get('autonomy_run_id')))
                  for row in evidence if row.get('call_id') == call_id
                  and (not request_id or row.get('request_id') == request_id)
                  and (not run_id or not row.get('autonomy_run_id') or row['autonomy_run_id'] == run_id)}
        if len(owners) == 1:
            request_id, recorded_run = owners.pop()
            run_id = run_id or recorded_run
        else:
            conflict = True

    from veil.system import request_snapshots
    selected_request = request_id
    ids = dict.fromkeys(_text(row['request_id']) for row in (*evidence, *contexts, *failures)
                        if run_id and row.get('request_id') and (row.get('autonomy_run_id') or row.get('run_id')) == run_id)
    steps = []
    if not conflict:
        if request_id:
            bundle = request_snapshots.for_request(root, role, request_id, include_unsent=True)
            steps = (bundle or {}).get('steps', [])
        elif run_id:
            steps = list(request_snapshots.trace_steps(root, role, ids, run_id=run_id))
        if run_id:
            ids.update((row['request_id'], None) for row in steps if row.get('autonomy_run_id') == run_id)
    if request_id:
        conflict = conflict or bool(run_id and request_id not in ids)
        ids = {request_id: None}
    if conflict:
        ids.clear()
    request_ids = list(ids)
    if not request_id and request_ids:
        request_id = request_ids[-1]

    wake = next((row for row in _rows(base / AUTONOMY_LOG, 200) if _text(row.get('started_at')) == run_id), None) if run_id else None
    if wake is not None:
        wake = next(project_wakes(base, (wake,)))
    chain = {'request_id': request_id, 'request_ids': request_ids, 'run_id': run_id,
             'call_id': call_id, 'confirmed': False, 'note': '',
             'messages': [], 'context': [], 'recall': None, 'tools': [],
             'model_calls': [], 'provider_failures': [], 'snapshots': [], 'autonomy': None}

    if conflict:
        return {**chain, 'request_id': '', 'note': '当前可读记录中无法唯一确认这些标识的关联。'}

    def matches(row):
        row_run = _text(row.get('autonomy_run_id') or row.get('run_id'))
        if selected_request and _text(row.get('request_id')) != selected_request:
            return False
        if run_id and row_run:
            return row_run == run_id
        return _text(row.get('request_id')) in ids

    for row in failures:
        if matches(row):
            keys = ('request_id', 'run_id', 'model', 'kind', 'type', 'status', 'input_context_limit')
            chain['provider_failures'].append({**{key: redact_text(row[key]) if isinstance(row[key], str)
                                                 else row[key] for key in keys if isinstance(row.get(key), (str, int, bool))},
                                               'time': _time_text(row.get('time')),
                                               'detail': redact_text(row.get('detail'))[:400]})

    fields = ('step', 'kind', 'model', 'created_at', 'estimated_tokens', 'request_structure_bytes',
              'cache_prefix_bytes', 'cache_prefix_sha256', 'tool_schema_sha256', 'module_chars', 'complete')
    chain['snapshots'] = [{**{key: row.get(key) for key in fields}, 'request_id': row.get('request_id'),
                           'blocks': len(row.get('blocks') or [])}
                          for row in steps if matches(row)][:8]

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
        entry = {key: row[key] for key in context_keys if key in row}
        entry['trim_note'] = redact_text(row.get('trim_note'))
        chain['context'].append(entry)
        if row.get('kind') in ('tool_step_context', 'chat', 'autonomy', 'glance', 'qq', 'codex'):
            chain['model_calls'].append(entry)
    if ids:
        cost_rows = _rows(base.parent / 'costs.jsonl', 400)
        # Budget ownership comes from reserve; dispatch/settle only carry its id.
        # Like LedgerTotals, the latest reservation for an id is authoritative.
        reserves = {row['id']: row for row in cost_rows
                    if row.get('type') == 'reserve' and isinstance(row.get('id'), str)}
        costs = [{'type': row['type'], 'amount': row.get('amount'),
                  'category': reserves[row['id']].get('category'), 'model': reserves[row['id']].get('model')}
                 for row in cost_rows if isinstance(row.get('id'), str)
                 and row['id'] in ids and reserves.get(row['id'], {}).get('character') == role
                 and row.get('type') in ('reserve', 'dispatch', 'settle')]
        if costs:
            chain['costs'] = costs
        keep = ('candidate_ids', 'ombre', 'hidden', 'judge', 'dropped', 'injected', 'budget_dropped', 'failure',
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
        chain['tools'] = [tool_row(row) for row in tools if matches(row) and (not call_id or row.get('call_id') == call_id)]
    else:
        chain['tools'] = [tool_row(row) for row in tools if _text(row.get('call_id')) == call_id]
    for row in checkpoint:
        if (not call_id or row.get('call_id') == call_id) and (matches(row) if ids or run_id else call_id):
            chain['tools'].append({'time': _time_text(row.get('time')), 'tool': recorded_tool_name(row),
                                   'call_id': row.get('call_id'), 'source': 'checkpoint', 'state': '结果未确认'})
    if run_id.startswith('glance:'):
        from veil.brain.recent_experiences import last_glance
        glance = last_glance(base)
        if glance and 'glance:' + glance['started_at'] == run_id:
            chain['glance'] = {key: glance.get(key) for key in ('started_at', 'finished_at', 'result')}
            if glance.get('result') == '失败':
                chain['glance']['result_reason'] = redact_text(glance.get('result_reason'))
    if run_id:
        dream = next((row for row in reversed(_rows(base / 'cognitive-consolidation-runs.jsonl', 200))
                      if row.get('run_id') == run_id), None)
        if dream is None:
            state = _json(base / CONSOLIDATION_STATE, {})
            if isinstance(state, dict) and state.get('last_run_id') == run_id:
                dream = {'run_id': run_id, 'finished_at': state.get('last_run_at'),
                         'status': state.get('last_status'), 'reason': state.get('last_reason')}
        if dream is not None:
            chain['dream'] = {key: redact_text(dream.get(key)) for key in
                              ('run_id', 'started_at', 'finished_at', 'status', 'reason')}
    chain['confirmed'] = bool(wake or chain.get('glance') or chain.get('dream')
                              or chain['provider_failures'] or chain['snapshots']
                              or (ids and any(chain.get(key) for key in
                                              ('messages', 'context', 'recall', 'tools', 'costs'))))
    if not chain['confirmed']:
        chain['note'] = '当前可读的记录窗口内没有能确认关联的证据，不能据此判断是否执行。'
    elif call_id and len({row['tool'] for row in chain['tools'] if row.get('tool')}) > 1:
        chain['note'] = '同一调用标识对应多个工具，不能确认唯一的调用结果，请分别核对原始回执。'
    elif run_id.startswith('glance:') and 'glance' not in chain:
        chain['note'] = '该次瞄一眼的结果不在当前记录窗口，只显示仍可关联的请求或工具证据。'
    if run_id and not selected_request:
        chain['snapshot_note'] = (f'在最近 {request_snapshots.TRACE_SCAN_LIMIT} 个角色快照文件中最多显示该活动最近 8 步，'
                                  '不代表完整历史。')
    if wake is not None:
        keys = ('started_at', 'finished_at', 'decision', 'reason', 'result', 'result_reason',
                'current_focus', 'next_step', 'cost_cny')
        redacted = ('decision', 'reason', 'result_reason', 'current_focus', 'next_step')
        chain['autonomy'] = {key: redact_text(wake.get(key)) if key in redacted else wake.get(key)
                             for key in keys}
    return chain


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


def service_info(root, role, hub=None, *, details=True):
    from veil.paths import PROJECT_ROOT
    head, branch, remote = _git_info(PROJECT_ROOT)
    news = {'commit': head, 'branch': branch, 'remote_commit': remote,
            'python': platform.python_version(),
            'platform': f'{platform.system()} {platform.release()} {platform.machine()}',
            'cpu_count': os.cpu_count() or 0, 'memory': _memory_bytes(),
            'character': role}
    if details:
        news['data_bytes'], news['data_bytes_complete'] = _dir_size(root)
        news['error_file'] = redact_text(_guard(lambda: service_error_path(root).read_text(encoding='utf-8').strip()[:400]) or '')
        news['traceback'] = redact_text(_guard(lambda: (Path(root) / 'web_service_traceback.txt').read_text(encoding='utf-8').strip()[-600:]) or '')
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
