"""Text projection of diagnostic facts for the clipboard and offline CLI."""
from datetime import datetime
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
    ids = ' '.join(part for part in (
        ('request=' + issue['request_id']) if issue.get('request_id') else '',
        ('run=' + issue['run_id']) if issue.get('run_id') else '',
        ('call=' + issue['call_id']) if issue.get('call_id') else '') if part)
    line = f"[{when}] {issue.get('module_label')} · {issue.get('title')} · {badge}"
    if ids:
        line += ' · ' + ids
    detail = ' '.join(_text(issue.get('detail')).split())
    if detail:
        line += '\n      ' + detail[:300]
    return line


def format_report(data, now, *, online, hours, issue_id, maintenance_links):
    service = data['service']
    blocks = [_report_header(service, now, online=online)]
    if not online and data.get('snapshot_at'):
        blocks.append(f"（版本与配置来自最后一次在线快照：{data['snapshot_at']}；模块与问题按本地记录重算）")

    if issue_id:
        pool = data.get('issues') or []
        issue = next((item for item in pool
                      if isinstance(item, dict) and item.get('id') == issue_id), None)
        if issue is None:
            return ''
        blocks.append('\n[问题详情]\n  ' + _issue_line(issue))
        denial = issue.get('denial')
        if isinstance(denial, dict):
            blocks.append('  分类：' + _text(denial.get('label')) + ' / '
                          + _text(denial.get('subclass_label')) + '（'
                          + _text(denial.get('confidence')) + '）　证据：'
                          + _text(denial.get('evidence')))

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
        f"  [{item.get('level')}] {item.get('title')}：{item.get('detail')}"
        f"（{item.get('evidence')}）" for item in config if isinstance(item, dict))
        if config else '  没有发现配置问题（或还没算过，见 [2] 的未知项）'))

    issues = [item for item in (data.get('issues') or []) if isinstance(item, dict)]
    background = [item for item in issues if item.get('module') in
                  ('autonomy', 'memory_tidy', 'consolidation', 'brain_health', 'mcp', 'memory')
                  and item.get('kind') != 'denial']
    blocks.append('\n[4] 后台活动失败\n' + ('\n'.join('  ' + _issue_line(item)
                                                  for item in background[:12])
                                          if background else f'  最近 {hours} 小时没有记录'))

    denials = [item for item in issues if item.get('kind') == 'denial']
    if denials:
        counts = {}
        for item in denials:
            key = (item.get('denial') or {}).get('label') or '未分类'
            counts[key] = counts.get(key, 0) + 1
        summary = '　'.join(f'{key} {value}' for key, value
                            in sorted(counts.items(), key=lambda kv: -kv[1]))
        unknown = [item for item in denials
                   if (item.get('denial') or {}).get('code') == 'unknown'][:3]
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
        f"  {item['name']}：{item.get('url') or item.get('hint') or ''}"
        for item in maintenance_links()))

    rec = data['recovery']
    auto_lines = [f"  - [自动恢复] {item.get('module')} · {item.get('title')}：{item.get('detail')}"
                  for item in (rec.get('auto_recovered') or [])[:10]]
    manual_lines = [f"  - [待人工] {item.get('module')} · {item.get('title')}：{item.get('detail')}"
                    for item in (rec.get('manual_actions') or [])[:12]]
    rec_lines = auto_lines + manual_lines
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


def _rows(path, limit=TAIL_ROWS):
    """Last rows of an append-only ledger; tolerant of damage."""
    path = Path(path)
    try:
        if not path.is_file():
            return []
        size = path.stat().st_size
    except OSError:
        return []
    block = 64 * 1024
    data = b''
    position = size
    newlines = 0
    try:
        with path.open('rb') as handle:
            while position > 0 and newlines <= limit and len(data) < 8 * 1024 * 1024:
                step = min(block, position)
                position -= step
                handle.seek(position)
                data = handle.read(step) + data
                newlines = data.count(b'\n')
    except OSError:
        return []
    rows = []
    for raw in data.split(b'\n'):
        if not raw.strip():
            continue
        try:
            value = json.loads(raw.decode('utf-8'))
        except (UnicodeError, ValueError):
            continue
        if isinstance(value, dict):
            rows.append(value)
    return rows[-limit:]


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


