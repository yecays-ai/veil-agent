"""Ticket 352: time since Lan last wrote, and Peter's current task / life records, as program data.

Pure functions over data VEIL already keeps (chat log timestamps, long task, life records, plans).
No model call, no new storage. Ordinary chat puts the result in the per-turn tail (after history,
so the cached prefix is untouched); the autonomous wake uses the same task/life text.
"""
from datetime import date as calendar_date, datetime, timedelta

from veil import prompts
from veil.core.agent_types import identity_fields, identity_text, semantic_role
from veil.life.life_records import effective, weekly_due

# Ticket 597: model history and the chat window share this timeline separator.
TIME_SEPARATOR_MINUTES = 15
MAX_OPEN_TODOS = 6
MAX_EVENTS = 6
EVENT_DAYS = 3          # ticket 385: today plus the next three days
MAX_PLANS = 4
MAX_FINISHED = 3


def _time(value):
    try:
        stamp = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except (TypeError, ValueError):
        return None
    return stamp if stamp.tzinfo is not None else None


def _rough(minutes):
    """A rounded length for the model's own understanding; it is told not to repeat it."""
    if minutes < 60:
        return f'about {max(0, round(minutes))} minutes'
    if minutes < 90:
        return 'about an hour'
    hours = minutes / 60
    if hours < 20:
        return f'about {round(hours)} hours'
    if hours < 36:
        return 'about a day'
    return f'about {round(hours / 24)} days'


def gap_text(rows, stamp, cfg=None):
    """Elapsed time since the last visible user message at wake.

    `rows` are chat-log events (oldest first) carrying the `time` Store.append wrote. Peter's own
    proactive messages (autonomous wakes) are counted separately so they never reset Lan's time."""
    current = _time(stamp)
    if current is None:
        return ''
    last_lan = None
    proactive = {}
    for index in range(len(rows) - 1, -1, -1):
        row = rows[index]
        if not isinstance(row, dict):
            continue
        row_time = _time(row.get('time'))
        if row_time is not None and row_time > current:
            continue
        if row.get('role') == 'user' and not row.get('recalled'):
            last_lan = _time(row.get('time'))
            if last_lan is not None:
                break
        elif row.get('role') == 'assistant' and row.get('autonomy_run_id'):
            sent = _time(row.get('time'))
            if sent is not None:
                run = row['autonomy_run_id']
                proactive[run] = max(sent, proactive.get(run, sent))
    if last_lan is None:
        return ''
    minutes = (current - last_lan).total_seconds() / 60
    local_last = last_lan.astimezone(current.tzinfo)
    days = (current.date() - local_last.date()).days
    day_word = 'today' if days == 0 else 'yesterday' if days == 1 else f'{days} calendar days ago'
    text = prompts.fill(identity_text(prompts.text('life.time_gap'), cfg), {
        'duration': _rough(minutes),
        'when': f'{day_word} at {local_last.strftime("%H:%M")}'})
    if proactive:
        latest = max(proactive.values()).astimezone(current.tzinfo)
        text += ' ' + prompts.fill(prompts.text('life.time_gap.proactive'), {
            'count': len(proactive), 'latest': latest.strftime('%Y-%m-%d %H:%M')})
    text += ' ' + prompts.text('life.time_guidance')
    return text


def local_time_label(value, reference=None, *, include_seconds=False):
    """Format an ISO timestamp in local time, distinguishing today/yesterday when reference is given."""
    stamp = _time(value)
    if stamp is None:
        return 'unknown time'
    ref = _time(reference) if reference is not None else None
    tz = ref.tzinfo if ref is not None else None
    local = stamp.astimezone(tz)
    time_fmt = '%H:%M:%S' if include_seconds else '%H:%M'
    if ref is not None:
        local_ref = ref.astimezone(tz)
        days = (local_ref.date() - local.date()).days
        if days == 0:
            return f'today {local.strftime(time_fmt)}'
        if days == 1:
            return f'yesterday {local.strftime(time_fmt)}'
    return local.strftime(f'%Y-%m-%d {time_fmt}')


