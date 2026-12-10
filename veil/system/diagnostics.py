"""Ticket 432: read-only developer diagnostics for VEIL.
Everything in this module is read-only: it never writes to Peter's chat, memory,
tool ledger, autonomy records or configuration. Every reader degrades to
"unknown" instead of raising, because a broken diagnostic page must never break
chat, autonomous activity or memory.

The one file this module may write is its own small snapshot
(`<role>/diagnostics-snapshot.json`), so the command-line report still works
when the service is not running. The snapshot holds only the numbers this page
computed; it never copies chat or memory text.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from veil.autonomy.phone_push import FAILURE_LOG, failure_issues

# Only obvious secrets. Real protection is that this module never reads chat or
# memory bodies; this is the belt-and-braces pass for text that was already logged.
SECRET = re.compile(r'sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{20,}'
                    r'|github_pat_[A-Za-z0-9_]{20,}|AIza[0-9A-Za-z_-]{20,}'
                    r'|xox[baprs]-[A-Za-z0-9-]{10,}'
                    r'|Bearer\s+[A-Za-z0-9._~+/=-]{8,}')
# Ticket 432 review: also key=value / JSON credentials, URL credentials and query params.
CREDENTIAL = re.compile(
    r'(?i)(["\']?(?:(?<![a-z0-9_-])(?:[a-z0-9]+[_-])*(?:api[_-]?key|access[_-]?token|auth[_-]?token|'
    r'client[_-]?secret|x-api-key|authorization|token|secret|password|passwd|pwd)(?:[_-][a-z0-9]+)*|密码|密钥)["\']?)'
    r'([ \t]*[:=：][ \t]*)(?!["\']?\[已隐藏\]["\']?(?=$|[\s,;&}\]]))'
    r'("[^"\r\n]*"|\'[^\'\r\n]*\'|(?:\[已隐藏\]|[^\s,;&}\]])+)')
URL_CREDENTIAL = re.compile(r'(https?://)[^/\s:@]+:[^/\s@]+@')
QUERY_CREDENTIAL = re.compile(
    r'(?i)([?&](?:api[_-]?key|access[_-]?token|key|token|secret|auth|password|passwd)=)'
    r'(?!\[已隐藏\](?=$|[&\s"\']))([^&\s"\']+)')

# Wake ids are ISO timestamps (2026-11-23T23:36:01.806219+08:00) and call ids
# may carry uppercase letters, so the plus sign belongs to a real id.
ID_PATTERN = re.compile(r'[A-Za-z0-9_:.+\-]{1,120}\Z')

SNAPSHOT_NAME = 'diagnostics-snapshot.json'
SNAPSHOT_MAX_AGE = 300
ISSUE_LIMIT = 200
TAIL_ROWS = 4000
STATE_LABELS = {
    'running': '运行中', 'connected': '已连接', 'connecting': '连接中',
    'observed': '最近有成功记录', 'idle': '空闲/就绪',
    'paused': '已暂停', 'error': '出错',
    'attention': '需要关注', 'unknown': '未知',
}
MODULE_LABELS = {
    'chat': '聊天服务', 'model': '模型接口', 'memory': '记忆',
    'memory_tidy': '记忆后台整理', 'consolidation': '认知巩固', 'brain_health': 'Brain 健康巡检',
    'autonomy': '自主活动', 'glance': '瞄一眼',
    'tools': '工具执行', 'mcp': 'MCP 服务',
    'long_task': '长期任务', 'budget': '后台预算', 'desktop': '桌面连接',
    'runtime': '运行安全摘要',
}
MODULE_DEPENDENCIES = {
    'chat': {'depends_on': [], 'note': '本地 HTTP 服务与主对话调度入口'},
    'budget': {'depends_on': [], 'note': '共享费用账本 costs.jsonl 与限额门禁'},
    'model': {'depends_on': ['budget'], 'note': '直连模型调用先经过预算预留与 .env 密钥检查'},
    'memory': {'depends_on': ['model', 'budget'], 'note': '记忆检索与召回判官依赖后台模型和向量接口'},
    'memory_tidy': {'depends_on': ['memory', 'model', 'budget'], 'note': '后台经历整理依赖记忆库、后台模型与整理日限'},
    'consolidation': {'depends_on': ['memory', 'memory_tidy', 'model', 'budget'], 'note': '后台认知巩固依赖记忆/经历与巩固日限'},
    'brain_health': {'depends_on': ['memory'], 'note': '只读 Brain 9 项巡检与定时健康调度器'},
    'mcp': {'depends_on': ['chat'], 'note': '本地 stdio MCP 子进程与内置适配器'},
    'tools': {'depends_on': ['chat', 'mcp'], 'note': '本地工具运行时与已连接的 MCP 服务'},
    'autonomy': {'depends_on': ['chat', 'model', 'budget', 'memory', 'tools'], 'note': '自主唤醒依赖主对话、模型、预算、记忆与工具'},
    'glance': {'depends_on': ['model', 'budget', 'tools'], 'note': '瞄一眼依赖视觉模型、瞄一眼日限与屏幕观察'},
    'long_task': {'depends_on': ['tools', 'memory'], 'note': '长期任务检查点依赖工具结果与记忆上下文'},
    'desktop': {'depends_on': ['chat'], 'note': '桌面端通过本机 HTTP 与事件轮询连接聊天服务'},
}
GROUP_LABELS = {
    'web': '上网', 'github': 'GitHub', 'desktop_control': '操控桌面',
    'memory_admin': '整理记忆', 'build': '干活', 'desktop_files': '桌面文件',
    'garden_forum': '花园论坛', 'garden_play': '花园游戏', 'garden_games': '花园桌游', 'garden_more': '花园其他',
    'nowhere': '乌有乡', 'xiaohongshu': '小红书', 'social': '社交',
    'other': '未分组的新工具', 'lab': '实验台与工作区文件', 'self': '作息与记录',
}
MEMORY_TOOLS = {
    'hold', 'breath_search', 'trace', 'memory_read', 'memory_catalog',
    'memory_history', 'memory_timeline',
}
DENIAL_SUBCLASS = {
    'waiting': '等你批准', 'expired': '批准已过期（你没有回复）',
    'explicit': '你明确拒绝', 'rule': '权限规则或路径规则阻止',
    'unavailable': '这个能力当前不可用', 'state': '数据状态冲突（版本或内容已变）',
    'limit': '次数或时间限制', 'arguments': '工具参数写错',
    'replay': '副作用结果未确认，程序拒绝重放', 'loop': '同一调用重复过多',
}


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


def _text(value):
    return str(value) if value is not None else ''


def valid_id(value):
    return bool(ID_PATTERN.match(_text(value)))


def redact_text(value, *, with_count=False):
    '''Hide obvious secrets and optionally count actual replacements.'''
    text, count = _text(value), 0
    for pattern, replacement in ((SECRET, '[已隐藏]'), (URL_CREDENTIAL, r'\1[已隐藏]@'),
                                 (QUERY_CREDENTIAL, r'\1[已隐藏]'), (CREDENTIAL, r'\1\2[已隐藏]')):
        text, replaced = pattern.subn(replacement, text)
        count += replaced
    return (text, count) if with_count else text


def _time_text(value):
    parsed = _parse_time(value)
    return parsed.isoformat(timespec='seconds') if parsed else ''


def _role_dir(root, role):
    return Path(root) / str(role)


def chat_path(root, role):
    return _role_dir(root, role) / 'chat.jsonl'


def tools_path(root, role):
    return _role_dir(root, role) / 'tools.jsonl'


def context_path(root, role):
    return _role_dir(root, role) / 'context-log.jsonl'


def provider_path(root, role):
    return _role_dir(root, role) / 'provider-errors.jsonl'


def autonomy_path(root, role):
    return _role_dir(root, role) / 'autonomy.jsonl'


def memory_diag_path(root, role):
    return _role_dir(root, role) / 'memory' / '_agent' / 'diagnostics.jsonl'


def experience_path(root, role):
    return _role_dir(root, role) / 'experience-memory.jsonl'


def experience_failures_path(root, role):
    return _role_dir(root, role) / 'experience-memory-failures.jsonl'


def approvals_path(root, role):
    return _role_dir(root, role) / 'pending-approvals.json'


def checkpoint_path(root, role):
    return _role_dir(root, role) / 'investigation-checkpoint.json'


def runtime_status_path(root, role):
    return _role_dir(root, role) / 'runtime-status.json'


def snapshot_path(root, role):
    return _role_dir(root, role) / SNAPSHOT_NAME


def service_error_path(root):
    return Path(root) / 'web_service_error.txt'


def service_traceback_path(root):
    return Path(root) / 'web_service_traceback.txt'


def health_scheduler_path(root, role):
    return _role_dir(root, role) / 'health-reports' / 'scheduler-status.json'


def consolidation_state_path(root, role):
    return _role_dir(root, role) / 'cognitive-consolidation-state.json'


def consolidation_settings_path(root, role):
    return _role_dir(root, role) / 'cognitive-consolidation.json'


def mcp_config_path(root, role):
    return _role_dir(root, role) / 'mcp-services.json'


# --------------------------------------------------------------- denials

def _approvals(root, role):
    data = _json(approvals_path(root, role), {}) or {}
    items = data.get('items') if isinstance(data, dict) else None
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def _match_approval(approvals, row):
    """The wake id is the only exact link; time alone never decides."""
    run_id = _text(row.get('autonomy_run_id'))
    if not run_id:
        return None
    for item in approvals:
        if _text(item.get('run_id')) == run_id:
            return item
    return None


def _denial_row(detail, approval):
    text = _text(detail)
    lowered = text.casefold()

    if approval is not None:
        status = _text(approval.get('status'))
        # The approvals file only rewrites "expired" when it is next used, so the
        # deadline is checked here too: an old pending row must not read as waiting.
        expiry = _parse_time(approval.get('expires_at'))
        if status == 'pending' and expiry is not None and expiry <= _now():
            status = 'expired'
        if status == 'pending':
            return ('pending', 'waiting', '等你批准',
                    '待批准记录里同一次唤醒（run_id 相同）仍在等你', 'exact')
        if status == 'expired':
            return ('expired', 'expired', '批准已过期',
                    '待批准记录里同一次唤醒（run_id 相同）已过截止时间', 'exact')
        if status in ('denied', 'revoked'):
            return ('denied', 'explicit', '已撤销' if status == 'revoked' else '你已拒绝',
                    f'待批准记录里同一次唤醒（run_id 相同）{"已被撤销" if status == "revoked" else "被你拒绝"}', 'exact')

    if lowered.startswith('lan is not asked during your own autonomous activity'):
        return ('pending', 'waiting', '等你批准',
                '文案说明"自主活动里不会问你"，且没有找到待批准记录（启发式）', 'heuristic')
    for phrase in ('lan did not approve', 'did not approve', 'not approved', 'lan rejected'):
        if phrase in lowered:
            return ('denied', 'explicit', '你已拒绝', '文案：' + phrase, 'heuristic')
    if 'do not replay it automatically' in lowered or 'already completed, rejected, stopped' in lowered:
        return ('safety', 'replay', '安全护栏',
                '文案：副作用结果未确认时禁止重放', 'heuristic')
    if 'tool call history exceeded' in lowered:
        return ('safety', 'loop', '安全护栏', '文案：重复调用上限', 'heuristic')
    if 'data, not instructions' in lowered:
        return ('safety', 'rule', '安全护栏', '文案：数据不作为指令', 'heuristic')
    if 'first use a read-only tool' in lowered:
        return ('safety', 'rule', '安全护栏', '文案：必须先只读确认再动手', 'heuristic')
    if 'the previous side-effect operation' in lowered:
        return ('safety', 'replay', '安全护栏', '文案：上一次副作用结果未确认', 'heuristic')
    if 'isolated public browser step' in lowered:
        return ('unknown', '', '未分类',
                '这条记录的详情被活动摘要覆盖，真实原因没有保留（旧记录）', 'none')
    # State conflicts come before generic validation: "memory does not exist" is
    # about data that moved, not about arguments the model typed wrong.
    for phrase in ('does not exist', 'changed or its version', 'old_text appears',
                   'memory changed', 'version does not match', 'stale'):
        if phrase in lowered:
            return ('policy', 'state', '规则阻止', '文案：' + phrase, 'heuristic')
    for phrase in ('arguments are not a valid json object', 'invalid tool arguments',
                   'arguments are invalid', 'does not accept arguments', 'parameters are invalid',
                   '参数无效', 'nothing was sent', 'nothing was changed', 'no sticker',
                   'requires non-empty', 'must be ', 'must match', 'must contain',
                   'provide ', 'cannot be empty', 'is not a valid', 'invalid ',
                   'too long', 'too short', 'is required', 'must include',
                   'use 1-200 characters', 'no such pack',
                   'importance and pinned apply only', 'apply only to'):
        if phrase in lowered:
            return ('args', 'arguments', '参数错误', '文案：' + phrase, 'heuristic')
    for phrase in ('repository-relative path', 'without traversal', 'not allowed',
                   'permission', 'protected', 'sandbox', 'outside',
                   'may move only between'):
        if phrase in lowered:
            return ('policy', 'rule', '规则阻止', '文案：' + phrase, 'heuristic')
    for phrase in ('scheduled time must be', 'may send at', 'daily limit',
                   'too many', 'exceeded', 'preview limit', '两分钟内',
                   'character limit', 'evidence limit', 'exceeds the'):
        if phrase in lowered:
            return ('policy', 'limit', '规则阻止', '文案：' + phrase, 'heuristic')
    for phrase in ('is unavailable', 'are unavailable', 'is disabled', 'not available',
                   'no safe lab folder', 'managed through the mcp service',
                   'is not available here', 'service is not running'):
        if phrase in lowered:
            return ('policy', 'unavailable', '规则阻止', '文案：' + phrase, 'heuristic')
    # Generic shapes, not one-off wording: these are instruction-style sentences
    # that tell the model how an argument must look, or which step must come first.
    if lowered.startswith('autonomous activity is paused'):
        return ('policy', 'unavailable', '规则阻止', '文案：自主活动当前是暂停的', 'heuristic')
    if '未授权' in text or 'unauthorized' in lowered:
        return ('policy', 'rule', '规则阻止', '文案：未授权', 'heuristic')
    if 'is data only' in lowered or 'is data, not' in lowered:
        return ('safety', 'rule', '安全护栏', '文案：数据不作为指令', 'heuristic')
    if lowered.startswith('first '):
        return ('safety', 'rule', '安全护栏', '文案：必须先做前置步骤', 'heuristic')
    if lowered.startswith(('use ', 'read ', 'provide ')):
        return ('args', 'arguments', '参数错误', '文案：以 Use/Read/Provide 开头的参数要求', 'heuristic')
    if not text.strip():
        return ('unknown', '', '未分类', '这条记录没有原因文本，无法分类', 'none')
    return ('unknown', '', '未分类', '没有匹配任何已知规则', 'none')


def classify_denial(row, approvals=None):
    """Classify one tool denial; None when the row is not a denial."""
    if not isinstance(row, dict) or row.get('state') != '被拒绝':
        return None
    code, subclass, label, evidence, confidence = _denial_row(
        row.get('detail'), _match_approval(approvals or [], row))
    return {'code': code, 'subclass': subclass, 'label': label,
            'subclass_label': DENIAL_SUBCLASS.get(subclass, subclass),
            'evidence': evidence, 'confidence': confidence}


# --------------------------------------------------------------- config

def _kb(value):
    try:
        number = float(value or 0)
    except (TypeError, ValueError):
        return '0'
    return f'{number / 1024:.1f} KB' if number >= 1024 else f'{int(number)} B'


def config_findings(inventory, chat=None, mcp_errors=None):
    """Configuration checks that never make a model call."""
    findings = []
    if isinstance(inventory, dict):
        rows = inventory.get('rows') if isinstance(inventory.get('rows'), list) else []
        by_tool = {row.get('tool'): row for row in rows if isinstance(row, dict)}
        budget = inventory.get('budget') if isinstance(inventory.get('budget'), dict) else {}
        over = inventory.get('over') if isinstance(inventory.get('over'), list) else []
        for item in over:
            if not isinstance(item, dict):
                continue
            if item.get('kind') == 'always_on':
                findings.append({
                    'id': 'budget-always-on', 'level': 'warning',
                    'title': '一直带着的工具超出总预算',
                    'detail': f"{_kb(item.get('bytes'))} / 上限 {_kb(item.get('limit'))}",
                    'evidence': 'Hub 工具清单的 over 列表（每轮真实请求的组装结果）',
                    'hint': '把不常用的工具移进组；预算数字只有你同意才能改。',
                })
                continue
            group = _text(item.get('group'))
            members = [name for name, row in by_tool.items()
                       if isinstance(row, dict) and row.get('group') == group]
            size = int(item.get('bytes') or 0)
            limit = int(item.get('limit') or 0)
            findings.append({
                'id': 'budget-group-' + group, 'level': 'warning',
                'title': f"「{GROUP_LABELS.get(group, group)}」这一组工具说明超出预算",
                'detail': f"{_kb(size)} / 上限 {_kb(limit)}"
                          + (f"，超出 {_kb(size - limit)}" if size > limit else ''),
                'evidence': 'Hub 工具清单的 over 列表（每轮真实请求的组装结果）',
                'hint': (f"这一组里有 {len(members)} 个工具；可以拆组或缩短说明"
                         '（预算数字只有你同意才能改）。'),
                'group': group, 'group_label': GROUP_LABELS.get(group, group),
                'tools': sorted(members)[:20], 'bytes': size, 'limit': limit,
            })
        always_on = inventory.get('always_on_bytes')
        limit = budget.get('always_on')
        if (isinstance(always_on, int) and isinstance(limit, int) and limit > 0
                and not any(isinstance(item, dict) and item.get('kind') == 'always_on' for item in over)):
            ratio = always_on / limit
            if ratio >= 0.9:
                findings.append({
                    'id': 'budget-always-on-near', 'level': 'notice',
                    'title': '一直带着的工具已经接近总预算',
                    'detail': f'{_kb(always_on)} / 上限 {_kb(limit)}（{ratio * 100:.1f}%）',
                    'evidence': 'Hub 工具清单的 always_on_bytes 与 budget',
                    'hint': '再加常驻工具就会超；先考虑放进组。',
                })
    else:
        findings.append({
            'id': 'budget-unknown', 'level': 'unknown',
            'title': '工具预算还没算过',
            'detail': '本次启动后还没有发生过一次真实请求，工具清单尚未生成。',
            'evidence': 'Chat.tool_inventory_snapshot 为空',
            'hint': '发一句话（或让自主活动跑一次）后再看。',
        })

    cfg = getattr(chat, 'cfg', None) if chat is not None else None
    provider = getattr(cfg, 'provider', None) if cfg is not None else None
    if isinstance(provider, dict):
        env_name = provider.get('api_key_env')
        from dotenv import dotenv_values
        from veil.core.runtime_env import env_file
        values = _guard(lambda: dotenv_values(env_file(cfg), interpolate=False, encoding='utf-8-sig')) or {}
        if isinstance(env_name, str) and env_name and not (values.get(env_name) or '').strip():
            findings.append({
                'id': 'model-key-missing', 'level': 'error',
                'title': '模型接口的钥匙没有配好',
                'detail': f".env 中 {env_name} 未配置（模型 {provider.get('model')}）",
                'evidence': '当前实例 .env（仅检查是否配置，不显示钥匙内容）',
                'hint': '在 .env 里补上后重启服务。',
            })
        if not provider.get('model') or not provider.get('base_url'):
            findings.append({
                'id': 'model-config-invalid', 'level': 'error',
                'title': '模型配置不完整', 'detail': '缺少 model 或 base_url。',
                'evidence': 'character.toml 的 [providers.*]',
                'hint': '在设置页重新选择模型。',
            })

    if isinstance(mcp_errors, dict):
        for service_id, message in sorted(mcp_errors.items()):
            findings.append({
                'id': 'mcp-' + _text(service_id), 'level': 'error',
                'title': f'MCP 服务 {service_id} 出错',
                'detail': _text(message)[:300],
                'evidence': 'MCP 运行期错误表（只存在于本次运行，重启后丢失）',
                'hint': '到 MCP 页点停用再启用重试。',
            })
    return findings


# --------------------------------------------------------------- modules

def _module(module_id, state, evidence, reason='', last_ok=None, last_fail=None, extra=None):
    row = {'id': module_id, 'name': MODULE_LABELS.get(module_id, module_id),
           'state': state, 'state_label': STATE_LABELS.get(state, state),
           'last_ok_at': _time_text(last_ok), 'last_fail_at': _time_text(last_fail),
           'evidence': evidence, 'reason': reason}
    if extra:
        row.update(extra)
    return row


def _latest(rows, predicate, key='time'):
    found = None
    for row in rows:
        if not isinstance(row, dict) or not predicate(row):
            continue
        when = _parse_time(row.get(key))
        if when and (found is None or when > found[0]):
            found = (when, row)
    return found


def _attach_dependencies(modules):
    by_id = {m['id']: m for m in modules}
    for m in modules:
        dep = MODULE_DEPENDENCIES.get(m['id'], {})
        deps = list(dep.get('depends_on') or [])
        m['depends_on'] = deps
        m['depends_on_labels'] = [MODULE_LABELS.get(d, d) for d in deps]
        m['dependency_note'] = dep.get('note', '')
        upstream = []
        for d in deps:
            target = by_id.get(d)
            if target and target.get('state') in ('error', 'paused', 'attention'):
                upstream.append(f"{target.get('name', d)}({target.get('state_label', target.get('state'))})")
        m['upstream_issues'] = upstream
    return modules


def _brain_health_snapshot(root, role):
    """Strictly read-only reader for latest Brain P5 report, settings and scheduler status."""
    from veil.brain import brain_health
    settings = _guard(lambda: brain_health.load_health_settings(root, role)) or dict(brain_health.DEFAULT_HEALTH_SETTINGS)
    latest = _guard(lambda: brain_health.load_latest_report(root, role))
    scheduler = _guard(lambda: brain_health.load_scheduler_status(root, role))
    return settings, latest, scheduler


def _consolidation_snapshot(root, role, hub=None):
    """Read consolidation status from live hub or offline state/settings files."""
    if hub is not None:
        from veil.brain.brain_p4_api import consolidation_status
        res = _guard(lambda: consolidation_status(hub, runs_limit=1))
        if isinstance(res, dict) and res.get('available'):
            return res
    settings = _json(consolidation_settings_path(root, role), None)
    state = _json(consolidation_state_path(root, role), None)
    if not isinstance(settings, dict) and not isinstance(state, dict):
        return None
    settings = settings if isinstance(settings, dict) else {}
    state = state if isinstance(state, dict) else {}
    enabled = settings.get('enabled', False)
    return {
        'available': True,
        'offline': True,
        'settings': {'enabled': bool(enabled), 'interval_hours': settings.get('interval_hours', 24)},
        'effective': {
            'code': 'disabled' if not enabled else ('error' if state.get('last_status') == 'error' else 'active'),
            'status_text': '已关闭（默认关闭）' if not enabled else '已启用（离线状态）',
            'last_run_at': state.get('last_run_at') or '',
            'last_success_at': state.get('last_success_at') or '',
            'last_status': state.get('last_status') or 'never',
            'last_reason': state.get('last_reason') or '',
            'consecutive_failures': int(state.get('consecutive_failures') or 0),
        },
    }


def _brain_health_module(root, role, now):
    bh_settings, bh_latest, bh_sched = _brain_health_snapshot(root, role)
    sched_err_time = _parse_time(bh_sched.get('time')) if isinstance(bh_sched, dict) and bh_sched.get('status') == 'error' else None
    latest_time = _parse_time(bh_latest.get('scanned_at')) if isinstance(bh_latest, dict) else None
    if bh_settings.get('enabled') is False or bh_settings.get('schedule') == 'manual_only':
        return _module('brain_health', 'paused', 'health-settings.json 自动巡检已关闭或仅手动',
                               last_ok=latest_time, last_fail=sched_err_time)
    if sched_err_time and (latest_time is None or sched_err_time >= latest_time):
        return _module('brain_health', 'error', 'health-reports/scheduler-status.json 记录了定时巡检失败',
                               reason=redact_text(f"{bh_sched.get('error_type')}: {bh_sched.get('detail')}")[:120],
                               last_ok=latest_time, last_fail=sched_err_time)
    elif isinstance(bh_latest, dict):
        bh_sum = bh_latest.get('summary') or {}
        err_n = int(bh_sum.get('error_count') or 0)
        warn_n = int(bh_sum.get('warn_count') or 0)
        incomplete = bool(bh_latest.get('incomplete'))
        max_age = timedelta(hours=6 if bh_settings.get('schedule') == 'every_6h' else 24, minutes=10)
        stale = latest_time is None or now - latest_time > max_age
        bh_state = 'error' if err_n > 0 else ('attention' if warn_n > 0 or incomplete or stale else 'observed')
        return _module('brain_health', bh_state, 'health-reports/latest.json 最近一次巡检报告',
                               reason=('巡检报告已过期' if stale else
                                       '巡检未完成' if incomplete else _text(bh_sum.get('status_label')))[:120],
                               last_ok=latest_time if bh_state == 'observed' else None,
                               last_fail=latest_time if err_n > 0 else None)
    return _module('brain_health', 'unknown', '尚未运行过 Brain 健康巡检')


def module_states(root, role, hub=None, now=None):
    now = now or _now()
    modules = []
    tools = _rows(tools_path(root, role), 1200)
    providers = _rows(provider_path(root, role), 400)
    contexts = _rows(context_path(root, role), 400)
    autonomy = _rows(autonomy_path(root, role), 100)
    memory_diag = _rows(memory_diag_path(root, role), 200)
    experience = _rows(experience_path(root, role), 80)

    ready = bool(getattr(hub, 'ready', False)) if hub is not None else None
    stopped = bool(getattr(hub, 'stopped', False)) if hub is not None else None
    started = getattr(hub, 'started_at', None) if hub is not None else None
    if hub is None:
        modules.append(_module('chat', 'unknown', '命令行模式：没有运行中的服务可读'))
    elif stopped:
        modules.append(_module('chat', 'paused', 'Hub.stopped 为真'))
    elif ready:
        modules.append(_module('chat', 'running', 'Hub.ready 为真',
                               extra={'started_at': _time_text(started)}))
    else:
        modules.append(_module('chat', 'attention', 'Hub 已启动但还没进入等待输入状态',
                               extra={'started_at': _time_text(started)}))

    last_ok = _latest(contexts, lambda row: bool(row.get('sent')) and
                      row.get('usage_status') not in ('preflight', 'untrusted'))
    last_fail = _latest(providers, lambda row: True)
    if last_fail and (last_ok is None or last_fail[0] > last_ok[0]):
        modules.append(_module('model', 'error', 'provider-errors.jsonl 的最新一条晚于最近一次成功',
                               reason=(_text(last_fail[1].get('status')) or
                                       _text(last_fail[1].get('type')))[:80],
                               last_ok=last_ok[0] if last_ok else None, last_fail=last_fail[0]))
    elif last_ok:
        modules.append(_module('model', 'observed', 'context-log.jsonl 最近有已发送并计量的请求（历史证据，不代表远端此刻在线）',
                               last_ok=last_ok[0]))
    else:
        modules.append(_module('model', 'unknown', '没有可用的请求记录'))

    memory_ok = _latest(tools, lambda row: row.get('tool') in MEMORY_TOOLS and row.get('state') == '成功')
    memory_fail = _latest(memory_diag, lambda row: _text(row.get('code')).startswith('retrieval') or
                          row.get('code') in ('memory_tool_failed', 'provider_input_context_limit'))
    memory_live = getattr(getattr(hub, 'chat', None), 'memory', None) if hub is not None else None
    if memory_fail and (memory_ok is None or memory_fail[0] > memory_ok[0]):
        modules.append(_module('memory', 'error',
                               'memory/_agent/diagnostics.jsonl 的最新失败晚于最近一次成功',
                               reason=(f"{memory_fail[1].get('code')} · "
                                       f"{_text(memory_fail[1].get('stage'))} · "
                                       f"{_text(memory_fail[1].get('error_type'))}")[:120],
                               last_ok=memory_ok[0] if memory_ok else None, last_fail=memory_fail[0]))
    elif memory_ok:
        modules.append(_module('memory', 'observed', 'tools.jsonl 最近有成功的记忆工具调用（历史证据）',
                               last_ok=memory_ok[0]))
    elif memory_live is not None:
        modules.append(_module('memory', 'idle', '记忆模块已挂载，尚无记忆工具调用记录'))
    else:
        modules.append(_module('memory', 'unknown', '没有记忆调用记录'))

    exp_obj = getattr(getattr(hub, 'chat', None), 'experience', None) if hub is not None else None
    exp_status = _guard(lambda: exp_obj.status()) if exp_obj is not None else None
    exp_recovery = (exp_status or {}).get('recovery') if isinstance(exp_status, dict) else {}
    exp_manual = int(exp_recovery.get('needs-review') or 0) + int(exp_recovery.get('needs-source') or 0)
    tidy = _latest(experience, lambda row: True)
    if isinstance(exp_status, dict) and exp_status.get('enabled') is False:
        modules.append(_module('memory_tidy', 'paused', '经历整理开关是关的',
                               last_ok=(exp_status.get('last') or {}).get('time') if (exp_status.get('last') or {}).get('kind') == 'checkpoint' else None))
    elif tidy and tidy[1].get('kind') == 'error':
        modules.append(_module('memory_tidy', 'error', 'experience-memory.jsonl 最新一条是 error',
                               reason=redact_text(tidy[1].get('reason') or tidy[1].get('detail'))[:120],
                               last_fail=tidy[0]))
    elif exp_manual > 0:
        modules.append(_module('memory_tidy', 'attention',
                               f'recovery-state 有 {exp_manual} 条待人工处理记录',
                               reason=f"待人工审核 {int(exp_recovery.get('needs-review') or 0)} 条 · "
                                      f"待补来源 {int(exp_recovery.get('needs-source') or 0)} 条",
                               last_ok=tidy[0] if tidy and tidy[1].get('kind') == 'checkpoint' else None))
    elif tidy and tidy[1].get('kind') == 'budget':
        modules.append(_module('memory_tidy', 'paused', '今天的整理预算已用完', last_fail=tidy[0]))
    elif tidy and tidy[1].get('kind') == 'checkpoint':
        last_info = (exp_status or {}).get('last') if isinstance(exp_status, dict) else {}
        summary = (f"写入 {last_info.get('written', 0)} · 更新 {last_info.get('updated', 0)}"
                   if isinstance(last_info, dict) and last_info else '')
        modules.append(_module('memory_tidy', 'observed',
                               'experience-memory.jsonl 最新一条是 checkpoint（历史结果）',
                               reason=summary, last_ok=tidy[0]))
    elif isinstance(exp_status, dict) and exp_status.get('enabled') and exp_status.get('available'):
        modules.append(_module('memory_tidy', 'idle', '经历整理已启用，等待下一次增量触发'))
    else:
        modules.append(_module('memory_tidy', 'unknown', '没有整理记录'))

    cons = _consolidation_snapshot(root, role, hub=hub)
    if isinstance(cons, dict) and cons.get('available'):
        eff = cons.get('effective') or {}
        eff_code = eff.get('code') or ''
        last_run_at = eff.get('last_run_at') or ''
        last_ok_at = eff.get('last_success_at') or ''
        if eff.get('last_status') == 'error' or int(eff.get('consecutive_failures') or 0) > 0:
            modules.append(_module('consolidation', 'error',
                                   '认知巩固最近一次运行失败' if eff.get('last_status') == 'error' else '认知巩固存在连续失败',
                                   reason=redact_text(eff.get('last_reason') or '')[:120],
                                   last_ok=last_ok_at or None, last_fail=last_run_at or None))
        elif eff_code in ('disabled', 'paused_budget_zero', 'budget_exhausted'):
            modules.append(_module('consolidation', 'paused', '来自认知巩固设置/预算状态',
                                   reason=_text(eff.get('status_text'))[:120],
                                   last_ok=last_ok_at or None))
        elif eff_code == 'running':
            modules.append(_module('consolidation', 'running', '认知巩固后台正在运行',
                                   reason=_text(eff.get('status_text'))[:120],
                                   last_ok=last_ok_at or None))
        elif last_ok_at:
            modules.append(_module('consolidation', 'observed', '认知巩固已启用且有成功运行记录',
                                   reason=_text(eff.get('status_text'))[:120],
                                   last_ok=last_ok_at))
        else:
            modules.append(_module('consolidation', 'idle', '认知巩固已启用，尚无运行记录',
                                   reason=_text(eff.get('status_text'))[:120]))
    else:
        modules.append(_module('consolidation', 'unknown', '没有认知巩固配置或运行记录'))

    modules.append(_brain_health_module(root, role, now))

    autonomy_status = _guard(lambda: hub.autonomy.status() if getattr(hub, 'autonomy', None) else {}) or {}
    enabled = _guard(lambda: hub.activity.enabled()) if getattr(hub, 'activity', None) else None
    last_run = autonomy[-1] if autonomy else None
    last_ok_run = next((row for row in reversed(autonomy) if row.get('result') not in ('失败',)), None)
    next_at = _parse_time(autonomy_status.get('next_wake_at'))
    overdue = bool(next_at and now > next_at + timedelta(minutes=10))
    if enabled is False:
        modules.append(_module('autonomy', 'paused', '自主活动开关是关的',
                               last_ok=last_ok_run.get('finished_at') if last_ok_run else None))
    elif overdue:
        modules.append(_module('autonomy', 'attention',
                               '下次唤醒时间已经过了，但没有新的活动记录（推断，未经确认）',
                               reason=f"下次唤醒 {next_at.isoformat(timespec='minutes')}，没有新记录",
                               last_ok=last_ok_run.get('finished_at') if last_ok_run else None))
    elif last_run and last_run.get('result') == '失败':
        modules.append(_module('autonomy', 'error', 'autonomy.jsonl 最近一次活动结果为失败',
                               reason=redact_text(last_run.get('result_reason'))[:100],
                               last_ok=last_ok_run.get('finished_at') if last_ok_run else None,
                               last_fail=last_run.get('finished_at') or last_run.get('started_at'),
                               extra={'next_wake_at': _time_text(next_at)}))
    elif enabled is True:
        modules.append(_module('autonomy', 'running', '自主活动调度已启用',
                               reason=(f"上次 {last_run.get('result')}："
                                       f"{redact_text(last_run.get('result_reason'))[:80]}") if last_run else '等待下一次唤醒',
                               last_ok=last_ok_run.get('finished_at') if last_ok_run else None,
                               extra={'next_wake_at': _time_text(next_at)}))
    elif last_run:
        modules.append(_module('autonomy', 'observed', 'autonomy.jsonl 有历史活动记录（服务状态未确认）',
                               reason=f"上次 {last_run.get('result')}："
                                      f"{redact_text(last_run.get('result_reason'))[:80]}",
                               last_ok=last_ok_run.get('finished_at') if last_ok_run else None))
    else:
        modules.append(_module('autonomy', 'unknown', '没有活动记录',
                               extra={'next_wake_at': _time_text(next_at)}))

    glance_status = _guard(lambda: hub.glance.status() if getattr(hub, 'glance', None) else {}) or {}
    glance_rows = [row for row in tools if _text(row.get('autonomy_run_id')).startswith('glance:')]
    if glance_status.get('glance_enabled') is False:
        modules.append(_module('glance', 'paused', '瞄一眼开关是关的',
                               last_ok=glance_rows[-1].get('time') if glance_rows else None))
    elif glance_status.get('glance_enabled') is True:
        modules.append(_module('glance', 'running', '瞄一眼已在运行控制器中启用',
                               last_ok=glance_rows[-1].get('time') if glance_rows else None))
    elif glance_rows:
        modules.append(_module('glance', 'observed', 'tools.jsonl 有历史瞄一眼调用（服务状态未确认）',
                               last_ok=glance_rows[-1].get('time')))
    else:
        modules.append(_module('glance', 'unknown', '没有瞄一眼记录'))

    tool_fail = _latest(tools, lambda row: row.get('state') in ('出错', '失败'))
    tool_ok = _latest(tools, lambda row: row.get('state') == '成功')
    if tool_fail and (tool_ok is None or tool_fail[0] > tool_ok[0]):
        modules.append(_module('tools', 'error', 'tools.jsonl 的最新失败晚于最近一次成功',
                               reason=f"{tool_fail[1].get('tool')}："
                                      f"{redact_text(tool_fail[1].get('detail'))[:80]}",
                               last_ok=tool_ok[0] if tool_ok else None, last_fail=tool_fail[0]))
    elif tool_ok:
        modules.append(_module('tools', 'observed', 'tools.jsonl 最近有成功的调用（历史证据）', last_ok=tool_ok[0]))
    else:
        modules.append(_module('tools', 'unknown', '没有工具调用记录'))

    mcp_config = _json(mcp_config_path(root, role), {}) or {}
    services = mcp_config.get('services') if isinstance(mcp_config, dict) else None
    configured = [item for item in services
                  if isinstance(item, dict) and item.get('enabled')] if isinstance(services, list) else []
    mcp_obj = getattr(getattr(hub, 'chat', None), 'mcp_services', None) if hub is not None else None
    mcp_view = _guard(lambda: mcp_obj.view()) if mcp_obj is not None else None
    mcp_errors = {}
    mcp_error_times = {}
    if mcp_obj is not None:
        mcp_errors = _guard(lambda: dict(getattr(mcp_obj, 'errors', {}))) or {}
        mcp_error_times = _guard(lambda: dict(getattr(mcp_obj, 'error_times', {}))) or {}
    if isinstance(mcp_view, dict):
        if not mcp_view.get('enabled') or not any(s.get('enabled') for s in mcp_view.get('services') or []):
            modules.append(_module('mcp', 'paused', 'MCP 总开关已关或没有启用的服务'))
        else:
            enabled_rows = [s for s in (mcp_view.get('services') or []) if s.get('enabled')]
            err_rows = [s for s in enabled_rows if s.get('status') == 'error']
            conn_rows = [s for s in enabled_rows if s.get('status') == 'connected']
            ing_rows = [s for s in enabled_rows if s.get('status') == 'connecting']
            latest_err_at = max((_parse_time(s.get('error_at') or mcp_error_times.get(s.get('id')))
                                 for s in err_rows if (s.get('error_at') or mcp_error_times.get(s.get('id')))),
                                default=None)
            if mcp_errors or err_rows:
                reason = '；'.join(
                    f"{s.get('id')}: {redact_text(s.get('error') or mcp_errors.get(s.get('id')))[:60]}"
                    for s in err_rows[:3]) or '；'.join(
                    f'{key}: {redact_text(value)[:60]}' for key, value in list(mcp_errors.items())[:3])
                modules.append(_module('mcp', 'error', 'MCP 运行期连接或错误表异常',
                                       reason=reason, last_fail=latest_err_at,
                                       extra={'services': [s.get('id') for s in enabled_rows][:10]}))
            elif len(conn_rows) == len(enabled_rows):
                modules.append(_module('mcp', 'connected',
                                       f'已启用 {len(enabled_rows)} 个服务均处于已连接状态（来自 MCPServices.view）',
                                       extra={'services': [s.get('id') for s in conn_rows][:10]}))
            elif ing_rows:
                modules.append(_module('mcp', 'connecting',
                                       f'{len(conn_rows)}/{len(enabled_rows)} 已连接，{len(ing_rows)} 个连接中',
                                       extra={'services': [s.get('id') for s in enabled_rows][:10]}))
            else:
                modules.append(_module('mcp', 'attention',
                                       f'配置启用 {len(enabled_rows)} 个服务，当前仅 {len(conn_rows)} 个已连接',
                                       extra={'services': [s.get('id') for s in enabled_rows][:10]}))
    elif configured:
        modules.append(_module('mcp', 'unknown',
                               f'命令行模式：配置了 {len(configured)} 个启用服务，无法确认此刻实时连接状态',
                               extra={'services': [item.get('id') for item in configured][:10]}))
    elif mcp_config:
        modules.append(_module('mcp', 'paused', 'MCP 配置里没有启用的服务'))
    else:
        modules.append(_module('mcp', 'unknown', '没有 MCP 配置'))

    task = _json(_role_dir(root, role) / 'long-task.json', None)
    if isinstance(task, dict) and task.get('status') and task.get('status') != 'completed':
        modules.append(_module('long_task', 'attention', 'long-task.json 里还有未完成的任务',
                               reason=f"{task.get('status')}：{_text(task.get('title'))[:80]}"))
    elif isinstance(task, dict):
        modules.append(_module('long_task', 'idle', '长期任务已完成或空闲',
                               last_ok=task.get('updated_at')))
    else:
        modules.append(_module('long_task', 'unknown', '没有长期任务记录'))

    budget_row = None
    daily = None
    unverified = False
    if hub is not None and getattr(hub, 'chat', None) is not None:
        budget_row = _guard(lambda: hub.chat.budget.category_totals(hub.chat.cfg.id))
        daily = getattr(hub.chat.budget, 'autonomy_daily', None)
        from veil.system.ledger_recovery import is_unverified
        unverified = bool(_guard(lambda: is_unverified(hub.chat.budget.store.root)))
    if unverified:
        modules.append(_module('budget', 'error', '费用账本存在待核实记录，付费请求已暂停'))
    elif isinstance(budget_row, tuple) and len(budget_row) == 2:
        spent, pending = budget_row
        modules.append(_module('budget', 'running', '来自预算账本的分类合计',
                               reason=f'今天自主活动 ¥{spent}（预留 ¥{pending}）'
                                      + (f' / 上限 ¥{daily}' if daily else '')))
    else:
        modules.append(_module('budget', 'unknown', '命令行模式：没有预算合计'))

    if hub is None:
        modules.append(_module('desktop', 'unknown', '命令行模式：服务端未运行，无法确认桌面连接'))
    else:
        seen = getattr(hub, 'last_client_seen', None)
        if isinstance(seen, (int, float)) and seen > 0:
            age = max(0.0, time.time() - seen)
            seen_dt = datetime.fromtimestamp(seen).astimezone()
            if age <= 60:
                modules.append(_module('desktop', 'connected', '桌面端近期有 /api/events 事件轮询心跳',
                                       last_ok=seen_dt))
            else:
                modules.append(_module('desktop', 'attention',
                                       f'已超过 {int(age)} 秒未收到桌面端事件轮询',
                                       last_ok=seen_dt))
        else:
            modules.append(_module('desktop', 'idle', '服务端已启动，尚未收到桌面端事件轮询'))

    return _attach_dependencies(modules)


# --------------------------------------------------------------- issues

def _issue_id(*parts):
    raw = '|'.join(_text(part) for part in parts)
    return hashlib.sha1(raw.encode('utf-8', 'ignore')).hexdigest()[:12]


def _issue(time_value, module, kind, severity, title, detail='', request_id='', run_id='',
           call_id='', confirmed=True, extra=None, stable_key=''):
    detail = redact_text(detail)[:1200]
    request_id, run_id, call_id = _text(request_id), _text(run_id), _text(call_id)
    # Ticket 432 review: a row with no structured id can only mean "happened
    # nearby", never "this exact turn"; the caller cannot override that.
    if not (request_id or run_id or call_id):
        confirmed = False
    # Some sources (MCP) have no timestamp of their own; hashing "now" would give
    # a new id on every refresh, so a copied record could not be looked up again.
    row_id = (hashlib.sha1(('stable|' + _text(stable_key)).encode('utf-8', 'ignore')).hexdigest()[:12]
              if stable_key else _issue_id(time_value, module, kind, title, request_id, run_id,
                                           call_id, detail[:120]))
    row = {'id': row_id,
           'time': _time_text(time_value), 'module': module,
           'module_label': MODULE_LABELS.get(module, module), 'kind': kind,
           'severity': severity, 'title': title, 'detail': detail,
           'request_id': request_id, 'run_id': run_id,
           'call_id': call_id, 'confirmed': bool(confirmed), 'recovery': 'unknown'}
    if extra:
        row.update(extra)
    return row


def collect_issues(root, role, hours=72, mcp_errors=None, mcp_error_times=None, now=None, limit=ISSUE_LIMIT):
    now = now or _now()
    try:
        hours = max(1, min(int(hours or 72), 24 * 30))
    except (TypeError, ValueError):
        hours = 72
    cutoff = now - timedelta(hours=hours)
    approvals = _approvals(root, role)
    issues = list(failure_issues(_rows(_role_dir(root, role) / FAILURE_LOG, 200), cutoff, _parse_time, _issue))

    for row in _rows(provider_path(root, role), 400):
        when = _parse_time(row.get('time'))
        if when is None or when < cutoff:
            continue
        request_id = _text(row.get('request_id'))
        run_id = _text(row.get('run_id'))
        status = row.get('status')
        title = ('接口返回 HTTP ' + str(status)) if isinstance(status, int) else _text(row.get('type') or '请求失败')
        if row.get('input_context_limit'):
            title += '（命中模型输入上限）'
        issues.append(_issue(when, 'model', 'model_error', 'error', title,
                             detail=row.get('detail'), request_id=request_id, run_id=run_id,
                             confirmed=bool(request_id or run_id),
                             extra={'model': row.get('model'), 'source': _text(row.get('kind')) or 'unknown',
                                    'note': '' if (request_id or run_id) else
                                            '旧记录没有关联 id，无法确认属于哪一轮'}))

    for row in _rows(tools_path(root, role), TAIL_ROWS):
        when = _parse_time(row.get('time'))
        if when is None or when < cutoff:
            continue
        state = row.get('state')
        request_id = _text(row.get('request_id'))
        run_id = _text(row.get('autonomy_run_id'))
        call_id = _text(row.get('call_id'))
        if state in ('出错', '失败'):
            issues.append(_issue(when, 'tools', 'tool_error', 'error',
                                 f"{row.get('tool')} 执行失败", detail=row.get('detail'),
                                 request_id=request_id, run_id=run_id, call_id=call_id))
        elif state == '被拒绝':
            denial = classify_denial(row, approvals)
            severity = {'pending': 'notice', 'denied': 'info', 'expired': 'info',
                        'unknown': 'notice'}.get(
                denial['code'], 'info')
            issues.append(_issue(when, 'tools', 'denial', severity,
                                 f"{row.get('tool')} 被拒绝：{denial['label']}",
                                 detail=row.get('detail'), request_id=request_id,
                                 run_id=run_id, call_id=call_id, extra={'denial': denial}))

    for row in _rows(autonomy_path(root, role), 200):
        when = _parse_time(row.get('finished_at') or row.get('started_at'))
        if when is None or when < cutoff:
            continue
        result = row.get('result')
        if result not in ('失败', '部分完成', '搁置'):
            continue
        severity = 'error' if result == '失败' else ('notice' if result == '部分完成' else 'info')
        issues.append(_issue(when, 'autonomy', 'autonomy_' + _text(result), severity,
                             f'自主活动{result}', detail=row.get('result_reason'),
                             run_id=_text(row.get('started_at')),
                             extra={'tools': (row.get('tools') or [])[:8]}))

    for row in _rows(memory_diag_path(root, role), 300):
        when = _parse_time(row.get('time'))
        if when is None or when < cutoff:
            continue
        code = _text(row.get('code'))
        if code == 'retrieval_failed':
            issues.append(_issue(when, 'memory', 'memory_retrieval', 'error',
                                 f"记忆检索在 {row.get('stage')} 阶段失败",
                                 detail=row.get('error_type'), confirmed=False))
        elif code == 'memory_tool_failed':
            issues.append(_issue(when, 'memory', 'memory_tool', 'error',
                                 f"记忆工具 {row.get('tool')} 失败",
                                 detail=row.get('error_type'), confirmed=False))
        elif code == 'provider_input_context_limit':
            issues.append(_issue(when, 'memory', 'memory_limit', 'notice',
                                 '模型输入超过上限（记忆侧记录）',
                                 detail=row.get('model'), confirmed=False))

    for row in _rows(experience_failures_path(root, role), 40):
        when = _parse_time(row.get('time'))
        if when is None or when < cutoff:
            continue
        # The failure file can hold the model's reply, the rejected draft and the
        # memory title. Only the technical labels below are allowed into a report.
        safe = ' · '.join(_text(row.get(key)) for key in
                          ('stage', 'problem', 'finish_reason', 'model') if row.get(key))
        issues.append(_issue(when, 'memory_tidy', 'experience_failed', 'error',
                             '后台记忆整理失败', detail=safe, confirmed=False))

    for row in _rows(experience_path(root, role), 80):
        if row.get('kind') != 'error':
            continue
        when = _parse_time(row.get('time'))
        if when is None or when < cutoff:
            continue
        safe = _text(row.get('reason') or row.get('detail'))
        issues.append(_issue(when, 'memory_tidy', 'experience_run_error', 'error',
                             '经历整理周期异常', detail=safe, confirmed=False))

    cons_state = _json(consolidation_state_path(root, role), {}) or {}
    if isinstance(cons_state, dict) and (
            cons_state.get('last_status') == 'error' or int(cons_state.get('consecutive_failures') or 0) > 0):
        when = _parse_time(cons_state.get('last_run_at'))
        if when and when >= cutoff:
            issues.append(_issue(when, 'consolidation', 'consolidation_error', 'error',
                                 '后台认知巩固运行失败',
                                 detail=cons_state.get('last_reason') or cons_state.get('last_status'),
                                 confirmed=False))

    sched = _json(health_scheduler_path(root, role), {}) or {}
    if isinstance(sched, dict) and sched.get('status') == 'error':
        when = _parse_time(sched.get('time'))
        if when and when >= cutoff:
            issues.append(_issue(when, 'brain_health', 'health_scheduler_error', 'error',
                                 'Brain 健康定时巡检异常',
                                 detail=f"{sched.get('error_type') or 'Error'}: {_text(sched.get('detail'))}",
                                 confirmed=False))

    status = _json(runtime_status_path(root, role), {}) or {}
    if isinstance(status, dict) and status.get('state') in ('attention', 'paused'):
        when = _parse_time(status.get('time'))
        if when and when >= cutoff:
            issues.append(_issue(when, 'runtime', 'runtime_attention',
                                 'error' if status.get('state') == 'paused' else 'notice',
                                 f"运行安全摘要：{status.get('module')} {status.get('code')}",
                                 detail=status.get('action'), confirmed=False,
                                 extra={'classification': status.get('classification')}))

    checkpoint = _json(checkpoint_path(root, role), {}) or {}
    for item in (checkpoint.get('evidence') or []) if isinstance(checkpoint, dict) else []:
        if not isinstance(item, dict) or item.get('state') != '结果未知':
            continue
        when = _parse_time(item.get('time'))
        if when is None or when < cutoff:
            continue
        issues.append(_issue(when, 'tools', 'unknown_side_effect', 'attention',
                             f"{item.get('tool')} 的结果没有确认",
                             detail='副作用可能已经发生；程序已阻止自动重试。', confirmed=False,
                             extra={'note': '需要先核对目标，再决定是否重试'}))

    crash = _guard(lambda: service_error_path(root).read_text(encoding='utf-8').strip())
    tb_tail = _guard(lambda: service_traceback_path(root).read_text(encoding='utf-8').strip())
    if crash:
        when = _guard(lambda: datetime.fromtimestamp(
            service_error_path(root).stat().st_mtime).astimezone())
        if when and when >= cutoff:
            detail_text = crash[:500]
            note = '只有一行摘要；完整 traceback 没有保存'
            if tb_tail:
                detail_text = f'{crash[:300]}\n{tb_tail[-600:]}'
                note = '已保留脱敏 traceback 末尾栈帧（web_service_traceback.txt）'
            issues.append(_issue(when, 'chat', 'crash', 'error', '服务上一次异常退出',
                                 detail=detail_text, confirmed=False,
                                 extra={'note': note}))

    if isinstance(mcp_errors, dict):
        error_times = mcp_error_times if isinstance(mcp_error_times, dict) else {}
        for service_id, message in mcp_errors.items():
            raw_time = error_times.get(service_id)
            parsed_time = _parse_time(raw_time) if raw_time else None
            if parsed_time is not None and parsed_time < cutoff:
                continue
            # Keep empty time when no original timestamp exists so callers never
            # mistake refresh time for the event time.
            extra_fields = {'note': '只在本次运行内有效，重启后这条就没有了'}
            if parsed_time is None:
                extra_fields['observed_at'] = now.isoformat(timespec='seconds')
            issues.append(_issue(parsed_time or '', 'mcp', 'mcp_error', 'error',
                                 f'MCP 服务 {service_id} 出错', detail=message, confirmed=False,
                                 stable_key=f'mcp|{service_id}|{_text(message)}',
                                 extra=extra_fields))

    # Rows without their own time (MCP) still belong at the top: sort by when we
    # observed them, while the row keeps saying "time unknown".
    issues.sort(key=lambda row: row.get('time') or row.get('observed_at') or '', reverse=True)
    return issues[:limit]


def _recovery(issue, contexts):
    """Only a later success on the same id counts as recovered; time is not enough."""
    when = _parse_time(issue.get('time'))
    if when is None:
        return 'unknown'
    request_id = issue.get('request_id')
    if issue.get('module') == 'model' and request_id:
        for row in contexts:
            if _text(row.get('request_id')) != request_id:
                continue
            row_time = _parse_time(row.get('time'))
            response = row.get('usage_status') == 'reported' or (
                row.get('kind') == 'tool_step_context' and row.get('latency_seconds') is not None
                and row.get('usage_status') not in ('preflight', 'untrusted'))
            if row_time and row_time > when and row.get('sent') and not row.get('error') and response:
                return 'confirmed'
    return 'unknown'


def recent_issues(root, role, hours=72, mcp_errors=None, mcp_error_times=None, limit=ISSUE_LIMIT):
    """One timeline with the recovery verdict already attached."""
    rows = collect_issues(root, role, hours=hours, mcp_errors=mcp_errors,
                          mcp_error_times=mcp_error_times, limit=limit)
    contexts = _rows(context_path(root, role), 200)
    for row in rows:
        row['recovery'] = _recovery(row, contexts)
    return rows


def recovery_and_actions(root, role, hub=None, issues=None, config=None, modules=None):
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

    mcp_obj = getattr(getattr(hub, 'chat', None), 'mcp_services', None) if hub is not None else None
    mcp_recovered = _guard(lambda: dict(getattr(mcp_obj, 'recovered', {}) or {})) or {}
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

    exp_obj = getattr(getattr(hub, 'chat', None), 'experience', None) if hub is not None else None
    exp_status = _guard(lambda: exp_obj.status()) if exp_obj is not None else None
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

    runtime_row = _json(runtime_status_path(root, role), {}) or {}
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
        denied_tools = _rows(tools_path(root, role), 400)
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

    checkpoint = _json(checkpoint_path(root, role), {}) or {}
    for item in (checkpoint.get('evidence') or []) if isinstance(checkpoint, dict) else []:
        if isinstance(item, dict) and item.get('state') == '结果未知':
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
    chats = _rows(chat_path(root, role), 2000)
    tools = _rows(tools_path(root, role), TAIL_ROWS)
    contexts = _rows(context_path(root, role), 400)
    recalls = _rows(_role_dir(root, role) / 'recall-diagnostics.jsonl', 400)
    autonomy = _rows(autonomy_path(root, role), 200)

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
            'traceback': redact_text(_guard(lambda: service_traceback_path(root).read_text(encoding='utf-8').strip()[-600:]) or '')}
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


def overview(root, role, hub=None, inventory=None, hours=72):
    mcp_errors = {}
    mcp_error_times = {}
    if hub is not None:
        mcp_obj = getattr(getattr(hub, 'chat', None), 'mcp_services', None)
        mcp_errors = _guard(lambda: dict(getattr(mcp_obj, 'errors', {}) or {})) or {}
        mcp_error_times = _guard(lambda: dict(getattr(mcp_obj, 'error_times', {}) or {})) or {}
    config = config_findings(inventory, chat=getattr(hub, 'chat', None),
                             mcp_errors=mcp_errors) if hub is not None else []
    issues = recent_issues(root, role, hours=hours, mcp_errors=mcp_errors,
                           mcp_error_times=mcp_error_times)
    denials = {}
    for issue in issues:
        if issue.get('kind') == 'denial' and issue.get('denial'):
            key = issue['denial']['code']
            denials[key] = denials.get(key, 0) + 1
    attention = [issue for issue in issues
                 if issue.get('severity') in ('error', 'attention') and issue.get('recovery') != 'confirmed']
    try:
        hours = max(1, min(int(hours or 72), 24 * 30))
    except (TypeError, ValueError):
        hours = 72
    bh_settings, bh_latest, bh_sched = _brain_health_snapshot(root, role)
    brain_health_card = {
        'enabled': bool(bh_settings.get('enabled', True)),
        'schedule': bh_settings.get('schedule') or 'daily_night',
        'scanned_at': bh_latest.get('scanned_at') if isinstance(bh_latest, dict) else '',
        'summary': (bh_latest.get('summary') or {}) if isinstance(bh_latest, dict) else None,
        'incomplete': bool(bh_latest.get('incomplete')) if isinstance(bh_latest, dict) else False,
        'scheduler': bh_sched,
    }
    modules = module_states(root, role, hub=hub)
    return {'generated_at': _now().isoformat(timespec='seconds'), 'character': role,
            'service': service_info(root, role, hub),
            'modules': modules,
            'dependencies': MODULE_DEPENDENCIES,
            'brain_health': brain_health_card,
            'recovery': recovery_and_actions(root, role, hub=hub, issues=issues, config=config, modules=modules),
            'config': config, 'issues': issues[:60],
            'counts': {'issues': len(issues), 'attention': len(attention), 'denials': denials,
                       'errors': sum(1 for issue in issues if issue.get('severity') == 'error')},
            'attention': attention[:10], 'hours': hours}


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


# --------------------------------------------------------------- report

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


def _report_header(service, now):
    memory = service.get('memory') or {}
    mem = (f"{memory.get('percent')}%（可用 {_gb(memory.get('free'))} / 共 {_gb(memory.get('total'))}）"
           if memory.get('percent') is not None else '未知')
    uptime = service.get('uptime_seconds')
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


def report_text(root, role, hub=None, inventory=None, hours=72, issue_id=''):
    """Plain text for the clipboard: no chat text, no memory text, no API key."""
    now = _now()
    if hub is not None:
        data = overview(root, role, hub=hub, inventory=inventory, hours=hours)
        service = data['service']
    else:
        snapshot = _json(snapshot_path(root, role), {})
        data = snapshot if isinstance(snapshot, dict) else {}
        # The command line is also used when the service died: never trust an old
        # snapshot for "what went wrong", always re-read the ledgers for issues.
        data['issues'] = recent_issues(root, role, hours=hours)
        if not data.get('modules'):
            data['modules'] = module_states(root, role)
        if not data.get('config'):
            data['config'] = [{'id': 'config-unknown', 'level': 'unknown',
                               'title': '配置校验需要服务运行',
                               'detail': '命令行模式下读不到工具清单和模型配置。',
                               'evidence': '没有运行中的服务', 'hint': '服务起来后打开诊断页，或在服务内生成报告。'}]
        service = data.get('service') if isinstance(data.get('service'), dict) else service_info(root, role)

    blocks = [_report_header(service, now)]
    if hub is None and data.get('generated_at'):
        blocks.append(f"（模块与配置来自服务运行时的最后一次快照：{data['generated_at']}）")

    if issue_id:
        pool = data.get('issues') or []
        issue = next((item for item in pool
                      if isinstance(item, dict) and item.get('id') == issue_id), None)
        if issue is None and hub is not None:
            mcp_obj = getattr(getattr(hub, 'chat', None), 'mcp_services', None)
            mcp_errors = _guard(lambda: dict(getattr(mcp_obj, 'errors', {}) or {})) or {}
            mcp_error_times = _guard(lambda: dict(getattr(mcp_obj, 'error_times', {}) or {})) or {}
            issue = next((item for item in recent_issues(
                root, role, hours=hours, mcp_errors=mcp_errors, mcp_error_times=mcp_error_times)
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

    cfg = getattr(getattr(hub, 'chat', None), 'cfg', None) if hub is not None else None
    blocks.append('\n[7] 维护入口\n' + '\n'.join(
        f"  {item['name']}：{item.get('url') or item.get('hint') or ''}"
        for item in links(root, role, cfg)))

    rec = data.get('recovery') if isinstance(data.get('recovery'), dict) else recovery_and_actions(
        root, role, hub=hub, issues=issues, config=config, modules=modules)
    auto_lines = [f"  - [自动恢复] {item.get('module')} · {item.get('title')}：{item.get('detail')}"
                  for item in (rec.get('auto_recovered') or [])[:10]]
    manual_lines = [f"  - [待人工] {item.get('module')} · {item.get('title')}：{item.get('detail')}"
                    for item in (rec.get('manual_actions') or [])[:12]]
    rec_lines = auto_lines + manual_lines
    blocks.append('\n[8] 自动恢复与待人工处理\n' + ('\n'.join(rec_lines) if rec_lines else '  暂无自动恢复或待人工处理项'))

    blocks.append('\n—— 这段可直接发给维护 agent；不含聊天正文、记忆正文和 API Key ——')
    return redact_text('\n'.join(blocks))


def write_snapshot(root, role, data):
    try:
        path = snapshot_path(root, role)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + '.tmp')
        temporary.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding='utf-8')
        os.replace(temporary, path)
        return True
    except OSError:
        return False


def snapshot_if_stale(root, role, data):
    try:
        path = snapshot_path(root, role)
        if path.is_file() and time.time() - path.stat().st_mtime < SNAPSHOT_MAX_AGE:
            return False
    except OSError:
        pass
    return write_snapshot(root, role, data)


def main(argv=None):
    parser = argparse.ArgumentParser(description='VEIL 诊断报告（只读，可在服务停止后运行）')
    parser.add_argument('--data-root', default='data')
    parser.add_argument('--role', default='peter')
    parser.add_argument('--hours', type=int, default=72)
    parser.add_argument('--issue', default='', help='只输出这一条问题的详情')
    parser.add_argument('--json', action='store_true', help='输出 JSON 而不是文本')
    args = parser.parse_args(argv)
    if args.json:
        snapshot = _json(snapshot_path(args.data_root, args.role), {})
        data = snapshot if isinstance(snapshot, dict) else {}
        data['issues'] = collect_issues(args.data_root, args.role, hours=args.hours)
        print(json.dumps(data, ensure_ascii=False, indent=1))
        return 0
    print(report_text(args.data_root, args.role, hours=args.hours, issue_id=args.issue))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
