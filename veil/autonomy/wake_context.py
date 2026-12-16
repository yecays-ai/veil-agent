"""Wake facts kept out of the autonomy timer core (B1 2.2)."""
from datetime import datetime, timedelta
import os

from veil.core.agent_types import UserError
from veil.core.model_settings import SettingsError


def situation(controller, wake_reason=None):
    """Structured, program-maintained wake state for leisure gating and association (P6-S6-2)."""
    from veil.core.facts import activity_view, short_activity_text as _short_context_value
    stamp = datetime.now().astimezone()
    task = controller.chat.long_tasks.read()
    active_task = (task if task and task.get('status') != 'completed'
                   and not controller._task_is_stale(task, stamp) else None)
    previous = activity_view(controller.rows[-1]) if controller.rows else None
    prev_unconfirmed = (
        sum(1 for item in (previous.get('tools') or [])
            if isinstance(item, dict) and item.get('state') in ('结果未确认', '结果未知'))
        if previous else 0
    )
    inv_cp = getattr(controller.chat, 'investigation', None)
    has_work_cp = False
    has_inv_cp = False
    checkpoint_probe_failed = False
    try:
        if inv_cp is not None and hasattr(inv_cp, 'read'):
            inv_data = inv_cp.read()
            work_data = inv_data.get('work') if isinstance(inv_data, dict) else None
            has_work_cp = bool(isinstance(work_data, dict) and work_data.get('status') in ('open', 'active'))
            has_inv_cp = bool(isinstance(inv_data, dict)
                              and inv_data.get('status') in ('active', 'interrupted', 'open'))
    except Exception:
        # Fail closed: unknown checkpoint state must never be treated as idle leisure.
        has_work_cp = True
        has_inv_cp = True
        checkpoint_probe_failed = True
    thoughts = getattr(controller.chat, 'thoughts', None)
    thought_preview = ''
    if thoughts is not None:
        try:
            rows = thoughts._read()
            active_thoughts = [item.get('text', '') for item in rows
                               if isinstance(item, dict) and item.get('state') in ('kept', 'passing')
                               and item.get('text')]
            thought_preview = ' ; '.join(active_thoughts[-3:])[:240]
        except Exception:
            thought_preview = ''
    life_preview = ''
    try:
        from veil.life.life_state import state_text
        life_preview = (state_text(life_rows=controller.chat.life_records.read(),
                                   today=stamp.date().isoformat(),
                                   moods=controller.chat.life_records.moods(), cfg=getattr(controller.chat, 'cfg', None)) or '')[:240]
    except Exception:
        life_preview = ''
    return {
        'wake_kind': 'scheduled' if wake_reason else 'autonomy',
        'scheduled_reason': wake_reason or '',
        'has_active_long_task': bool(active_task),
        'long_task_status': str((active_task or {}).get('status') or ''),
        'long_task_title': str((active_task or {}).get('title') or '')[:120],
        'has_pending_action': bool((active_task or {}).get('pending_action')),
        'has_work_checkpoint': has_work_cp,
        'has_investigation_checkpoint': has_inv_cp,
        'checkpoint_probe_failed': checkpoint_probe_failed,
        'previous_result': str((previous or {}).get('result') or ''),
        'previous_unconfirmed_tools': prev_unconfirmed,
        'previous_focus': _short_context_value((previous or {}).get('current_focus'), 120) if previous else '',
        'previous_next_step': _short_context_value((previous or {}).get('next_step'), 120) if previous else '',
        'has_thoughts': bool(thought_preview),
        'thought_preview': thought_preview,
        'has_life_state': bool(life_preview),
        'life_preview': life_preview,
    }


def threads_text(controller):
    """Ticket 389: what actually happened across several wakes; facts only, never a request to continue."""
    from veil import prompts
    from veil.autonomy.autonomy import thread_lines
    if not controller.chat.cfg.autonomy.get('threads', True) or len(controller.rows) < 2:
        return ''
    lines, omitted = thread_lines(controller.rows)
    if not lines:
        return ''
    more = f'\n({omitted} more thread(s) are in autonomy_history.)' if omitted else ''
    return (prompts.text('autonomy.threads.frame') + '\n'
            + '\n'.join(lines) + more + '\n')


def reads_text(controller):
    """Ticket 389: files already read that have not changed; live state still needs checking."""
    from veil import prompts
    from veil.autonomy.autonomy import unchanged_read_lines
    if not controller.chat.cfg.autonomy.get('threads', True) or not controller.rows:
        return ''
    files = getattr(controller.chat.tools, 'files', controller.chat.tools)
    workspace = getattr(files, 'workspace', None)
    if not isinstance(workspace, (str, os.PathLike)):
        return ''
    try:
        tool_rows = controller.chat.store.read_tail(f'{controller.chat.cfg.id}/tools.jsonl', 3000)
    except (OSError, UserError, ValueError):
        tool_rows = []
    lines = unchanged_read_lines(controller.rows, tool_rows, workspace, controller.chat.canonical_tool_name)
    if not lines:
        return ''
    return (prompts.text('autonomy.reads.frame') + '\n' + '\n'.join(lines) + '\n')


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
    try:
        from veil.windows.windows_observer import WindowsDesktopBackend
        WindowsDesktopBackend._check_default_desktop()
        return 'desktop unlocked'
    except Exception:
        return 'desktop locked or screen unavailable'


def _last_user_source(chat_rows, stamp):
    for row in reversed(chat_rows or ()):
        if not isinstance(row, dict) or row.get('role') != 'user' or row.get('recalled'):
            continue
        source = row.get('source')
        if source not in ('phone', 'desktop'):
            return ''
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
