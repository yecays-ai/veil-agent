"""Text projection of diagnostic facts for the clipboard and offline CLI."""
from collections import Counter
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
    crash = (service.get('error_file') or '').splitlines()
    lines = [
        'VEIL 诊断报告',
        '=' * 32,
        f"时间：{now.isoformat(timespec='seconds')}",
        # Old offline snapshots only have "role"; keep them readable.
        f"角色：{service.get('character') or service.get('role') or '?'}"
        f"　｜　代码：{service.get('commit') or '未知'}"
        f"（{service.get('branch') or '?'}）",
        f"服务：{state}" + (f"　｜　已运行 {_duration(uptime)}" if uptime else ''),
        f"系统：{service.get('platform') or '?'}　｜　{service.get('cpu_count') or '?'} 核　｜　内存 {mem}",
        f"数据：{_gb(service.get('data_bytes'))}"
        + ('（至少；只统计到扫描上限）' if service.get('data_bytes_complete') is False else '')
        + f"　｜　模型：{service.get('model') or '未配置'}",
        f"上一次崩溃：{crash[0][:160] if crash else '无记录'}",
    ]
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
    service = data['service']
    blocks = [_report_header(service, now, online=online)]
    if not online and data.get('snapshot_at'):
        blocks.append(f"（版本与配置来自最后一次在线快照：{data['snapshot_at']}；模块与问题按本地记录重算）")

    if issue_id:
        issue = next((item for item in data.get('issues') or []
                      if isinstance(item, dict) and item.get('id') == issue_id), None)
        if issue is None:
            return ''
        blocks.append('\n[问题详情]\n  ' + _issue_line(issue))
        denial = issue.get('denial')
        if isinstance(denial, dict):
            blocks.append(f"  分类：{_text(denial.get('label'))} / {_text(denial.get('subclass_label'))}"
                          f"（{_text(denial.get('confidence'))}）　证据：{_text(denial.get('evidence'))}")

    blocks.append('\n[1] 版本与系统\n' + '\n'.join([
        f"  本地提交：{service.get('commit') or '未知'}（{service.get('branch') or '?'}）",
        f"  远端提交（上次已知）：{service.get('remote_commit') or '未知'}",
        f"  上一次崩溃：{(service.get('error_file') or '无记录')[:160]}",
    ]))

    modules = data.get('modules') or []
    blocks.append('\n[2] 模块状态\n' + ('\n'.join('  - ' + _module_line(module) for module in modules)
                                       if modules else '  无记录'))

    config = data.get('config') or []
    blocks.append('\n[3] 配置校验异常\n' + ('\n'.join(
        f"  [{item.get('level')}] {item.get('title')}：{item.get('detail')}（{item.get('evidence')}）"
        for item in config if isinstance(item, dict))
        if config else '  没有发现配置问题（或还没算过，见 [2] 的未知项）'))

    issues = [item for item in (data.get('issues') or []) if isinstance(item, dict)]
    background = [item for item in issues if item.get('module') in (
        'autonomy', 'memory_tidy', 'consolidation', 'brain_health', 'mcp', 'memory') and item.get('kind') != 'denial']
    blocks.append('\n[4] 后台活动失败\n' + ('\n'.join('  ' + _issue_line(item)
                                                  for item in background[:12])
                                          if background else f'  最近 {hours} 小时没有记录'))

    denials = [item for item in issues if item.get('kind') == 'denial']
    if denials:
        counts = Counter((item.get('denial') or {}).get('label') or '未分类' for item in denials)
        summary = '　'.join(f'{key} {value}' for key, value in counts.most_common())
        unknown = [item for item in denials if (item.get('denial') or {}).get('code') == 'unknown'][:3]
        blocks.append('\n[5] 授权与拒绝分类\n  ' + summary +
                      ('\n  未分类样例：\n' + '\n'.join('    ' + _issue_line(item)
                                                     for item in unknown) if unknown else ''))
    else:
        blocks.append(f'\n[5] 授权与拒绝分类\n  最近 {hours} 小时没有被拒绝的记录')

    shown = {id(item) for item in background} | {id(item) for item in denials}
    others = [item for item in issues if id(item) not in shown][:20]
    blocks.append('\n[6] 最近异常明细\n' + ('\n'.join('  ' + _issue_line(item) for item in others)
                                          if others else '  没有记录'))

    blocks.append('\n[7] 维护入口\n' + '\n'.join(
        f"  {item['name']}：{item['hint']}" for item in links()))

    rec = data['recovery']
    rec_lines = [f"  - [自动恢复] {item.get('module')} · {item.get('title')}：{item.get('detail')}"
                 for item in (rec.get('auto_recovered') or [])[:10]]
    rec_lines += [f"  - [待人工] {item.get('module')} · {item.get('title')}：{item.get('detail')}"
                  for item in (rec.get('manual_actions') or [])[:12]]
    blocks.append('\n[8] 自动恢复与待人工处理\n' + ('\n'.join(rec_lines) if rec_lines else '  暂无自动恢复或待人工处理项'))

    blocks.append('\n—— 这段可直接发给维护 agent；不含聊天正文、记忆正文和 API Key ——')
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


