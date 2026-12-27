"""Wake facts kept out of the autonomy timer core (B1 2.2)."""
from datetime import datetime, timedelta
import json
import os
from pathlib import Path

from veil import prompts
from veil.core.agent_types import UserError, identity_text, is_shared_chat_message
from veil.core.facts import UNCONFIRMED_STATES, activity_deliveries, activity_note, activity_view, short_activity_text as _short_context_value
from veil.core.model_settings import SettingsError
from veil.tools.recorded_tools import recorded_tool_name


# a wake spans more than the last one or two records. The block reports program facts only
# (saved files, wake results, recorded next steps, unconfirmed actions); it never tells Peter to continue.
THREAD_WAKES = 6
THREAD_LIMIT = 3
READ_WAKES = 4
READ_LIMIT = 4


RESULT_WORDS = {'完成': 'complete', '部分完成': 'partially complete', '失败': 'failed',
                '被打断': 'interrupted', '搁置': 'paused'}


def _wake_time(value):
    try:
        return datetime.fromisoformat(value).astimezone()
    except (TypeError, ValueError):
        return None


def _display_path(value):
    return str(value or '').replace('\\', '/').strip('/')


def _thread_key(raw):
    """Which project a saved file belongs to. Lab work groups by its folder; anything else is its own thread."""
    parts = [part for part in _display_path(raw).split('/') if part]
    if len(parts) >= 3 and parts[0] == 'lab':
        return 'lab/' + parts[1]
    return '/'.join(parts)


def thread_lines(rows, *, limit=THREAD_LIMIT):
    """Facts about work that spans more than one or two wakes (ticket 389).

    Only program records are used: files a wake actually saved, the wake result the program verified,
    its recorded next step, and how many actions were left unconfirmed. Nothing here is inferred from a
    tool name, and nothing asks Peter to continue. Returns (lines, omitted_count).
    """
    threads = {}
    for index, row in enumerate(rows[-THREAD_WAKES:]):
        try:
            view = activity_view(row)
        except (TypeError, ValueError, KeyError):
            continue
        for raw in view.get('lab_files_changed') or ():
            key = _thread_key(raw)
            if not key:
                continue
            item = threads.setdefault(key, {'first': index, 'last': index, 'wakes': set()})
            item['last'] = index
            item['wakes'].add(index)
    if not threads:
        return [], 0
    ordered = sorted(threads.items(), key=lambda pair: pair[1]['last'], reverse=True)
    lines, done_lines = [], []
    for key, item in ordered:
        row = rows[-THREAD_WAKES:][item['last']]
        try:
            view = activity_view(row)
        except (TypeError, ValueError, KeyError):
            continue
        last_at = _wake_time(row.get('started_at'))
        first_at = _wake_time(rows[-THREAD_WAKES:][item['first']].get('started_at'))
        stamp = last_at.strftime('%m-%d %H:%M') if last_at else _short_context_value(row.get('started_at'), 16)
        since = first_at.strftime('%m-%d %H:%M') if first_at else 'unknown time'
        count = len(item['wakes'])
        plural = '' if count == 1 else 's'
        result = RESULT_WORDS.get(view.get('result'), str(view.get('result') or 'unknown'))
        if view.get('result') == '完成':
            done_lines.append(f'- {key} - {count} wake{plural} since {since}; '
                              f'last {stamp} ended complete. That record is history, not a task you owe.')
            continue
        line = (f'- {key} - {count} wake{plural} since {since}; '
                f'last {stamp} {result}')
        unconfirmed = sum(1 for tool in view.get('tools') or []
                          if isinstance(tool, dict) and tool.get('state') in UNCONFIRMED_STATES)
        if unconfirmed:
            line += f'; {unconfirmed} action(s) unconfirmed — check them before reusing that work'
        step = _short_context_value(view.get('next_step'), 80)
        line += f'; next step recorded: {step}' if step else '; no next step was recorded'
        lines.append(_short_context_value(line, 240))
        if len(lines) >= limit:
            break
    lines.extend(done_lines[:max(0, limit - len(lines))])
    return lines, max(0, len(threads) - len(lines))