def time_separator(previous, current):
    """A historical boundary from message timestamps, without changing stored messages."""
    before, after = _time(previous), _time(current)
    if before is None or after is None:
        return ''
    minutes = (after - before).total_seconds() / 60
    local_after = after.astimezone()
    local_before = before.astimezone(local_after.tzinfo)
    crossed_day = local_after.date() != local_before.date()
    if minutes < TIME_SEPARATOR_MINUTES and not crossed_day:
        return ''
    if crossed_day and minutes < 60:
        return f'— next day ({_rough(minutes)} later) · {local_after.strftime("%a %Y-%m-%d %H:%M")} —'
    return f'— {_rough(minutes)} later · {local_after.strftime("%a %Y-%m-%d %H:%M")} —'


def _short(value, limit=80):
    value = str(value or '').strip().replace('\n', ' ')
    return value if len(value) <= limit else value[:limit - 1] + '…'


def _plus_days(day, count):
    try:
        return (calendar_date.fromisoformat(day) + timedelta(days=count)).isoformat()
    except (TypeError, ValueError):
        return day


def _item(title, status, date, **extra):
    return {'title': _short(title), 'status': status, 'date': str(date or '')[:10], **extra}


def _today_reference(today, reference=None):
    if reference is not None and _time(reference) is not None:
        return reference
    if today and _time(today) is not None:
        return today
    if today:
        try:
            day = calendar_date.fromisoformat(str(today)[:10])
            tz = datetime.now().astimezone().tzinfo
            return datetime(day.year, day.month, day.day, 12, 0, tzinfo=tz).isoformat()
        except ValueError:
            pass
    return None


def _is_same_local_day(stamp_text, day_str, reference=None):
    if not day_str:
        return False
    stamp = _time(stamp_text)
    if stamp is not None:
        ref = _time(reference) if reference is not None else None
        local = stamp.astimezone(ref.tzinfo if ref is not None else None)
        return local.date().isoformat() == str(day_str)[:10]
    return str(stamp_text or '')[:10] == str(day_str)[:10]


def _is_recent_day(stamp_text, day_str, reference=None):
    stamp = _time(stamp_text)
    if stamp is None:
        return False
    ref = _time(reference) if reference is not None else None
    tz = ref.tzinfo if ref is not None else None
    local = stamp.astimezone(tz)
    if ref is not None:
        ref_day = ref.astimezone(tz).date()
    elif day_str:
        try:
            ref_day = calendar_date.fromisoformat(str(day_str)[:10])
        except ValueError:
            return False
    else:
        return False
    return 0 <= (ref_day - local.date()).days <= 1


def _followup_active_status(followups, record_id, day, reference_iso=None):
    entry = (followups or {}).get((record_id, day))
    if not isinstance(entry, dict):
        return None, None
    status = entry.get('status')
    if status == 'active':
        return None, None
    until = entry.get('snoozed_until')
    if status == 'snoozed' and until and reference_iso:
        t_until, t_ref = _time(until), _time(reference_iso)
        if t_until is not None and t_ref is not None and t_ref >= t_until:
            return None, None
    return status, until