def recovery_and_actions(root, role, issues=None, config=None, modules=None, *, live=None, history=None):
    """Collect verified auto-recovery results and explicit manual-action items."""
    auto_recovered = []
    manual_actions = []

    for issue in issues or []:
        if not isinstance(issue, dict):
            continue
        if issue.get('recovery') == 'confirmed':
            auto_recovered.append({
                'module': issue.get('module_label') or issue.get('module') or '',
                'title': f"{issue.get('title') or ''}（同 ID 后续已成功）",
                'detail': redact_text(issue.get('detail'))[:160],
                'time': issue.get('time') or '',
            })

    mcp_recovered = (live or {}).get('mcp_recovered', {})
    for service_id, info in sorted(mcp_recovered.items()):
        if not isinstance(info, dict):
            continue
        attempts = int(info.get('attempts') or 0)
        auto_recovered.append({
            'module': 'MCP 服务',
            'title': f'MCP {service_id} 已自动重连',
            'detail': f'程序自动重试 {attempts} 次后恢复连接',
            'time': _time_text(info.get('wall_at')) if info.get('wall_at') else '',
        })

    exp_status = (live or {}).get('experience')
    if isinstance(exp_status, dict):
        rec = exp_status.get('recovery') or {}
        rec_done = int(rec.get('recovered') or 0) + int(rec.get('covered') or 0)
        if rec_done > 0:
            auto_recovered.append({
                'module': '记忆后台整理',
                'title': f'经历整理已自动恢复/覆盖 {rec_done} 条',
                'detail': (f"已恢复 {int(rec.get('recovered') or 0)} 条 · "
                           f"已覆盖 {int(rec.get('covered') or 0)} 条 · "
                           f"待自动重整 {int(rec.get('pending') or 0)} 条"),
                'time': _time_text(rec.get('last_terminal_time')),
            })
        needs_review = int(rec.get('needs-review') or 0)
        needs_source = int(rec.get('needs-source') or 0)
        if needs_review + needs_source > 0:
            manual_actions.append({
                'module': '记忆后台整理',
                'severity': 'attention',
                'title': f'经历整理有 {needs_review + needs_source} 条待人工核查',
                'detail': f'待人工审核 {needs_review} 条 · 待补来源 {needs_source} 条（不自动覆盖正式记忆）',
                'time': '',
                'page': 'brain-health',
            })

    runtime_row = _json(_role_dir(root, role) / RUNTIME_STATUS, {}) or {}
    if isinstance(runtime_row, dict):
        rstate = runtime_row.get('state')
        if rstate == 'recovered':
            auto_recovered.append({
                'module': '运行安全摘要',
                'title': f"安全恢复：{runtime_row.get('module') or ''} {runtime_row.get('code') or ''}",
                'detail': redact_text(runtime_row.get('action'))[:160],
                'time': _time_text(runtime_row.get('time')),
            })
        elif rstate in ('attention', 'paused'):
            manual_actions.append({
                'module': '运行安全摘要',
                'severity': 'error' if rstate == 'paused' else 'attention',
                'title': f"需人工确认：{runtime_row.get('module') or ''} {runtime_row.get('code') or ''}",
                'detail': redact_text(runtime_row.get('action'))[:180],
                'time': _time_text(runtime_row.get('time')),
                'page': '',
            })

    now = _now()
    approvals = _approvals(root, role)
    pending_approvals = [
        item for item in approvals
        if _text(item.get('status')) == 'pending'
        and (_parse_time(item.get('expires_at')) is None or _parse_time(item.get('expires_at')) > now)
    ]
    if pending_approvals:
        denied_tools = history[TOOLS_LOG][-400:] if history is not None else _rows(_role_dir(root, role) / TOOLS_LOG, 400)
        for item in pending_approvals:
            expiry = _parse_time(item.get('expires_at'))
            run_id = _text(item.get('run_id'))
            tool_name = _text(item.get('tool'))
            if not tool_name and run_id:
                matched = next(
                    (row for row in reversed(denied_tools)
                     if _text(row.get('autonomy_run_id')) == run_id and row.get('state') == '被拒绝'),
                    None,
                )
                if matched:
                    tool_name = _text(matched.get('tool'))
            detail_parts = ['状态：待批准']
            if item.get('created_at'):
                detail_parts.append('发起 ' + _time_text(item.get('created_at')))
            if expiry is not None:
                detail_parts.append('截止 ' + _time_text(expiry))
            detail_parts.append('原话留在本机审批界面')
            manual_actions.append({
                'module': '工具批准',
                'severity': 'attention',
                'title': f'待你批准：{tool_name}' if tool_name else '有待你批准的工具操作',
                'detail': ' · '.join(detail_parts),
                'time': _time_text(item.get('created_at')),
                'page': 'activity',
            })

    checkpoint = _json(_role_dir(root, role) / CHECKPOINT, {}) or {}
    for item in (checkpoint.get('evidence') or []) if isinstance(checkpoint, dict) else []:
        if isinstance(item, dict) and item.get('state') in UNCONFIRMED_STATES:
            manual_actions.append({
                'module': '工具副作用',
                'severity': 'attention',
                'title': f"{item.get('tool')} 副作用结果未确认",
                'detail': '程序已阻止自动重放，需人工核对目标后再决定是否继续。',
                'time': _time_text(item.get('time')),
                'page': '',
            })

    from veil.system.ledger_recovery import is_unverified
    if _guard(lambda: is_unverified(root)):
        manual_actions.append({
            'module': '费用账本',
            'severity': 'error',
            'title': '费用账本存在待核实记录（已暂停付费请求）',
            'detail': '请运行 python -m veil.system.data_repair ledger-status 核对。',
            'time': '',
            'page': 'workspace-budget',
        })

    for item in config or []:
        if isinstance(item, dict) and item.get('level') == 'error':
            fid = _text(item.get('id'))
            manual_actions.append({
                'module': '配置与连接',
                'severity': 'error',
                'title': item.get('title') or '',
                'detail': redact_text(item.get('hint') or item.get('detail'))[:160],
                'time': '',
                'page': 'mcp' if fid.startswith('mcp-') else ('more' if fid.startswith('model-') else ''),
            })

    # Only surface persistent current module blocks (not historical unconfirmed-recovery turns).
    for mod in modules or []:
        if not isinstance(mod, dict) or mod.get('state') != 'error':
            continue
        mid = mod.get('id')
        if mid in ('brain_health', 'consolidation'):
            manual_actions.append({
                'module': mod.get('name') or mid,
                'severity': 'error',
                'title': mod.get('evidence') or f"{mod.get('name', mid)} 当前处于异常状态",
                'detail': redact_text(mod.get('reason'))[:160],
                'time': mod.get('last_fail_at') or '',
                'page': 'brain-health' if mid == 'brain_health' else 'brain-home',
            })

    return {
        'auto_recovered': auto_recovered[:20],
        'manual_actions': manual_actions[:20],
    }