def unchanged_read_lines(rows, tool_rows, workspace, *, limit=READ_LIMIT):
    """Files whose last successful read is still valid because the file has not changed since (ticket 389).

    Evidence only: a successful read_notes in a recent wake, the file still inside the workspace, and
    a modification time no later than that wake's start. A file changed during or after the read, a
    truncated read, a missing file, or a status-like tool call is never claimed as unchanged.
    """
    if not rows or not isinstance(workspace, (str, os.PathLike)):
        return []
    root = Path(workspace)
    try:
        root = root.resolve(strict=True)
    except (OSError, ValueError):
        return []
    by_wake = {}
    for tool in tool_rows or ():
        if isinstance(tool, dict) and isinstance(tool.get('autonomy_run_id'), str):
            by_wake.setdefault(tool['autonomy_run_id'], []).append(tool)
    seen, lines = set(), []
    for row in reversed(rows[-READ_WAKES:]):
        started = _wake_time(row.get('started_at'))
        for tool in by_wake.get(row.get('started_at'), []):
            if tool.get('state') != '成功' or tool.get('result_state') in ('已截断', '结果过长'):
                continue
            tool_name = recorded_tool_name(tool)
            if tool_name != 'read_notes' or tool.get('batch_read') is True:
                continue
            raw = tool.get('path')
            if not isinstance(raw, str) or not raw.strip():
                continue
            try:
                path = (root / raw.replace('\\', '/')).resolve()
                if not path.is_relative_to(root) or not path.is_file():
                    continue
                info = path.stat()
            except (OSError, ValueError):
                continue
            if started is not None and info.st_mtime > started.timestamp():
                continue
            key = str(path).casefold()
            if key in seen:
                continue
            seen.add(key)
            stamp = started.strftime('%m-%d %H:%M') if started else 'an earlier wake'
            size = info.st_size
            size_text = f'{size / 1024:.1f} KB' if size >= 1024 else f'{size} B'
            lines.append(f'- {_display_path(raw)} - read {stamp}, {size_text}, unchanged since.')
            if len(lines) >= limit:
                return lines
    return lines


def threads_text(lines, omitted):
    from veil import prompts
    if not lines:
        return ''
    more = f'\n({omitted} more thread(s) are in my_log.)' if omitted else ''
    return prompts.text('autonomy.threads.frame') + '\n' + '\n'.join(lines) + more + '\n'


def reads_text(lines):
    from veil import prompts
    return prompts.text('autonomy.reads.frame') + '\n' + '\n'.join(lines) + '\n' if lines else ''


def _format_duration(seconds):
    total = max(0, int(seconds))
    if total < 60:
        return 'under 1m ago'
    mins = total // 60
    if mins < 60:
        return f'{mins}m ago'
    hours, rem_mins = divmod(mins, 60)
    if hours < 24:
        return f'{hours}h {rem_mins}m ago' if rem_mins else f'{hours}h ago'
    days, rem_hours = divmod(hours, 24)
    return f'{days}d {rem_hours}h ago' if rem_hours else f'{days}d ago'


def _desktop_lock_label(controller, glance):
    probe = getattr(controller, '_desktop_lock_probe', None)
    if callable(probe):
        return probe()
    if os.name != 'nt' or not getattr(glance, 'platform_enabled', False):
        return ''
    return 'desktop unlocked' if desktop_unlocked() else 'desktop locked or screen unavailable'


def desktop_unlocked():
    try:
        from veil.windows.windows_desktop import WindowsDesktopBackend
        WindowsDesktopBackend._check_default_desktop()
        return True
    except Exception:
        return False