def _state_data_with_meta(task=None, task_history=(), life_rows=(), today='', moods=None, reference=None, followups=None):
    """The current task / plans / life records as one dict, plus mood timestamps and reference."""
    today_stamp = _today_reference(today, reference)
    in_progress, not_in_progress, finished = [], [], []
    if isinstance(task, dict) and isinstance(task.get('title'), str):
        status = task.get('status')
        entry = _item(task['title'], status, task.get('updated_at'), kind='long task')
        if status == 'active':
            entry['next_step'] = _short(task.get('next_step'), 160)
            if task.get('waiting_for'):
                entry['waiting_for'] = _short(task['waiting_for'], 120)
            in_progress.append(entry)
        elif status == 'completed':
            finished.append(entry)
        else:
            not_in_progress.append(entry)
    for old in reversed(list(task_history)):
        if isinstance(old, dict) and isinstance(old.get('title'), str) and (
                not isinstance(task, dict) or old.get('task_id') != task.get('task_id')):
            status = old.get('status', 'completed')
            group = finished if status == 'completed' else not_in_progress
            group.append(_item(old['title'], status, old.get('updated_at'), kind='long task'))
    # Ticket 385: the calendar is shared, so Lan's own records count too (who wrote it is only a label).
    rows = [effective(identity_fields(r), today) for r in life_rows
            if isinstance(r, dict) and isinstance(r.get('title'), str)
            and r.get('kind') in ('event', 'note', 'plan')]
    for plan in (row for row in rows if row['kind'] == 'plan'):
        entry = _item(plan['title'], plan.get('state'), plan.get('updated_at') or plan.get('date'), kind='plan')
        if plan.get('state') == 'active':
            in_progress.append(entry)
        elif plan.get('state') == 'completed':
            finished.append(entry)
        else:
            not_in_progress.append(entry)
    finished.sort(key=lambda item: item['date'], reverse=True)
    # Ticket 385: today and the next EVENT_DAYS days, in time order; anything past MAX_EVENTS is counted, not dropped
    # silently, so he knows to look the rest up.
    last_day = _plus_days(today, EVENT_DAYS)
    upcoming = sorted((r for r in rows if r['kind'] == 'event' and r.get('state', 'active') == 'active' and today <= str(r.get('date') or '') <= last_day),
                      key=lambda r: (r.get('date', ''), r.get('time') or '99:99'))
    events = []
    for r in upcoming[:MAX_EVENTS]:
        actor = r.get('updated_by') or r.get('created_by')
        recent_lan_update = (actor == 'user' and _is_recent_day(r.get('updated_at'), today, today_stamp))
        events.append(_item(
            r['title'], r.get('state'), r.get('date'),
            **({'time': r['time']} if r.get('time') else {}),
            **({'written_by': r['created_by']} if r.get('created_by') in ('user', 'character') else {}),
            **({'updated_at': r['updated_at'], 'updated_by': 'user'} if recent_lan_update else {})))
    hidden_events = max(0, len(upcoming) - MAX_EVENTS)
    mood_slots = {semantic_role(person):slot for person,slot in ((moods or {}).get(today) or {}).items()}
    today_moods = {person: slot.get('emoji') for person, slot in mood_slots.items()
                   if isinstance(slot, dict) and slot.get('emoji')}
    today_mood_times = {person: slot.get('at') for person, slot in mood_slots.items()
                        if isinstance(slot, dict) and slot.get('emoji') and _time(slot.get('at')) is not None}
    todos = []
    for r in rows:
        if r['kind'] != 'note' or r.get('state') != 'active':
            continue
        if r.get('repeat') == 'weekly':
            if not weekly_due(r.get('date'), today):
                continue
            f_status, f_until = _followup_active_status(followups, r.get('id'), today, reference)
            if f_status in ('completed', 'cancelled'):
                continue
            todos.append({**r, 'date': today, '_followup': f_status, '_snoozed_until': f_until})
        else:
            todos.append(r)
    yesterday = _plus_days(today, -1) if today else ''
    if yesterday:
        seen_ids = {r.get('id') for r in todos if r.get('id')}
        for r in rows:
            if (r.get('kind') == 'note' and r.get('repeat') == 'weekly' and r.get('state') == 'active'
                    and r.get('id') not in seen_ids and weekly_due(r.get('date'), yesterday)):
                last_done_day = str(r.get('last_completed_at') or '')[:10]
                f_status, f_until = _followup_active_status(followups, r.get('id'), yesterday, reference)
                if last_done_day != yesterday and f_status not in ('completed', 'cancelled'):
                    todos.append({**r, 'date': yesterday, '_carryover': True, '_followup': f_status, '_snoozed_until': f_until})
    def todo_order(row):
        if row.get('repeat') == 'daily':
            return (2, '')
        day = str(row.get('date') or '')
        return (0 if day == today else 1 if day and day < today else 3, day)

    todos.sort(key=todo_order)
    open_todos = [_item(r['title'], 'unchecked', r.get('date'),
                        **({'repeat': 'daily'} if r.get('repeat') == 'daily' else {}),
                        **({'carryover': True} if r.get('_carryover') else {}),
                        **({'followup': r['_followup']} if r.get('_followup') else {}),
                        **({'snoozed_until': r['_snoozed_until']} if r.get('_snoozed_until') else {}))
                  for r in todos[:MAX_OPEN_TODOS]]
    completed_today_by_lan = sorted(
        (_item(r['title'], 'completed', r.get('completed_at') or r.get('date'),
               completed_at=r.get('completed_at'))
         for r in rows
         if r.get('kind') == 'note' and r.get('state') == 'completed'
         and r.get('updated_by') == 'user'
         and _is_same_local_day(r.get('completed_at'), today, today_stamp)),
        key=lambda item: str(item.get('completed_at') or ''),
        reverse=True,
    )[:MAX_FINISHED]
    in_progress = in_progress[:1 + MAX_PLANS]
    if not (in_progress or not_in_progress or finished or events or todos or today_moods or completed_today_by_lan):
        return None, 0, {}, today_stamp
    data = {'in_progress': in_progress,
            'not_in_progress_paused_or_blocked': not_in_progress[:MAX_PLANS],
            'recently_finished_history': finished[:MAX_FINISHED],
            'calendar_events_today_and_next_3_days': events,
            **({'calendar_events_not_shown': hidden_events} if hidden_events else {}),
            'todays_moods': today_moods,
            'unchecked_todo_count': len(todos),
            'unchecked_todos': open_todos,
            'completed_today_by_lan': completed_today_by_lan}
    data = {key: value for key, value in data.items() if value or key == 'unchecked_todo_count'}
    return data, hidden_events, today_mood_times, today_stamp