# ----------------------------------------------------------------- trace

def trace(root, role, request_id='', run_id='', call_id=''):
    request_id, run_id, call_id = _text(request_id), _text(run_id), _text(call_id)
    if not (request_id or run_id or call_id):
        return None
    chats = _rows(_role_dir(root, role) / 'chat.jsonl', 2000)
    tools = _rows(_role_dir(root, role) / TOOLS_LOG, TAIL_ROWS)
    contexts = _rows(_role_dir(root, role) / CONTEXT_LOG, 400)
    recalls = _rows(_role_dir(root, role) / 'recall-diagnostics.jsonl', 400)
    autonomy = _rows(_role_dir(root, role) / AUTONOMY_LOG, 200)

    if call_id:
        matched = next((row for row in reversed(tools)
                        if _text(row.get('call_id')) == call_id), None)
        if matched:
            request_id = request_id or _text(matched.get('request_id'))
            run_id = run_id or _text(matched.get('autonomy_run_id'))

    request_ids = []

    def remember(value):
        value = _text(value)
        if value and value not in request_ids:
            request_ids.append(value)

    if request_id:
        remember(request_id)
    if run_id:
        # A wake can make several requests (one per tool step); collect all of them
        # so the chain is the whole wake, not just its last step.
        for row in tools:
            if _text(row.get('autonomy_run_id')) == run_id:
                remember(row.get('request_id'))
        for row in contexts:
            if _text(row.get('autonomy_run_id')) == run_id:
                remember(row.get('request_id'))
    if not request_id and request_ids:
        request_id = request_ids[-1]

    wake = None
    if run_id:
        wake = next((row for row in autonomy if _text(row.get('started_at')) == run_id), None)

    chain = {'request_id': request_id, 'request_ids': request_ids, 'run_id': run_id,
             'call_id': call_id, 'confirmed': True, 'note': '',
             'messages': [], 'context': [], 'recall': None, 'tools': [],
             'model_calls': [], 'autonomy': None}
    if not request_ids and not call_id and wake is None:
        chain.update({'confirmed': False,
                      'note': '这段记录没有可用的关联 id，无法确认属于哪一轮'})
        return chain
    if run_id and not request_ids and wake is None:
        chain.update({'confirmed': False,
                      'note': '这次唤醒在所有账本里都没有记录（可能没有发出请求）'})
        return chain

    ids = set(request_ids)
    # A bare call id is not a turn: show only that call, never every ledger row
    # whose (missing) run id happens to equal the empty string.
    only_call = bool(call_id) and not ids and not run_id
    # Never attach chat messages when only a wake id is known: that would mix in
    # unrelated turns that merely happened nearby.
    if ids:
        for row in chats:
            if _text(row.get('request_id')) not in ids:
                continue
            # Deliberately not a "role/content" dict: this module must never look
            # like it builds a model request (tests/test_prompt_registry.py scans
            # every root module for that shape).
            chain['messages'].append({'time': _time_text(row.get('time')),
                                      'user': row.get('role') == 'user',
                                      'chars': len(_text(row.get('content'))),
                                      'message_id': row.get('message_id') or ''})
    for row in contexts:
        if only_call:
            continue
        if ids:
            if _text(row.get('request_id')) not in ids:
                continue
        elif _text(row.get('autonomy_run_id')) != run_id:
            continue
        chain['context'].append({key: row.get(key) for key in
                                 ('time', 'kind', 'step', 'sent', 'usage_status',
                                  'estimated_input_tokens', 'actual_input_tokens',
                                  'completion_tokens', 'cached_tokens', 'latency_seconds', 'finish_reason',
                                  'history_rounds', 'context_modules', 'p7_experience_hints',
                                  'empty_memory_notices_omitted')})
        chain['context'][-1]['trim_note'] = redact_text(row.get('trim_note'))
    for row in recalls:
        if ids and _text(row.get('request_id')) in ids:
            keep = ('ombre', 'hidden', 'judge', 'dropped', 'injected',
                    'budget_dropped', 'failure', 'query_chars',
                    'retrieval', 'degraded',
                    'association', 'opening', 'relevant_recall',
                    'relationship_base',
                    'vector', 'budget', 'items', 'final_trim', 'reused',
                    'retrieval_mode')
            chain['recall'] = {key: row.get(key) for key in keep if key in row}
            break
    # Also attach cost entries from costs.jsonl if present for these request_ids.
    if ids:
        costs = []
        for crow in _rows(_role_dir(root, role).parent / 'costs.jsonl', 400):
            # Chat settlements store the request id in 'id' (Budget.settle); reserve rows do too,
            # so both fields map to the same request and never to a different category.
            cid = _text(crow.get('request_id') or crow.get('id'))
            if cid and cid in ids:
                costs.append({
                    'type': crow.get('type'),
                    'category': crow.get('category'),
                    'amount': crow.get('amount'),
                    'model': crow.get('model'),
                })
        if costs:
            chain['costs'] = costs
    for row in tools:
        if only_call:
            if _text(row.get('call_id')) != call_id:
                continue
        elif ids:
            if _text(row.get('request_id')) not in ids:
                continue
        elif _text(row.get('autonomy_run_id')) != run_id:
            continue
        chain['tools'].append({'time': _time_text(row.get('time')), 'tool': row.get('tool'),
                               'state': row.get('state'), 'call_id': row.get('call_id') or '',
                               'detail': redact_text(row.get('detail'))[:400],
                               'arguments_hash': row.get('arguments_hash') or '',
                               'result_hash': row.get('result_hash') or ''})
    if wake is not None:
        chain['autonomy'] = {key: wake.get(key) for key in
                             ('started_at', 'finished_at', 'decision', 'reason', 'result',
                              'result_reason', 'current_focus', 'next_step', 'cost_cny')}
        for key in ('decision', 'reason', 'result_reason', 'current_focus', 'next_step'):
            chain['autonomy'][key] = redact_text(chain['autonomy'].get(key))
    # Old traces stay readable even though those channels no longer write requests.
    chain['model_calls'] = [row for row in chain['context']
                            if row.get('kind') in ('tool_step_context', 'chat', 'autonomy',
                                                   'glance', 'qq', 'codex')]
    return chain


