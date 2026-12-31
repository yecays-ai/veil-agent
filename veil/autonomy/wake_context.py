"""Recent activity and workspace evidence for an autonomous wake."""
import json
import logging
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import NamedTuple

from veil import prompts
from veil.core.agent_types import UserError, character_chat_text, is_shared_chat_message
from veil.core.facts import (
    activity_context,
    activity_deliveries,
    activity_note,
)
from veil.core.facts import (
    short_activity_text as _short_context_value,
)
from veil.core.model_settings import SettingsError
from veil.tools.host_files import workspace_relative_path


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


def _earlier_activities(rows, *, include_paths):
    earlier = []
    for row in reversed(rows):
        note = row.get('current_focus') or activity_note(row)
        files = row.get('lab_files_changed') if include_paths else None
        if not note and not files:
            continue
        item = {'activity_id': 'autonomy:' + row['started_at']}
        if note:
            item['note_then'] = _short_context_value(note, 120)
        if files:
            item['saved_files'] = files
        earlier.append(json.dumps(item, ensure_ascii=False, separators=(',', ':')))
    if not earlier:
        return ''
    return prompts.text('autonomy.earlier.frame') + '\n' + '\n'.join(earlier) + '\n'


class WakeContext(NamedTuple):
    text: str
    memory_query: str


def _recall_query(history, wake_reason, tasks, prev, clues):
    def snippet(row):
        return character_chat_text(row['content'], row.get('message_id')).strip()[:64]

    history = [r for r in history
               if r.get('role') in ('user', 'assistant') and not r.get('recalled') and isinstance(r.get('content'), str)]
    tail = history[-3:]
    lines = []
    if wake_reason:
        lines.append('Wake reason: ' + _short_context_value(wake_reason, 100))
    task_lines = [f"Long task ({task['status']}): {task['title'][:80]}" for task in reversed(tasks)]
    lines.extend(task_lines[:1])
    if not any(r['role'] == 'user' for r in tail):
        prior_user = next((r for r in reversed(history) if r['role'] == 'user'), None)
        if prior_user:
            lines.append('Last user message: ' + snippet(prior_user))
    lines.extend(f'{r["role"]}: {snippet(r)}' for r in tail if r['role'] == 'user' or r is tail[-1])
    if focus := prev.get('current_focus') or activity_note(prev):
        lines.append('Previous wake focus: ' + _short_context_value(focus, 64))
    if step := prev.get('next_step'):
        lines.append('Previous wake next step: ' + _short_context_value(step, 64))
    if clues:
        lines.append('Due life items: ' + '; '.join(_short_context_value(clue, 80) for clue in clues))
    lines.extend(f'{r["role"]}: {snippet(r)}' for r in tail[:-1] if r['role'] == 'assistant')
    lines.extend(task_lines[1:])
    return '\n'.join(lines)[:800] or 'Recent chat: (none)'


def _life_wake_context(controller, stamp):
    from veil.life.life_state import state_brief

    life_text = ''
    clues = []
    today, reference = stamp.date().isoformat(), stamp.isoformat()
    try:
        life = controller.chat.life_records
        life_rows = life.read()
        checks = life.daily_checks(life_rows)
        try:
            moods = life.moods()
        except (OSError, ValueError, AttributeError) as exc:
            logging.warning('Wake mood data unavailable (%s)', type(exc).__name__)
            moods = None
        life_text = state_brief(life_rows=life_rows, today=today, moods=moods, reference=reference,
                                cfg=controller.chat.cfg, checks=checks, recall_clues=clues)
        life_text = life_text + '\n' if life_text else ''
        from veil.life.life_care import wake_hint
        if hint := wake_hint(life.path.parent, stamp, controller.chat):
            life_text = hint + '\n' + life_text
    except (OSError, ValueError, AttributeError, KeyError, TypeError) as exc:
        logging.warning('Wake life context unavailable (%s)', type(exc).__name__)
        life_text += 'Some life data could not be read. Missing entries are unknown.\n'
    return life_text, clues