def state_brief(task=None, task_history=(), life_rows=(), today='', moods=None, reference=None, cfg=None, followups=None):
    """The same stored state as a few compact lines for the request tail (no JSON field names)."""
    data, hidden_events, mood_times, today_stamp = _state_data_with_meta(
        task, task_history, life_rows, today, moods, reference=reference, followups=followups)
    if data is None:
        return ''
    lines = []
    now = data.get('in_progress') or []
    if now:
        parts = []
        for item in now:
            part = item.get('title') or ''
            if item.get('next_step'):
                part += f" (next: {item['next_step']})"
            elif item.get('kind'):
                part += f" ({item['kind']})"
            if item.get('waiting_for'):
                part += f" (waiting for: {item['waiting_for']})"
            parts.append(part)
        lines.append('now: ' + '; '.join(parts))
    else:
        lines.append('now: nothing active')
    hold = data.get('not_in_progress_paused_or_blocked') or []
    if hold:
        held = []
        for item in hold:
            details = ', '.join(str(value) for value in (item.get('status'), item.get('date')) if value)
            held.append((item.get('title') or '') + (f' [{details}]' if details else ''))
        lines.append('hold: ' + '; '.join(held))
    events = data.get('calendar_events_today_and_next_3_days') or []
    if events:
        shown = []
        for item in events:
            when = str(item.get('date') or '')[5:]
            if item.get('time'):
                when += ' ' + str(item['time'])
            source = ' [' + identity_text('{' + item['written_by'] + '_name}', cfg) + ']' if item.get('written_by') else ''
            updated = ''
            if item.get('updated_by') == 'user' and item.get('updated_at'):
                updated = f" (updated {local_time_label(item['updated_at'], reference=today_stamp)})"
            shown.append((when + ' ' + (item.get('title') or '')).strip() + source + updated)
        lines.append('next: ' + '; '.join(shown))
    if hidden_events:
        lines.append(prompts.fill(prompts.text('life.state.more_events'), {'count': hidden_events}))
    todos = data.get('unchecked_todos') or []
    if todos:
        def _todo_tag(item):
            base = (' [daily]' if item.get('repeat') == 'daily'
                    else f" [unconfirmed from yesterday {item['date']}]" if item.get('carryover')
                    else ' [today]' if item.get('date') == today
                    else f" [overdue {item['date']}]" if item.get('date') and item['date'] < today
                    else f" [upcoming {item['date']}]" if item.get('date') else '')
            if item.get('followup') == 'snoozed':
                until = item.get('snoozed_until') or 'later'
                return base + f' [snoozed until {until}]'
            if item.get('followup') == 'reminded':
                return base + ' [reminded once]'
            return base
        titles = ', '.join(item['title'] + _todo_tag(item) for item in todos[:3])
        extra = ', …' if len(todos) > 3 else ''
        lines.append(f"open to-dos ({data.get('unchecked_todo_count', len(todos))}): {titles}{extra}")
    done = data.get('recently_finished_history') or []
    if done:
        titles = '; '.join(item.get('title') or '' for item in done[:3])
        lines.append(f'done recently ({len(done)}): {titles}')
    checked_today = data.get('completed_today_by_lan') or []
    if checked_today:
        checked_items = []
        for item in checked_today:
            when = (f" ({local_time_label(item['completed_at'], reference=today_stamp)})"
                    if _time(item.get('completed_at')) is not None else '')
            checked_items.append((item.get('title') or '') + when)
        lines.append(identity_text('checked today by {user_name}: ', cfg) + '; '.join(checked_items))
    moods = data.get('todays_moods') or {}
    if moods:
        mood_parts = []
        for person, emoji in moods.items():
            at = mood_times.get(person)
            person = identity_text('{' + person + '_name}', cfg) if person in ('user', 'character') else person
            if at:
                mood_parts.append(f'{person}: {emoji} (updated {local_time_label(at, reference=today_stamp)})')
            else:
                mood_parts.append(f'{person} {emoji}')
        lines.append('today: ' + ', '.join(mood_parts))
    text = prompts.fill(prompts.text('life.state.brief'), {'lines': '\n'.join(lines)})
    text += '\n' + prompts.text('life.state.brief.rules')
    return text