def snapshots(root, role, request_id, limit=8):
    if not request_id:
        return []
    folder = _role_dir(root, role) / 'request-snapshots'
    out = []
    try:
        for path in sorted(folder.glob(str(request_id) + '.*.json'))[:limit]:
            record = _json(path, {}) or {}
            out.append({'step': record.get('step'), 'kind': record.get('kind'),
                        'model': record.get('model'), 'created_at': record.get('created_at'),
                        'estimated_tokens': record.get('estimated_tokens'),
                        'request_structure_bytes': record.get('request_structure_bytes'),
                        'cache_prefix_bytes': record.get('cache_prefix_bytes'),
                        'cache_prefix_sha256': record.get('cache_prefix_sha256'),
                        'tool_schema_sha256': record.get('tool_schema_sha256'),
                        'module_chars': record.get('module_chars'),
                        'blocks': len(record.get('blocks') or []),
                        'complete': record.get('complete')})
    except OSError:
        return []
    return out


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
    try:
        import ctypes

        class Status(ctypes.Structure):
            _fields_ = [('dwLength', ctypes.c_ulong), ('dwMemoryLoad', ctypes.c_ulong),
                        ('ullTotalPhys', ctypes.c_ulonglong), ('ullAvailPhys', ctypes.c_ulonglong),
                        ('ullTotalPageFile', ctypes.c_ulonglong), ('ullAvailPageFile', ctypes.c_ulonglong),
                        ('ullTotalVirtual', ctypes.c_ulonglong), ('ullAvailVirtual', ctypes.c_ulonglong),
                        ('ullAvailExtendedVirtual', ctypes.c_ulonglong)]

        status = Status()
        status.dwLength = ctypes.sizeof(Status)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return {'total': int(status.ullTotalPhys), 'free': int(status.ullAvailPhys),
                    'percent': int(status.dwMemoryLoad)}
    except Exception:
        pass
    try:
        return {'load1': round(os.getloadavg()[0], 2)}
    except (AttributeError, OSError):
        return {}