def read_observations(path, limit=None, predicate=None, deadline=None, *, tail_bytes=None):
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
                except (ValueError, UnicodeError):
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

def _approvals(root, role):
    data = _json(_role_dir(root, role) / 'pending-approvals.json', {}) or {}
    items = data.get('items') if isinstance(data, dict) else None
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def _approval_state(item, now=None):
    """Effective approval status; an unread expired row must never look pending."""
    status = _text(item.get('status'))
    if status == 'pending':
        expiry = _parse_time(item.get('expires_at'))
        if expiry is not None and expiry <= (now or _now()):
            return 'expired'
    return status


def _state_files(root, role):
    base = _role_dir(root, role)
    checkpoint = _json(base / CHECKPOINT, {})
    evidence = checkpoint.get('evidence') if isinstance(checkpoint, dict) else None
    unconfirmed = [item for item in evidence or []
                   if isinstance(item, dict) and item.get('state') in UNCONFIRMED_STATES]
    return _approvals(root, role), _json(base / RUNTIME_STATUS, {}) or {}, unconfirmed


def _ledger_unverified(root, live):
    if (isinstance(live, dict) and live.get('budget_root') is not None and 'budget_unverified' in live
            and Path(live['budget_root']).resolve() == Path(root).resolve()):
        return bool(live['budget_unverified'])
    from veil.system.ledger_recovery import is_unverified
    return bool(_guard(lambda: is_unverified(root)))


