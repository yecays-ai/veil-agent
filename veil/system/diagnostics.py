"""Read-only developer diagnostics for VEIL.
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
from collections import Counter
import hashlib
import json
import time
from datetime import datetime, timedelta
from pathlib import Path
from veil.autonomy.phone_push import FAILURE_LOG, failure_issues
from veil.brain.content_safety import redact_text
from veil.paths import atomic_write_bytes
from veil.system.diagnostic_report import (
    AUTONOMY_LOG, CONSOLIDATION_STATE, CONTEXT_LOG, EXPERIENCE_LOG,
    MEMORY_DIAGNOSTICS, PROVIDER_LOG, TOOLS_LOG,
    _approval_state, _approvals as _approvals, _guard, _json, _now, _parse_time, _state_files,
    _dir_size as _dir_size, _git_info as _git_info,
    _role_dir, _rows, _text, _time_text, format_report, provider_path as provider_path,
    recovery_and_actions, service_error_path, service_info, trace as trace, valid_id as valid_id,
)

SNAPSHOT_NAME = 'diagnostics-snapshot.json'
SNAPSHOT_MAX_AGE = 300
ISSUE_LIMIT = 200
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
    'memory_admin': '整理记忆',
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


_DENIAL_PHRASE_RULES = (
    ('denied', 'explicit', '你已拒绝', '文案：{phrase}',
     ('lan did not approve', 'did not approve', 'not approved', 'lan rejected')),
    ('safety', 'replay', '安全护栏', '文案：副作用结果未确认时禁止重放',
     ('do not replay it automatically', 'already completed, rejected, stopped')),
    ('safety', 'loop', '安全护栏', '文案：重复调用上限', ('tool call history exceeded',)),
    ('safety', 'rule', '安全护栏', '文案：数据不作为指令', ('data, not instructions',)),
    ('safety', 'rule', '安全护栏', '文案：必须先只读确认再动手', ('first use a read-only tool',)),
    ('safety', 'replay', '安全护栏', '文案：上一次副作用结果未确认', ('the previous side-effect operation',)),
)
_DENIAL_GROUP_RULES = (
    ('policy', 'state', '规则阻止', '文案：',
     ('does not exist', 'changed or its version', 'old_text appears', 'memory changed',
      'version does not match', 'stale')),
    ('args', 'arguments', '参数错误', '文案：',
     ('arguments are not a valid json object', 'invalid tool arguments', 'arguments are invalid',
      'does not accept arguments', 'parameters are invalid', '参数无效', 'nothing was sent',
      'nothing was changed', 'no sticker', 'requires non-empty', 'must be ', 'must match',
      'must contain', 'provide ', 'cannot be empty', 'is not a valid', 'invalid ', 'too long',
      'too short', 'is required', 'must include', 'use 1-200 characters', 'no such pack',
      'importance and pinned apply only', 'apply only to')),
    ('policy', 'rule', '规则阻止', '文案：',
     ('repository-relative path', 'without traversal', 'not allowed', 'permission', 'protected',
      'sandbox', 'outside', 'may move only between')),
    ('policy', 'limit', '规则阻止', '文案：',
     ('scheduled time must be', 'may send at', 'daily limit', 'too many', 'exceeded',
      'preview limit', '两分钟内', 'character limit', 'evidence limit', 'exceeds the')),
    ('policy', 'unavailable', '规则阻止', '文案：',
     ('is unavailable', 'are unavailable', 'is disabled', 'not available', 'no safe lab folder',
      'managed through the mcp service', 'is not available here', 'service is not running')),
)



def _clamp_hours(hours):
    try:
        return max(1, min(int(hours or 72), 24 * 30))
    except (TypeError, ValueError):
        return 72


def _denial_row(detail, approval):
    text = _text(detail)
    lowered = text.casefold()

    if approval is not None:
        status = _approval_state(approval)
        if status == 'pending':
            return ('pending', 'waiting', '等你批准',
                    '待批准记录里同一次唤醒（run_id 相同）仍在等你', 'exact')
        if status == 'expired':
            return ('expired', 'expired', '批准已过期',
                    '待批准记录里同一次唤醒（run_id 相同）已过截止时间', 'exact')
        if status in ('denied', 'revoked'):
            revoked = status == 'revoked'
            return ('denied', 'explicit', '已撤销' if revoked else '你已拒绝',
                    f'待批准记录里同一次唤醒（run_id 相同）{"已被撤销" if revoked else "被你拒绝"}', 'exact')

    if lowered.startswith('lan is not asked during your own autonomous activity'):
        return ('pending', 'waiting', '等你批准',
                '文案说明"自主活动里不会问你"，且没有找到待批准记录（启发式）', 'heuristic')
    for code, subclass, label, evidence, phrases in _DENIAL_PHRASE_RULES:
        for phrase in phrases:
            if phrase in lowered:
                return (code, subclass, label,
                        evidence.format(phrase=phrase) if '{phrase}' in evidence else evidence,
                        'heuristic')
    if 'isolated public browser step' in lowered:
        return ('unknown', '', '未分类',
                '这条记录的详情被活动摘要覆盖，真实原因没有保留（旧记录）', 'none')
    # State conflicts come before generic validation: "memory does not exist" is
    # about data that moved, not about arguments the model typed wrong.
    for code, subclass, label, evidence, phrases in _DENIAL_GROUP_RULES:
        for phrase in phrases:
            if phrase in lowered:
                return (code, subclass, label, evidence + phrase, 'heuristic')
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
    run_id = _text(row.get('autonomy_run_id'))
    approval = next((a for a in approvals or [] if run_id and _text(a.get('run_id')) == run_id), None)
    code, subclass, label, evidence, confidence = _denial_row(row.get('detail'), approval)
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


def _finding(fid, level, title, detail, evidence, hint, **extra):
    return {'id': fid, 'level': level, 'title': title, 'detail': detail,
            'evidence': evidence, 'hint': hint, **extra}


def config_findings(inventory, chat=None, mcp_errors=None):
    """Configuration checks that never make a model call."""
    findings = []
    if isinstance(inventory, dict):
        rows = inventory.get('rows') if isinstance(inventory.get('rows'), list) else []
        by_tool = {row.get('tool'): row for row in rows if isinstance(row, dict)}
        budget = inventory.get('budget') if isinstance(inventory.get('budget'), dict) else {}
        over = inventory.get('over') if isinstance(inventory.get('over'), list) else []
        always_over = False
        for item in over:
            if not isinstance(item, dict):
                continue
            if item.get('kind') == 'always_on':
                always_over = True
                findings.append(_finding(
                    'budget-always-on', 'warning', '一直带着的工具超出总预算',
                    f"{_kb(item.get('bytes'))} / 上限 {_kb(item.get('limit'))}",
                    'Hub 工具清单的 over 列表（每轮真实请求的组装结果）',
                    '把不常用的工具移进组；预算数字只有你同意才能改。'))
                continue
            group = _text(item.get('group'))
            members = [name for name, row in by_tool.items()
                       if isinstance(row, dict) and row.get('group') == group]
            size, limit = int(item.get('bytes') or 0), int(item.get('limit') or 0)
            findings.append(_finding(
                'budget-group-' + group, 'warning',
                f"「{GROUP_LABELS.get(group, group)}」这一组工具说明超出预算",
                f"{_kb(size)} / 上限 {_kb(limit)}" + (f"，超出 {_kb(size - limit)}" if size > limit else ''),
                'Hub 工具清单的 over 列表（每轮真实请求的组装结果）',
                f"这一组里有 {len(members)} 个工具；可以拆组或缩短说明（预算数字只有你同意才能改）。",
                group=group, group_label=GROUP_LABELS.get(group, group),
                tools=sorted(members)[:20], bytes=size, limit=limit))
        always_on, limit = inventory.get('always_on_bytes'), budget.get('always_on')
        if isinstance(always_on, int) and isinstance(limit, int) and limit > 0 and not always_over:
            ratio = always_on / limit
            if ratio >= 0.9:
                findings.append(_finding(
                    'budget-always-on-near', 'notice', '一直带着的工具已经接近总预算',
                    f'{_kb(always_on)} / 上限 {_kb(limit)}（{ratio * 100:.1f}%）',
                    'Hub 工具清单的 always_on_bytes 与 budget',
                    '再加常驻工具就会超；先考虑放进组。'))
    else:
        findings.append(_finding(
            'budget-unknown', 'unknown', '工具预算还没算过',
            '本次启动后还没有发生过一次真实请求，工具清单尚未生成。',
            'Chat.tool_inventory_snapshot 为空', '发一句话（或让自主活动跑一次）后再看。'))

    cfg = getattr(chat, 'cfg', None) if chat is not None else None
    provider = getattr(cfg, 'provider', None) if cfg is not None else None
    if isinstance(provider, dict):
        env_name = provider.get('api_key_env')
        from dotenv import dotenv_values
        from veil.core.runtime_env import env_file
        values = _guard(lambda: dotenv_values(env_file(cfg), interpolate=False, encoding='utf-8-sig')) or {}
        if isinstance(env_name, str) and env_name and not (values.get(env_name) or '').strip():
            findings.append(_finding(
                'model-key-missing', 'error', '模型接口的钥匙没有配好',
                f".env 中 {env_name} 未配置（模型 {provider.get('model')}）",
                '当前实例 .env（仅检查是否配置，不显示钥匙内容）', '在 .env 里补上后重启服务。'))
        if not provider.get('model') or not provider.get('base_url'):
            findings.append(_finding(
                'model-config-invalid', 'error', '模型配置不完整', '缺少 model 或 base_url。',
                'character.toml 的 [providers.*]', '在设置页重新选择模型。'))

    if isinstance(mcp_errors, dict):
        for service_id, message in sorted(mcp_errors.items()):
            findings.append(_finding(
                'mcp-' + _text(service_id), 'error', f'MCP 服务 {service_id} 出错',
                _text(message)[:300], 'MCP 运行期错误表（只存在于本次运行，重启后丢失）',
                '到 MCP 页点停用再启用重试。'))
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
    if hub is not None:
        from veil.brain.brain_p4_api import consolidation_status
        res = _guard(lambda: consolidation_status(hub, runs_limit=1))
        if isinstance(res, dict) and res.get('available'):
            return res
    from veil.brain import consolidation_state
    base = _role_dir(root, role)
    settings_path, state_path = base / 'cognitive-consolidation.json', base / CONSOLIDATION_STATE
    raw_settings = _json(settings_path, None)
    if not isinstance(raw_settings, dict) and not isinstance(_json(state_path, None), dict):
        return None
    settings = consolidation_state.settings_from(raw_settings if isinstance(raw_settings, dict) else {})
    state = consolidation_state.load_state(state_path)
    enabled = bool(settings.get('enabled', False))
    state['code'] = 'active' if enabled else 'disabled'
    state['status_text'] = '已启用（离线状态）' if enabled else '已关闭（默认关闭）'
    return {'available': True, 'offline': True, 'effective': state}


def _consolidation_failure(cons):
    eff = (cons or {}).get('effective') or {}
    return eff, eff.get('last_status') == 'error' or int(eff.get('consecutive_failures') or 0) > 0


def _brain_health_module(snapshot, now):
    bh_settings, bh_latest, bh_sched = snapshot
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


def _live_module_facts(hub):
    if hub is None:
        return {}
    chat = getattr(hub, 'chat', None)
    autonomy, glance, activity = (getattr(hub, name, None) for name in ('autonomy', 'glance', 'activity'))
    exp = getattr(chat, 'experience', None)
    mcp = getattr(chat, 'mcp_services', None)
    budget = getattr(chat, 'budget', None)
    from veil.system.ledger_recovery import is_unverified
    return {
        'ready': getattr(hub, 'ready', False), 'stopped': getattr(hub, 'stopped', False),
        'started_at': getattr(hub, 'started_at', None), 'seen': getattr(hub, 'last_client_seen', None),
        'memory': getattr(chat, 'memory', None), 'experience': _guard(lambda: exp.status()) if exp is not None else None,
        'autonomy': (_guard(lambda: autonomy.status()) or {}) if autonomy is not None else {},
        'glance': (_guard(lambda: glance.status()) or {}) if glance is not None else {},
        'enabled': _guard(lambda: activity.enabled()) if activity else None,
        'mcp': _guard(lambda: mcp.view()) if mcp is not None else None,
        'mcp_errors': _guard(lambda: dict(getattr(mcp, 'errors', {}) or {})) or {},
        'mcp_error_times': _guard(lambda: dict(getattr(mcp, 'error_times', {}) or {})) or {},
        'mcp_recovered': _guard(lambda: dict(getattr(mcp, 'recovered', {}) or {})) or {},
        'daily': getattr(budget, 'autonomy_daily', None),
        'budget': _guard(lambda: budget.category_totals(chat.cfg.id)) if budget else None,
        'budget_root': getattr(getattr(budget, 'store', None), 'root', None),
        'budget_unverified': bool(_guard(lambda: is_unverified(budget.store.root))) if budget else False,
    }


def _diagnostic_history(root, role, *, overview=False):
    base = _role_dir(root, role)
    return {TOOLS_LOG: _rows(base / TOOLS_LOG), PROVIDER_LOG: _rows(base / PROVIDER_LOG, 400),
            CONTEXT_LOG: _rows(base / CONTEXT_LOG, 400 if overview else 200),
            AUTONOMY_LOG: _rows(base / AUTONOMY_LOG, 200),
            MEMORY_DIAGNOSTICS: _rows(base / MEMORY_DIAGNOSTICS, 300),
            EXPERIENCE_LOG: _rows(base / EXPERIENCE_LOG, 80)}


def _budget_state(budget_row, daily, unverified):
    if unverified:
        return _module('budget', 'error', '费用账本存在待核实记录，付费请求已暂停')
    if isinstance(budget_row, tuple) and len(budget_row) == 2:
        spent, pending = budget_row
        return _module('budget', 'running', '来自预算账本的分类合计',
                               reason=f'今天自主活动 ¥{spent}（预留 ¥{pending}）'
                                      + (f' / 上限 ¥{daily}' if daily else ''))
    return _module('budget', 'unknown', '命令行模式：没有预算合计')


def _chat_state(live):
    if not live:
        return _module('chat', 'unknown', '命令行模式：没有运行中的服务可读')
    if live['stopped']:
        return _module('chat', 'paused', 'Hub.stopped 为真')
    extra = {'started_at': _time_text(live['started_at'])}
    if live['ready']:
        return _module('chat', 'running', 'Hub.ready 为真', extra=extra)
    return _module('chat', 'attention', 'Hub 已启动但还没进入等待输入状态', extra=extra)


def _model_module(contexts, providers):
    last_ok = _latest(contexts, lambda row: bool(row.get('sent')) and
                      row.get('usage_status') not in ('preflight', 'untrusted'))
    last_fail = _latest(providers, lambda row: True)
    if last_fail and (last_ok is None or last_fail[0] > last_ok[0]):
        return _module('model', 'error', 'provider-errors.jsonl 的最新一条晚于最近一次成功',
                               reason=(_text(last_fail[1].get('status')) or
                                       _text(last_fail[1].get('type')))[:80],
                               last_ok=last_ok[0] if last_ok else None, last_fail=last_fail[0])
    elif last_ok:
        return _module('model', 'observed', 'context-log.jsonl 最近有已发送并计量的请求（历史证据，不代表远端此刻在线）',
                               last_ok=last_ok[0])
    return _module('model', 'unknown', '没有可用的请求记录')


def _memory_module(tools, memory_diag, memory_live):
    memory_ok = _latest(tools, lambda row: row.get('tool') in MEMORY_TOOLS and row.get('state') == '成功')
    memory_fail = _latest(memory_diag, lambda row: _text(row.get('code')).startswith('retrieval') or
                          row.get('code') in ('memory_tool_failed', 'provider_input_context_limit'))
    if memory_fail and (memory_ok is None or memory_fail[0] > memory_ok[0]):
        return _module('memory', 'error',
                               'memory/_agent/diagnostics.jsonl 的最新失败晚于最近一次成功',
                               reason=(f"{memory_fail[1].get('code')} · "
                                       f"{_text(memory_fail[1].get('stage'))} · "
                                       f"{_text(memory_fail[1].get('error_type'))}")[:120],
                               last_ok=memory_ok[0] if memory_ok else None, last_fail=memory_fail[0])
    elif memory_ok:
        return _module('memory', 'observed', 'tools.jsonl 最近有成功的记忆工具调用（历史证据）',
                               last_ok=memory_ok[0])
    elif memory_live is not None:
        return _module('memory', 'idle', '记忆模块已挂载，尚无记忆工具调用记录')
    return _module('memory', 'unknown', '没有记忆调用记录')


def _experience_module(experience, exp_status):
    status = exp_status if isinstance(exp_status, dict) else {}
    last = status.get('last')
    last = last if isinstance(last, dict) else {}
    recovery = status.get('recovery') or {}
    review, source = (int(recovery.get(key) or 0) for key in ('needs-review', 'needs-source'))
    when, row = _latest(experience, lambda _: True) or (None, {})
    kind = row.get('kind')
    if status.get('enabled') is False:
        return _module('memory_tidy', 'paused', '经历整理开关是关的',
                       last_ok=last.get('time') if last.get('kind') == 'checkpoint' else None)
    if kind == 'error':
        return _module('memory_tidy', 'error', 'experience-memory.jsonl 最新一条是 error',
                       reason=redact_text(row.get('reason') or row.get('detail'))[:120], last_fail=when)
    if review + source:
        return _module('memory_tidy', 'attention', f'recovery-state 有 {review + source} 条待人工处理记录',
                       reason=f'待人工审核 {review} 条 · 待补来源 {source} 条',
                       last_ok=when if kind == 'checkpoint' else None)
    if kind == 'budget':
        return _module('memory_tidy', 'paused', '今天的整理预算已用完', last_fail=when)
    if kind == 'checkpoint':
        summary = f"写入 {last.get('written', 0)} · 更新 {last.get('updated', 0)}" if last else ''
        return _module('memory_tidy', 'observed', 'experience-memory.jsonl 最新一条是 checkpoint（历史结果）',
                       reason=summary, last_ok=when)
    if status.get('enabled') and status.get('available'):
        return _module('memory_tidy', 'idle', '经历整理已启用，等待下一次增量触发')
    return _module('memory_tidy', 'unknown', '没有整理记录')


def _consolidation_module(cons):
    if not isinstance(cons, dict) or not cons.get('available'):
        return _module('consolidation', 'unknown', '没有认知巩固配置或运行记录')
    eff, failed = _consolidation_failure(cons)
    code, last_ok = eff.get('code'), eff.get('last_success_at')
    if failed:
        evidence = '认知巩固最近一次运行失败' if eff.get('last_status') == 'error' else '认知巩固存在连续失败'
        return _module('consolidation', 'error', evidence, reason=redact_text(eff.get('last_reason') or '')[:120],
                       last_ok=last_ok, last_fail=eff.get('last_run_at'))
    if code in ('disabled', 'paused_budget_zero', 'budget_exhausted'):
        state, evidence = 'paused', '来自认知巩固设置/预算状态'
    elif code == 'running':
        state, evidence = 'running', '认知巩固后台正在运行'
    elif last_ok:
        state, evidence = 'observed', '认知巩固已启用且有成功运行记录'
    else:
        state, evidence = 'idle', '认知巩固已启用，尚无运行记录'
    return _module('consolidation', state, evidence, reason=_text(eff.get('status_text'))[:120], last_ok=last_ok)


def _autonomy_module(autonomy, enabled, autonomy_status, now):
    last = autonomy[-1] if autonomy else {}
    last_ok = next((row.get('finished_at') for row in reversed(autonomy) if row.get('result') != '失败'), None)
    if enabled is False:
        return _module('autonomy', 'paused', '自主活动开关是关的', last_ok=last_ok)
    next_at = _parse_time(autonomy_status.get('next_wake_at'))
    if next_at and now > next_at + timedelta(minutes=10):
        return _module('autonomy', 'attention', '下次唤醒时间已经过了，但没有新的活动记录（推断，未经确认）',
                       reason=f"下次唤醒 {next_at.isoformat(timespec='minutes')}，没有新记录", last_ok=last_ok)
    extra = {'next_wake_at': _time_text(next_at)}
    reason = redact_text(last.get('result_reason'))
    if last.get('result') == '失败':
        return _module('autonomy', 'error', 'autonomy.jsonl 最近一次活动结果为失败', reason=reason[:100],
                       last_ok=last_ok, last_fail=last.get('finished_at') or last.get('started_at'), extra=extra)
    detail = f"上次 {last.get('result')}：{reason[:80]}" if last else '等待下一次唤醒'
    if enabled is True:
        return _module('autonomy', 'running', '自主活动调度已启用', reason=detail, last_ok=last_ok, extra=extra)
    if last:
        return _module('autonomy', 'observed', 'autonomy.jsonl 有历史活动记录（服务状态未确认）',
                       reason=detail, last_ok=last_ok)
    return _module('autonomy', 'unknown', '没有活动记录', extra=extra)


def _glance_module(tools, glance_status):
    last = next((row for row in reversed(tools) if _text(row.get('autonomy_run_id')).startswith('glance:')), None)
    enabled = glance_status.get('glance_enabled')
    if enabled is True:
        state, evidence = 'running', '瞄一眼已在运行控制器中启用'
    elif enabled is False:
        state, evidence = 'paused', '瞄一眼开关是关的'
    elif last:
        state, evidence = 'observed', 'tools.jsonl 有历史瞄一眼调用（服务状态未确认）'
    else:
        return _module('glance', 'unknown', '没有瞄一眼记录')
    return _module('glance', state, evidence, last_ok=last and last.get('time'))


def _tools_module(tools):
    tool_fail = _latest(tools, lambda row: row.get('state') in ('出错', '失败'))
    tool_ok = _latest(tools, lambda row: row.get('state') == '成功')
    if tool_fail and (tool_ok is None or tool_fail[0] > tool_ok[0]):
        return _module('tools', 'error', 'tools.jsonl 的最新失败晚于最近一次成功',
                               reason=f"{tool_fail[1].get('tool')}："
                                      f"{redact_text(tool_fail[1].get('detail'))[:80]}",
                               last_ok=tool_ok[0] if tool_ok else None, last_fail=tool_fail[0])
    elif tool_ok:
        return _module('tools', 'observed', 'tools.jsonl 最近有成功的调用（历史证据）', last_ok=tool_ok[0])
    return _module('tools', 'unknown', '没有工具调用记录')


def _mcp_module(mcp_config, mcp_view, mcp_errors, mcp_error_times):
    if not isinstance(mcp_view, dict):
        services = mcp_config.get('services') if isinstance(mcp_config, dict) else None
        configured = [item for item in services if isinstance(item, dict) and item.get('enabled')] if isinstance(services, list) else []
        if configured:
            return _module('mcp', 'unknown', f'配置了 {len(configured)} 个启用服务，无法确认此刻实时连接状态',
                           extra={'services': [item.get('id') for item in configured][:10]})
        return (_module('mcp', 'paused', 'MCP 配置里没有启用的服务') if mcp_config
                else _module('mcp', 'unknown', '没有 MCP 配置'))
    enabled = [row for row in mcp_view.get('services') or [] if row.get('enabled')]
    if not mcp_view.get('enabled') or not enabled:
        return _module('mcp', 'paused', 'MCP 总开关已关或没有启用的服务')
    extra = {'services': [row.get('id') for row in enabled[:10]]}
    errors = [row for row in enabled if row.get('status') == 'error']
    if mcp_errors or errors:
        timestamps = (row.get('error_at') or mcp_error_times.get(row.get('id')) for row in errors)
        latest = max((t for raw in timestamps if (t := _parse_time(raw)) is not None), default=None)
        reason = '；'.join(f"{row.get('id')}: {redact_text(row.get('error') or mcp_errors.get(row.get('id')))[:60]}"
                          for row in errors[:3]) or '；'.join(
            f'{key}: {redact_text(value)[:60]}' for key, value in list(mcp_errors.items())[:3])
        return _module('mcp', 'error', 'MCP 运行期连接或错误表异常', reason=reason, last_fail=latest, extra=extra)
    connected = sum(row.get('status') == 'connected' for row in enabled)
    connecting = sum(row.get('status') == 'connecting' for row in enabled)
    if connected == len(enabled):
        return _module('mcp', 'connected', f'已启用 {len(enabled)} 个服务均处于已连接状态（来自 MCPServices.view）', extra=extra)
    if connecting:
        return _module('mcp', 'connecting', f'{connected}/{len(enabled)} 已连接，{connecting} 个连接中', extra=extra)
    return _module('mcp', 'attention', f'配置启用 {len(enabled)} 个服务，当前仅 {connected} 个已连接', extra=extra)


def _long_task_module(task):
    if isinstance(task, dict) and task.get('status') and task.get('status') != 'completed':
        return _module('long_task', 'attention', 'long-task.json 里还有未完成的任务',
                               reason=f"{task.get('status')}：{_text(task.get('title'))[:80]}")
    elif isinstance(task, dict):
        return _module('long_task', 'idle', '长期任务已完成或空闲',
                               last_ok=task.get('updated_at'))
    return _module('long_task', 'unknown', '没有长期任务记录')


def _desktop_module(live, now):
    if not live:
        return _module('desktop', 'unknown', '命令行模式：服务端未运行，无法确认桌面连接')
    seen = live['seen']
    if not isinstance(seen, (int, float)) or seen <= 0:
        return _module('desktop', 'idle', '服务端已启动，尚未收到桌面端事件轮询')
    seen_dt = datetime.fromtimestamp(seen).astimezone()
    age = max(0.0, (now - seen_dt).total_seconds())
    if age <= 60:
        return _module('desktop', 'connected', '桌面端近期有 /api/events 事件轮询心跳', last_ok=seen_dt)
    return _module('desktop', 'attention', f'已超过 {int(age)} 秒未收到桌面端事件轮询', last_ok=seen_dt)


def _issue(time_value, module, kind, severity, title, detail='', request_id='', run_id='',
           call_id='', confirmed=True, extra=None, stable_key=''):
    detail = redact_text(detail)[:1200]
    request_id, run_id, call_id = _text(request_id), _text(run_id), _text(call_id)
    # A row with no structured id can only mean "happened nearby", never
    # "this exact turn"; the caller cannot override that.
    if not (request_id or run_id or call_id):
        confirmed = False
    # Some sources (MCP) have no timestamp of their own; hashing "now" would give
    # a new id on every refresh, so a copied record could not be looked up again.
    parts = (time_value, module, kind, title, request_id, run_id, call_id, detail[:120])
    raw = 'stable|' + _text(stable_key) if stable_key else '|'.join(map(_text, parts))
    row_id = hashlib.sha1(raw.encode('utf-8', 'ignore')).hexdigest()[:12]
    row = {'id': row_id,
           'time': _time_text(time_value), 'module': module,
           'module_label': MODULE_LABELS.get(module, module), 'kind': kind,
           'severity': severity, 'title': title, 'detail': detail,
           'request_id': request_id, 'run_id': run_id,
           'call_id': call_id, 'confirmed': bool(confirmed), 'recovery': 'unknown'}
    if extra:
        row.update(extra)
    return row


def _recent(rows, cutoff, *keys):
    keys = keys or ('time',)
    for row in rows:
        when = _parse_time(next((row.get(key) for key in keys if row.get(key)), None))
        if when is not None and when >= cutoff:
            yield when, row


def recent_issues(root, role, hours=72, mcp_errors=None, mcp_error_times=None, limit=ISSUE_LIMIT,
                  *, history=None, health=None, now=None, state=None, consolidation=None):
    now = now or _now()
    history = _diagnostic_history(root, role) if history is None else history
    approvals, runtime_status, unconfirmed = state or _state_files(root, role)
    consolidation = _consolidation_snapshot(root, role) if consolidation is None else consolidation
    cutoff = now - timedelta(hours=_clamp_hours(hours))
    base = _role_dir(root, role)
    issues = list(failure_issues(_rows(base / FAILURE_LOG, 200), cutoff, _parse_time, _issue))

    def in_window(value):
        when = _parse_time(value)
        return when if when is not None and when >= cutoff else None

    for when, row in _recent(history[PROVIDER_LOG], cutoff):
        request_id, run_id = _text(row.get('request_id')), _text(row.get('run_id'))
        status = row.get('status')
        title = ('接口返回 HTTP ' + str(status)) if isinstance(status, int) else _text(row.get('type') or '请求失败')
        if row.get('input_context_limit'):
            title += '（命中模型输入上限）'
        issues.append(_issue(when, 'model', 'model_error', 'error', title, detail=row.get('detail'),
                             request_id=request_id, run_id=run_id, confirmed=bool(request_id or run_id),
                             extra={'model': row.get('model'), 'source': _text(row.get('kind')) or 'unknown',
                                    'note': '' if (request_id or run_id) else '旧记录没有关联 id，无法确认属于哪一轮'}))
    for when, row in _recent(history[TOOLS_LOG], cutoff):
        request_id, run_id, call_id = (_text(row.get(key)) for key in ('request_id', 'autonomy_run_id', 'call_id'))
        state = row.get('state')
        if state in ('出错', '失败'):
            issues.append(_issue(when, 'tools', 'tool_error', 'error', f"{row.get('tool')} 执行失败",
                                 detail=row.get('detail'), request_id=request_id, run_id=run_id, call_id=call_id))
        elif state == '被拒绝':
            denial = classify_denial(row, approvals)
            severity = {'pending': 'notice', 'unknown': 'notice'}.get(denial['code'], 'info')
            issues.append(_issue(when, 'tools', 'denial', severity, f"{row.get('tool')} 被拒绝：{denial['label']}",
                                 detail=row.get('detail'), request_id=request_id, run_id=run_id,
                                 call_id=call_id, extra={'denial': denial}))
    for when, row in _recent(history[AUTONOMY_LOG], cutoff, 'finished_at', 'started_at'):
        result = row.get('result')
        if result not in ('失败', '部分完成', '搁置'):
            continue
        severity = 'error' if result == '失败' else ('notice' if result == '部分完成' else 'info')
        issues.append(_issue(when, 'autonomy', 'autonomy_' + _text(result), severity, f'自主活动{result}',
                             detail=row.get('result_reason'), run_id=_text(row.get('started_at')),
                             extra={'tools': (row.get('tools') or [])[:8]}))
    for when, row in _recent(history[MEMORY_DIAGNOSTICS], cutoff):
        code = _text(row.get('code'))
        if code == 'retrieval_failed':
            issues.append(_issue(when, 'memory', 'memory_retrieval', 'error',
                                 f"记忆检索在 {row.get('stage')} 阶段失败", detail=row.get('error_type'), confirmed=False))
        elif code == 'memory_tool_failed':
            issues.append(_issue(when, 'memory', 'memory_tool', 'error', f"记忆工具 {row.get('tool')} 失败",
                                 detail=row.get('error_type'), confirmed=False))
        elif code == 'provider_input_context_limit':
            issues.append(_issue(when, 'memory', 'memory_limit', 'notice',
                                 '模型输入超过上限（记忆侧记录）', detail=row.get('model'), confirmed=False))
    for when, row in _recent(_rows(base / 'experience-memory-failures.jsonl', 40), cutoff):
        # Only technical labels may enter a report; the file can also hold drafts and model output.
        safe = ' · '.join(_text(row.get(key)) for key in ('stage', 'problem', 'finish_reason', 'model') if row.get(key))
        issues.append(_issue(when, 'memory_tidy', 'experience_failed', 'error', '后台记忆整理失败',
                             detail=safe, confirmed=False))
    for when, row in _recent(history[EXPERIENCE_LOG], cutoff):
        if row.get('kind') == 'error':
            issues.append(_issue(when, 'memory_tidy', 'experience_run_error', 'error', '经历整理周期异常',
                                 detail=_text(row.get('reason') or row.get('detail')), confirmed=False))
    cons_eff, cons_failed = _consolidation_failure(consolidation)
    if cons_failed:
        when = in_window(cons_eff.get('last_run_at'))
        if when:
            issues.append(_issue(when, 'consolidation', 'consolidation_error', 'error', '后台认知巩固运行失败',
                                 detail=cons_eff.get('last_reason') or cons_eff.get('last_status'), confirmed=False))
    sched = (health[2] if health is not None else _json(base / 'health-reports/scheduler-status.json', {})) or {}
    if isinstance(sched, dict) and sched.get('status') == 'error':
        when = in_window(sched.get('time'))
        if when:
            issues.append(_issue(when, 'brain_health', 'health_scheduler_error', 'error', 'Brain 健康定时巡检异常',
                                 detail=f"{sched.get('error_type') or 'Error'}: {_text(sched.get('detail'))}",
                                 confirmed=False))
    if isinstance(runtime_status, dict) and runtime_status.get('state') in ('attention', 'paused'):
        when = in_window(runtime_status.get('time'))
        if when:
            issues.append(_issue(when, 'runtime', 'runtime_attention',
                                 'error' if runtime_status.get('state') == 'paused' else 'notice',
                                 f"运行安全摘要：{runtime_status.get('module')} {runtime_status.get('code')}",
                                 detail=runtime_status.get('action'), confirmed=False,
                                 extra={'classification': runtime_status.get('classification')}))
    for when, item in _recent(unconfirmed, cutoff):
        issues.append(_issue(when, 'tools', 'unknown_side_effect', 'attention', f"{item.get('tool')} 的结果没有确认",
                             detail='副作用可能已经发生；程序已阻止自动重试。', confirmed=False,
                             extra={'note': '需要先核对目标，再决定是否重试'}))
    crash = _guard(lambda: service_error_path(root).read_text(encoding='utf-8').strip())
    tb_tail = _guard(lambda: (Path(root) / 'web_service_traceback.txt').read_text(encoding='utf-8').strip())
    if crash:
        when = _guard(lambda: datetime.fromtimestamp(service_error_path(root).stat().st_mtime).astimezone())
        if when and when >= cutoff:
            if tb_tail:
                detail_text = f'{crash[:300]}\n{tb_tail[-600:]}'
                note = '已保留脱敏 traceback 末尾栈帧（web_service_traceback.txt）'
            else:
                detail_text, note = crash[:500], '只有一行摘要；完整 traceback 没有保存'
            issues.append(_issue(when, 'chat', 'crash', 'error', '服务上一次异常退出', detail=detail_text,
                                 confirmed=False, extra={'note': note}))
    if isinstance(mcp_errors, dict):
        error_times = mcp_error_times if isinstance(mcp_error_times, dict) else {}
        for service_id, message in mcp_errors.items():
            raw_time = error_times.get(service_id)
            parsed_time = _parse_time(raw_time) if raw_time else None
            if parsed_time is not None and parsed_time < cutoff:
                continue
            # Keep empty time when no original timestamp exists so refresh time is not mistaken for the event time.
            extra_fields = {'note': '只在本次运行内有效，重启后这条就没有了'}
            if parsed_time is None:
                extra_fields['observed_at'] = now.isoformat(timespec='seconds')
            issues.append(_issue(parsed_time or '', 'mcp', 'mcp_error', 'error', f'MCP 服务 {service_id} 出错',
                                 detail=message, confirmed=False,
                                 stable_key=f'mcp|{service_id}|{_text(message)}', extra=extra_fields))
    issues.sort(key=lambda row: row.get('time') or row.get('observed_at') or '', reverse=True)
    rows = issues[:limit]
    # A later successful response must belong to the same request.
    failed_ids = {r['request_id'] for r in rows if r['module'] == 'model' and r.get('request_id')}
    if not failed_ids:
        return rows
    successes = {}
    for call in history[CONTEXT_LOG][-200:]:
        rid = _text(call.get('request_id'))
        if rid not in failed_ids or not call.get('sent') or call.get('error'):
            continue
        usage = call.get('usage_status')
        if usage == 'reported' or (call.get('kind') == 'tool_step_context'
                                   and call.get('latency_seconds') is not None
                                   and usage not in ('preflight', 'untrusted')):
            when = _parse_time(call.get('time'))
            if when and (rid not in successes or when > successes[rid]):
                successes[rid] = when
    for row in rows:
        success = successes.get(row.get('request_id'))
        if success and row['module'] == 'model' and (failed := _parse_time(row.get('time'))) and success > failed:
            row['recovery'] = 'confirmed'
    return rows


def overview(root, role, hub=None, inventory=None, hours=72, *, issue_limit=60):
    now = _now()
    hours = _clamp_hours(hours)
    history = _diagnostic_history(root, role, overview=True)
    live = _live_module_facts(hub)
    health = _brain_health_snapshot(root, role)
    state = _state_files(root, role)
    consolidation = _consolidation_snapshot(root, role, hub=hub) or {'available': False}
    config = config_findings(inventory, chat=getattr(hub, 'chat', None),
                             mcp_errors=live.get('mcp_errors')) if hub is not None else []
    issues = recent_issues(root, role, hours=hours, mcp_errors=live.get('mcp_errors'),
                           mcp_error_times=live.get('mcp_error_times'), history=history, health=health,
                           now=now, state=state, consolidation=consolidation)
    tools = history[TOOLS_LOG][-1200:]
    modules = _attach_dependencies([
        _chat_state(live), _model_module(history[CONTEXT_LOG], history[PROVIDER_LOG]),
        _memory_module(tools, history[MEMORY_DIAGNOSTICS][-200:], live.get('memory')),
        _experience_module(history[EXPERIENCE_LOG], live.get('experience')),
        _consolidation_module(consolidation),
        _brain_health_module(health, now),
        _autonomy_module(history[AUTONOMY_LOG][-100:], live.get('enabled'), live.get('autonomy', {}), now),
        _glance_module(tools, live.get('glance', {})), _tools_module(tools),
        _mcp_module(_json(_role_dir(root, role) / 'mcp-services.json', {}) or {}, live.get('mcp'),
                    live.get('mcp_errors', {}), live.get('mcp_error_times', {})),
        _long_task_module(_json(_role_dir(root, role) / 'long-task.json', None)),
        _budget_state(live.get('budget'), live.get('daily'), live.get('budget_unverified')),
        _desktop_module(live, now),
    ])
    settings, latest, scheduler = health
    card = {'enabled': settings['enabled'], 'schedule': settings['schedule'], 'scheduler': scheduler,
            'scanned_at': latest.get('scanned_at') if latest is not None else '',
            'summary': (latest.get('summary') or {}) if latest is not None else None,
            'incomplete': bool(latest and latest.get('incomplete'))}
    attention = [i for i in issues if i['severity'] in ('error', 'attention') and i['recovery'] != 'confirmed']
    denials = Counter(i['denial']['code'] for i in issues if i.get('denial'))
    return {'generated_at': now.isoformat(timespec='seconds'), 'character': role,
            'service': service_info(root, role, hub),
            'modules': modules, 'dependencies': MODULE_DEPENDENCIES, 'brain_health': card,
            'attention': attention[:10],
            'recovery': recovery_and_actions(root, issues, config, modules, live, tools, state),
            'config': config, 'issues': issues[:issue_limit],
            'counts': {'issues': len(issues), 'attention': len(attention), 'denials': dict(denials),
                       'errors': sum(1 for issue in issues if issue.get('severity') == 'error')},
            'hours': hours}


# --------------------------------------------------------------- report

def _offline_report_data(root, role, hours):
    # Fresh local facts cannot establish a current live connection. Only version and
    # configuration details, never a running/connected status, come from an old snapshot.
    data = overview(root, role, hours=hours, issue_limit=ISSUE_LIMIT)
    snapshot = _json(_role_dir(root, role) / SNAPSHOT_NAME, {})
    if isinstance(snapshot, dict):
        data['snapshot_at'] = snapshot.get('generated_at')
        data['config'] = snapshot.get('config') or []
        previous = snapshot.get('service')
        if isinstance(previous, dict):
            for field in ('commit', 'branch', 'remote_commit', 'model'):
                if previous.get(field):
                    data['service'][field] = previous[field]
            data['service']['character'] = previous.get('character') or previous.get('role') or role
    if not data['config']:
        data['config'] = [{'id': 'config-unknown', 'level': 'unknown',
                           'title': '配置校验需要服务运行', 'detail': '命令行模式下读不到工具清单和模型配置。',
                           'evidence': '没有运行中的服务', 'hint': '服务起来后打开诊断页，或在服务内生成报告。'}]
    return data


def report_text(root, role, hub=None, inventory=None, hours=72, issue_id=''):
    """Plain text for the clipboard: no chat text, no memory text, no API key."""
    now = _now()
    data = (overview(root, role, hub=hub, inventory=inventory, hours=hours, issue_limit=ISSUE_LIMIT if issue_id else 60)
            if hub is not None else _offline_report_data(root, role, hours))
    return format_report(data, now, online=hub is not None, hours=hours, issue_id=issue_id)


def write_snapshot(root, role, data):
    try:
        atomic_write_bytes(_role_dir(root, role) / SNAPSHOT_NAME,
                           json.dumps(data, ensure_ascii=False, indent=1).encode('utf-8'), sync_parent=False)
    except OSError:
        return False
    return True


def snapshot_if_stale(root, role, data):
    try:
        path = _role_dir(root, role) / SNAPSHOT_NAME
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
        data = _offline_report_data(args.data_root, args.role, args.hours)
        print(json.dumps(data, ensure_ascii=False, indent=1))
        return 0
    print(report_text(args.data_root, args.role, hours=args.hours, issue_id=args.issue))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