_DIR_CACHE = {}


def _dir_size(root, limit=4000):
    """(bytes, complete) for the data folder, cached for five minutes.

    Ticket 432 review: stopping at the scan limit must be visible. A partial sum
    shown as the total would understate how much disk the agent uses.
    """
    key = str(root)
    cached = _DIR_CACHE.get(key)
    if cached and time.time() - cached[0] < 300:
        return cached[1], cached[2]
    total = 0
    seen = 0
    complete = True
    try:
        for base, _dirs, files in os.walk(root):
            for name in files:
                try:
                    total += (Path(base) / name).stat().st_size
                except OSError:
                    continue
                seen += 1
                if seen >= limit:
                    complete = False
                    break
            if not complete:
                break
    except OSError:
        complete = False
    _DIR_CACHE[key] = (time.time(), total, complete)
    return total, complete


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
            news['model_host'] = provider.get('base_url') or ''
        news['name'] = getattr(cfg, 'name', '') if cfg is not None else ''
    return news


def links(root, role, cfg=None):
    """Where maintenance lives. Memory owns its own page; this only links to it."""
    memory_cfg = getattr(cfg, 'memory', None) if cfg is not None else None
    url = ''
    if isinstance(memory_cfg, dict):
        url = _text(memory_cfg.get('maintenance_url'))
    usable = url.startswith(('http://127.0.0.1', 'http://localhost'))
    return [
        {'id': 'memory', 'name': '记忆维护（VEIL Brain）',
         'state': 'ready' if usable else 'not_ready', 'url': url if usable else '',
         'hint': '' if usable else '记忆组提供维护页后自动出现在这里；现在可以用 '
                                  'python -m veil.brain.storage.veil_brain inspect --db <brain.db> --id <记忆 id> 查。'},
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