def _last_user_source(chat_rows, stamp):
    for row in reversed(chat_rows or ()):
        if not is_shared_chat_message(row) or row.get('role') != 'user':
            continue
        source = row.get('source')
        if source not in ('phone', 'desktop', 'qq', 'voice_wake'):
            return ''
        if source == 'voice_wake':
            source = 'desktop voice wake'
        when_text = ''
        ago_text = ''
        raw_time = row.get('time')
        if isinstance(raw_time, str) and raw_time:
            try:
                dt = datetime.fromisoformat(raw_time).astimezone(stamp.tzinfo)
                when_text = dt.strftime('%H:%M') if dt.date() == stamp.date() else dt.strftime('%Y-%m-%d %H:%M')
                seconds_ago = (stamp - dt).total_seconds()
                if seconds_ago >= 0:
                    ago_text = ' ' + _format_duration(seconds_ago)
            except ValueError:
                when_text = ''
        return f'last chat message from {source}{ago_text}' + (f' at {when_text}' if when_text else '')
    return ''


def presence_text(controller, chat_rows, stamp):
    """One factual line about recent computer activity, lock state, and last chat source."""
    parts = []
    glance = getattr(controller, 'glance', None)
    clock = getattr(glance, '_input_clock', None)
    if clock is not None:
        try:
            idle = clock.observed_idle_seconds()
            if idle is not None:
                last_dt = stamp - timedelta(seconds=int(idle))
                at_text = last_dt.strftime('%H:%M') if last_dt.date() == stamp.date() else last_dt.strftime('%Y-%m-%d %H:%M')
                parts.append(f'last computer keyboard/mouse input at {at_text} ({_format_duration(idle)})')
        except Exception:
            pass
    lock_label = _desktop_lock_label(controller, glance)
    if lock_label:
        parts.append(lock_label)
    msg_source = _last_user_source(chat_rows, stamp)
    if msg_source:
        parts.append(msg_source)
    if not parts:
        return ''
    return 'Computer activity (facts only): ' + '; '.join(parts) + '.'


def routes_cooling(chat):
    router = getattr(chat, 'model_router', None)
    try:
        return bool(router and router.all_routes_cooling(chat, 'autonomy') is True)
    except (UserError, SettingsError):
        return True  # Keep the due alarm pending while routing state is unreadable.