def recovery_and_actions(root, issues, config, modules, live, tools, state):
    approvals, runtime_row, unconfirmed = state
    auto_recovered = []
    manual_actions = []

    def recovered(module, title, detail, when=''):
        auto_recovered.append({'module': module, 'title': title, 'detail': detail, 'time': when})

    def action(module, severity, title, detail, when='', page=''):
        manual_actions.append({'module': module, 'severity': severity, 'title': title,
                               'detail': detail, 'time': when, 'page': page})

    for issue in issues:
        if issue.get('recovery') == 'confirmed':
            recovered(issue.get('module_label') or issue.get('module') or '',
                      f"{issue.get('title') or ''}（同 ID 后续已成功）",
                      redact_text(issue.get('detail'))[:160], issue.get('time') or '')

    for service_id, info in sorted((live.get('mcp_recovered') or {}).items()):
        if isinstance(info, dict):
            recovered('MCP 服务', f'MCP {service_id} 已自动重连',
                      f"程序自动重试 {int(info.get('attempts') or 0)} 次后恢复连接",
                      _time_text(info.get('wall_at')) if info.get('wall_at') else '')

    exp_status = live.get('experience')
    if isinstance(exp_status, dict):
        rec = exp_status.get('recovery') or {}
        done = int(rec.get('recovered') or 0) + int(rec.get('covered') or 0)
        if done > 0:
            recovered('记忆后台整理', f'经历整理已自动恢复/覆盖 {done} 条',
                      f"已恢复 {int(rec.get('recovered') or 0)} 条 · 已覆盖 {int(rec.get('covered') or 0)} 条 · "
                      f"待自动重整 {int(rec.get('pending') or 0)} 条",
                      _time_text(rec.get('last_terminal_time')))
        review = int(rec.get('needs-review') or 0)
        source = int(rec.get('needs-source') or 0)
        if review + source > 0:
            action('记忆后台整理', 'attention', f'经历整理有 {review + source} 条待人工核查',
                   f'待人工审核 {review} 条 · 待补来源 {source} 条（不自动覆盖正式记忆）',
                   page='brain-health')

    if isinstance(runtime_row, dict):
        state = runtime_row.get('state')
        title = f"{runtime_row.get('module') or ''} {runtime_row.get('code') or ''}"
        if state == 'recovered':
            recovered('运行安全摘要', f'安全恢复：{title}',
                      redact_text(runtime_row.get('action'))[:160], _time_text(runtime_row.get('time')))
        elif state in ('attention', 'paused'):
            action('运行安全摘要', 'error' if state == 'paused' else 'attention',
                   f'需人工确认：{title}', redact_text(runtime_row.get('action'))[:180],
                   _time_text(runtime_row.get('time')))

    now = _now()
    pending = [item for item in approvals if _approval_state(item, now) == 'pending']
    if pending:
        denied_tools = tools[-400:]
        for item in pending:
            expiry = _parse_time(item.get('expires_at'))
            run_id = _text(item.get('run_id'))
            tool_name = _text(item.get('tool'))
            if not tool_name and run_id:
                matched = next((row for row in reversed(denied_tools)
                                if _text(row.get('autonomy_run_id')) == run_id and row.get('state') == '被拒绝'), None)
                tool_name = _text(matched.get('tool')) if matched else ''
            details = ['状态：待批准']
            if item.get('created_at'):
                details.append('发起 ' + _time_text(item.get('created_at')))
            if expiry is not None:
                details.append('截止 ' + _time_text(expiry))
            details.append('原话留在本机审批界面')
            action('工具批准', 'attention',
                   f'待你批准：{tool_name}' if tool_name else '有待你批准的工具操作',
                   ' · '.join(details), _time_text(item.get('created_at')), 'activity')

    for item in unconfirmed:
        action('工具副作用', 'attention', f"{item.get('tool')} 副作用结果未确认",
               '程序已阻止自动重放，需人工核对目标后再决定是否继续。', _time_text(item.get('time')))

    if _ledger_unverified(root, live):
        action('费用账本', 'error', '费用账本存在待核实记录（已暂停付费请求）',
               '请运行 python -m veil.system.data_repair ledger-status 核对。', page='workspace-budget')

    for item in config or []:
        if isinstance(item, dict) and item.get('level') == 'error':
            fid = _text(item.get('id'))
            action('配置与连接', 'error', item.get('title') or '',
                   redact_text(item.get('hint') or item.get('detail'))[:160],
                   page='mcp' if fid.startswith('mcp-') else ('more' if fid.startswith('model-') else ''))

    # Only surface persistent current module blocks (not historical unconfirmed-recovery turns).
    for mod in modules:
        if mod.get('state') == 'error' and mod.get('id') in ('brain_health', 'consolidation'):
            mid = mod.get('id')
            action(mod.get('name') or mid, 'error',
                   mod.get('evidence') or f"{mod.get('name', mid)} 当前处于异常状态",
                   redact_text(mod.get('reason'))[:160], mod.get('last_fail_at') or '',
                   'brain-health' if mid == 'brain_health' else 'brain-home')

    return {'auto_recovered': auto_recovered[:20], 'manual_actions': manual_actions[:20]}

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
        return {'time': _time_text(row.get('time')), 'tool': row.get('tool'), 'state': row.get('state'),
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


def links():
    return [
        {'id': 'memory', 'name': '记忆维护（VEIL Brain）', 'state': 'page', 'page': 'memory',
         'hint': '打开统一记忆库，查找和编辑记忆。'},
        {'id': 'brain_health', 'name': 'Brain 健康巡检（P5）', 'state': 'page', 'page': 'brain-health',
         'hint': '运行 9 项只读巡检、导出脱敏报告与查看定时巡检状态。'},
        {'id': 'brain_recall', 'name': '召回与注入诊断', 'state': 'page', 'page': 'brain-recall',
         'hint': '查看召回判官、检索降级与上下文注入链路。'},
        {'id': 'budget', 'name': '费用账本与 Token 明细', 'state': 'page', 'page': 'workspace-budget',
         'hint': '按模块、模型、调用次数与 Token 筛选查看费用账本。'},
        {'id': 'mcp', 'name': 'MCP 服务', 'state': 'page', 'page': 'mcp',
         'hint': '启停服务、看重试状态。'},
        {'id': 'data_repair', 'name': '数据修复诊断', 'state': 'command',
         'hint': 'python -m veil.system.data_repair diagnose --file <账本文件>（只读）'},
        {'id': 'update', 'name': '更新代码', 'state': 'command',
         'hint': 'update-main.cmd（诊断页不会自己更新或重启）'},
    ]