def due_life_clues(life_rows, today, *, checks=None, followups=None, reference=None):
    """Compact due/carryover life items for autonomous memory recall queries."""
    rows = [effective(r, today) for r in (life_rows or ()) if isinstance(r, dict)]
    day_checks = ((checks or {}).get('days') or {})
    yesterday = _plus_days(today, -1) if today else ''
    clues = []
    for r in rows:
        if r.get('kind') == 'note' and r.get('state') == 'active':
            rep = r.get('repeat')
            if rep == 'weekly':
                if weekly_due(r.get('date'), today):
                    f_status, _ = _followup_active_status(followups, r.get('id'), today, reference)
                    if f_status not in ('completed', 'cancelled', 'snoozed'):
                        clues.append(f"{r['title']} (today)")
                elif yesterday and weekly_due(r.get('date'), yesterday):
                    y_state = (day_checks.get(yesterday) or {}).get(r.get('id'), {}).get('state')
                    last_done_day = str(r.get('last_completed_at') or '')[:10]
                    f_status, _ = _followup_active_status(followups, r.get('id'), yesterday, reference)
                    if y_state != 'completed' and last_done_day != yesterday and f_status not in ('completed', 'cancelled', 'snoozed'):
                        clues.append(f"{r['title']} (unconfirmed from yesterday)")
            elif rep != 'daily' and r.get('date') == today:
                clues.append(f"{r['title']} (today)")
        elif r.get('kind') == 'event' and r.get('state', 'active') == 'active' and r.get('date') == today:
            when = f" {r['time']}" if r.get('time') else ''
            clues.append(f"{r['title']} ({today}{when})")
    return clues