def build_wake_context(controller, *, stamp=None, wake_reason=None, max_context_bytes, previous_tool_limit, earlier_activity_count):
    stamp = stamp or datetime.now().astimezone()
    rows = controller.chat.store.read(controller.chat.path)
    from veil.life.life_state import gap_text
    elapsed = gap_text(rows, stamp.isoformat(), cfg=controller.chat.cfg) or 'No previous visible user message is recorded.'
    threads_enabled = controller.chat.cfg.autonomy.get('threads', True) and len(controller.rows) >= 2
    count = max(1 + earlier_activity_count, THREAD_WAKES if threads_enabled else 0)
    recent = list(activity_deliveries(controller.chat.store, controller.chat.cfg, controller.rows[-count:]))
    previous = activity_view(recent[-1]) if recent else None
    unconfirmed = []
    auto_day, auto_pending = controller.chat.budget.category_totals(controller.chat.cfg.id)
    remaining = max(controller.daily_budget - auto_day - auto_pending, 0)
    if previous is None:
        previous_text = 'System record | Last autonomous activity | No previous activity record.'
    else:
        tools = previous.get('tools', [])
        unconfirmed = [item for item in tools if item.get('state') in UNCONFIRMED_STATES]
        prev_payload = {
            'note_then': activity_note(previous),
            'result': previous.get('result'), 'result_reason': previous.get('result_reason'),
            'successful_tools': [{**item, 'state': 'succeeded'} for item in tools
                                 if item.get('state') == '成功'][-previous_tool_limit:],
            'successful_tool_count': sum(item.get('state') == '成功' for item in tools),
            'unconfirmed_tools': unconfirmed,
            'saved_files': previous.get('lab_files_changed', []),
        }
        if previous.get('deferred_thought'):
            prev_payload['unsent_thought'] = previous.get('deferred_thought')
        if previous.get('current_focus'):
            prev_payload['earlier_focus'] = previous.get('current_focus')
        if previous.get('next_step'):
            prev_payload['earlier_next_step'] = previous.get('next_step')
        previous_text = (
            prompts.fill(prompts.text('autonomy.previous.frame'),
                         {'started_at': previous.get('started_at', 'unknown')}) + '\n'
            + json.dumps(prev_payload, ensure_ascii=False))
    earlier_text = ''
    if len(recent) > 1:
        earlier = []
        for row in reversed(recent[-1 - earlier_activity_count:-1]):
            row = activity_view(row)
            item = {
                'started_at': _short_context_value(row.get('started_at'), 40),
                'note_then': _short_context_value(activity_note(row), 120),
                'result': _short_context_value(row.get('result'), 20),
            }
            if row.get('current_focus'):
                item['earlier_focus'] = _short_context_value(row.get('current_focus'), 90)
            earlier.append(json.dumps(item, ensure_ascii=False, separators=(',', ':')))
        earlier_text = (prompts.text('autonomy.earlier.frame') + '\n' + '\n'.join(earlier) + '\n')
    task = controller.chat.long_tasks.read()
    task_text = ''
    if task and task['status'] != 'completed' and not controller._task_is_stale(task, stamp):
        task_text = ('\nCurrent long-task state: ' + controller.chat.long_tasks.context_text(task) + '\n')
    lab_context = controller._lab_context()
    reads_text = controller._reads_text()
    life_text = ''
    try:
        from veil.life.life_state import state_brief
        life_text = state_brief(life_rows=controller.chat.life_records.read(), today=stamp.date().isoformat(),
                                moods=controller.chat.life_records.moods(), reference=stamp.isoformat(),
                                cfg=controller.chat.cfg, checks=controller.chat.life_records.daily_checks())
        life_text = life_text + '\n' if life_text else ''
    except (OSError, ValueError, AttributeError):
        pass
    missed_text = controller._missed_alarm_text()
    try:
        approvals_text = controller.chat.pending_approvals.context()
    except UserError:
        approvals_text = ''
    scheduled_reason = ('Scheduled wake note: '
                        + json.dumps(wake_reason, ensure_ascii=False) + '\n') if wake_reason else ''
    mcp_config = getattr(controller.chat, 'mcp_services', None)
    travel_option = ''
    if (mcp_config and mcp_config.config.get('enabled')
            and any(service.get('managed') == 'nowhere' and service.get('enabled')
                    for service in mcp_config.config.get('services', []))):
        travel_option = identity_text(prompts.text('autonomy.travel.option'), controller.chat.cfg) + '\n'
    presence = presence_text(controller, rows, stamp)
    sections = {
        'start': (f'This autonomous activity started at {stamp.isoformat()}. {elapsed}\n'
                  + (f'{presence}\n' if presence else '') + scheduled_reason
                  + prompts.text('autonomy.wake.header') + '\n' + task_text),
        'life': life_text,
        'lab': lab_context + '\n',
        'previous': previous_text + '\n',
        'earlier': earlier_text,
        'threads': threads_text(*thread_lines(recent)) if threads_enabled else '',
        'reads': reads_text,
        'travel': travel_option,
        'end': (prompts.fill(prompts.text('autonomy.budget.line'), {
            'used': f'{auto_day:.6f}', 'pending': f'{auto_pending:.6f}',
            'left': f'{remaining:.6f}', 'cap': controller.daily_budget}) + '\n'
            + controller.wake_count_text() + '\n' + missed_text
            + (f'{approvals_text}\n' if approvals_text else '') + prompts.text('autonomy.wake.rules')),
    }
    replacements = {
        'reads': '', 'earlier': '', 'life': '',
        'lab': 'Recent lab output: use the available read-only tools to inspect it as needed while preserving task and prior activity context.\n',
        'travel': '', 'threads': '',
        'previous': (f'Last autonomous activity: {len(unconfirmed)} unconfirmed actions. '
                     'Use my_log to read it.\n'),
    }
    text = ''.join(sections.values())
    for section, replacement in replacements.items():
        if len(text.encode('utf-8')) <= max_context_bytes:
            break
        if sections[section].strip():
            sections[section] = replacement
            text = ''.join(sections.values())
    return text
