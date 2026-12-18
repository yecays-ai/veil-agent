"""Text projection of diagnostic facts for the clipboard and offline CLI."""
from veil.brain.content_safety import redact_text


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
