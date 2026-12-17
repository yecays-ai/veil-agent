"""Wake facts kept out of the autonomy timer core (B1 2.2)."""
from datetime import datetime, timedelta
import os

from veil.core.agent_types import UserError
from veil.core.model_settings import SettingsError


def threads_text(lines, omitted):
    from veil import prompts
    if not lines:
        return ''
    more = f'\n({omitted} more thread(s) are in autonomy_history.)' if omitted else ''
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
        from veil.windows.windows_observer import WindowsDesktopBackend
        WindowsDesktopBackend._check_default_desktop()
        return True
    except Exception:
        return False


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