def build_wake_context(controller, *, stamp=None, wake_reason=None, max_context_bytes):
    stamp = stamp or datetime.now().astimezone()
    rows = controller.chat.store.read(controller.chat.path)
    from veil.life.life_state import gap_text
    elapsed = gap_text(rows, stamp.isoformat(), cfg=controller.chat.cfg)
    threads_enabled = controller.chat.cfg.autonomy.get('threads', True)
    count = 6 if threads_enabled else 3
    run_id = controller.chat.bg.run_id if controller.chat.bg else None
    rows_to_show = [row for row in controller.rows[-count - 1:] if row['started_at'] != run_id][-count:]
    recent = list(activity_deliveries(controller.chat.store, controller.chat.cfg, rows_to_show[-1:]))
    previous_text = reference = ''
    if recent:
        last = recent[-1]
        frame = prompts.fill(prompts.text('autonomy.previous.frame'), {'started_at': last['started_at']})
        previous = {**activity_context(last), 'note_then': activity_note(last)}
        for field, key in (('deferred_thought', 'unsent_thought'), ('current_focus', 'earlier_focus'), ('next_step', 'earlier_next_step')):
            if last.get(field):
                previous[key] = last[field]
        previous_text = frame + '\n' + json.dumps(previous, ensure_ascii=False) + '\n'
        reference = f'Use my_log with view=detail and activity_id={previous["activity_id"]} for the previous wake.\n'
    earlier_text = _earlier_activities(rows_to_show[:-1], include_paths=threads_enabled)
    auto_day, auto_pending = controller.chat.budget.category_totals(controller.chat.cfg.id, stamp.isoformat())
    remaining = max(controller.daily_budget - auto_day - auto_pending, 0)
    tasks = list(controller.chat.long_tasks.read_all().values())
    task_text = ''
    if len(tasks) == 1:
        task_text = '\nCurrent long-task state: ' + controller.chat.long_tasks.status_text(tasks[0]) + '\n'
    elif tasks:
        directory = [{k: task[k] for k in ('task_id', 'title', 'status')} for task in reversed(tasks)]
        task_text = 'Long tasks (quest_check current/detail): ' + json.dumps(directory, ensure_ascii=False) + '\n'
    if len(task_text.encode()) > max_context_bytes // 4:
        task_text = f'{len(tasks)} unfinished goals. See quest_check(action=current), then detail by task_id.\n'
    files = controller.chat.files
    lab = getattr(files, 'lab', None)
    workspace = getattr(files, 'workspace', None)
    lab_context = ''
    if isinstance(lab, Path) and isinstance(workspace, Path):
        path = workspace_relative_path(workspace, lab).replace('\\', '/')
        lab_context = f'Lab directory (workspace-relative): {json.dumps(path, ensure_ascii=False)}. Browse with case_the_lab.\n'
    life_text, clues = _life_wake_context(controller, stamp)
    missed_text = controller._missed_alarm_text()
    try:
        approvals_text = controller.chat.pending_approvals.context()
    except UserError:
        approvals_text = ''
    scheduled_reason = (('External wake hint: ' if isinstance(wake_reason, dict) else 'Scheduled wake note: ')
                        + json.dumps(wake_reason, ensure_ascii=False) + '\n') if wake_reason else ''
    if isinstance(wake_reason, dict) and wake_reason.get('source') == 'garden':
        reasons = wake_reason.get('reasons', ())
        if 'game_turn_required' in reasons:
            scheduled_reason += 'Garden game status is available through get_my_status.\n'
        if {'forum_notification_available', 'chat_notification_available'}.intersection(reasons):
            scheduled_reason += 'Garden notifications are available through list_notifications.\n'
    presence = presence_text(controller, rows, stamp)
    sections = {
        'start': (f'This autonomous activity started at {stamp.isoformat()}.\n'
                  + (f'{elapsed}\n' if elapsed else '')
                  + (f'{presence}\n' if presence else '') + scheduled_reason + task_text),
        'life': life_text,
        'lab': lab_context,
        'previous': previous_text,
        'earlier': earlier_text,
        'end': (prompts.fill(prompts.text('autonomy.budget.line'), {
            'used': f'{auto_day:.6f}', 'pending': f'{auto_pending:.6f}',
            'left': f'{remaining:.6f}', 'cap': controller.daily_budget}) + '\n'
            + controller.wake_count_text(stamp.date().isoformat()) + '\n' + missed_text
            + (f'{approvals_text}\n' if approvals_text else '') + prompts.text('autonomy.wake.rules')),
    }
    size = sum(len(section.encode('utf-8')) for section in sections.values())
    life_reference = 'Check life_record for calendar and to-dos.\n' if life_text else ''
    for section, replacement in (('earlier', ''), ('life', life_reference), ('previous', reference)):
        if size <= max_context_bytes:
            break
        size += len(replacement.encode('utf-8')) - len(sections[section].encode('utf-8'))
        sections[section] = replacement
    query = _recall_query(controller.chat.model_history_events, wake_reason, tasks, recent[-1] if recent else {}, clues)
    return WakeContext(''.join(sections.values()), query)
