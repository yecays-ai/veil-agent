"""Shared calendar and task facts for chat and autonomous wakes."""
from datetime import date as calendar_date, datetime, timedelta

from veil import prompts
from veil.core.agent_types import identity_fields, identity_text, is_shared_chat_message, semantic_role
from veil.life.life_records import current_weekly_check, effective, weekly_occurrence

TIME_SEPARATOR_MINUTES = 15
MAX_OPEN_TODOS = 3
MAX_EVENTS = 6
EVENT_DAYS = 3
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
    for row in reversed(rows):
        if not is_shared_chat_message(row):
            continue
        row_time = _time(row.get('time'))
        if row_time is None or row_time > current:
            continue
        if row.get('role') == 'user':
            last_lan = row_time
            break
        if row.get('role') == 'assistant' and (run := row.get('autonomy_run_id')):
            proactive[run] = max(row_time, proactive.get(run, row_time))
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


def _weekly_open(rows, today, checks, reference):
    days = (checks or {}).get('days', {})
    for row in rows:
        if row.get('kind') != 'note' or row.get('repeat') != 'weekly' or row.get('state') != 'active':
            continue
        day = weekly_occurrence(row.get('date'), today)
        if not day:
            continue
        entry = current_weekly_check(days.get(day, {}).get(row.get('id'), {}),
                                     _time(reference) or datetime.now().astimezone())
        if entry.get('state') == 'completed' or entry.get('followup') == 'cancelled':
            continue
        if not entry and (row.get('last_completion_day') == day or
                          _is_same_local_day(row.get('last_completed_at'), day, reference)):
            continue
        yield {**row, 'date': day, '_carryover': day != today, '_followup': entry.get('followup'),
               '_snoozed_until': entry.get('snoozed_until')}


def _task_lines(task, history, rows):
    active, held, finished = [], [], []

    def add(row, kind, status, date):
        title = _short(row['title'])
        day = str(date or '')[:10]
        if status == 'completed':
            finished.append((day, title))
        elif status == 'active' and kind:
            step = _short(row.get('next_step'), 160) if kind == 'long task' else ''
            title += f' (next: {step})' if step else f' ({kind})'
            if kind == 'long task' and (waiting := _short(row.get('waiting_for'), 120)):
                title += f' (waiting for: {waiting})'
            active.append(title)
        else:
            details = ', '.join(str(value) for value in (status, day) if value)
            held.append(title + (f' [{details}]' if details else ''))

    if isinstance(task, dict) and isinstance(task.get('title'), str):
        add(task, 'long task', task.get('status'), task.get('updated_at'))
    for old in reversed(list(history)):
        if isinstance(old, dict) and isinstance(old.get('title'), str) and (
                not isinstance(task, dict) or old.get('task_id') != task.get('task_id')):
            add(old, None, old.get('status', 'completed'), old.get('updated_at'))
    for row in rows:
        if row['kind'] == 'plan':
            add(row, 'plan', row.get('state'), row.get('updated_at') or row.get('date'))
    lines = ['now: ' + ('; '.join(active[:1 + MAX_PLANS]) if active else 'nothing active')]
    if held:
        lines.append('hold: ' + '; '.join(held[:MAX_PLANS]))
    finished.sort(key=lambda item: item[0], reverse=True)
    return lines, [title for _, title in finished[:MAX_FINISHED]], bool(active)


def _calendar_lines(rows, today, reference, cfg):
    last = _plus_days(today, EVENT_DAYS)
    upcoming = sorted((r for r in rows if r['kind'] == 'event' and r.get('state', 'active') == 'active'
                       and today <= str(r.get('date') or '') <= last),
                      key=lambda r: (r.get('date', ''), r.get('time') or '99:99'))
    shown = []
    for row in upcoming[:MAX_EVENTS]:
        when = row['date'][5:10] + (' ' + row['time'] if row.get('time') else '')
        text = (when + ' ' + _short(row['title'])).strip()
        author = row.get('created_by')
        if author in ('user', 'character'):
            text += ' [' + identity_text('{' + author + '_name}', cfg) + ']'
        if (row.get('updated_by') or author) == 'user' and _is_recent_day(row.get('updated_at'), today, reference):
            text += f" (updated {local_time_label(row['updated_at'], reference=reference)})"
        shown.append(text)
    if shown:
        yield 'next: ' + '; '.join(shown)
    if len(upcoming) > MAX_EVENTS:
        yield prompts.fill(prompts.text('life.state.more_events'), {'count': len(upcoming) - MAX_EVENTS})


def _todo_text(row, today):
    day = str(row.get('date') or '')[:10]
    if row.get('repeat') == 'daily':
        tag = ' [daily]'
    elif row.get('_carryover'):
        tag = f' [unconfirmed from yesterday {day}]'
    elif day == today:
        tag = ' [today]'
    elif day:
        tag = f' [overdue {day}]' if day < today else f' [upcoming {day}]'
    else:
        tag = ''
    if row.get('_followup') == 'snoozed':
        tag += f" [snoozed until {row.get('_snoozed_until') or 'later'}]"
    elif row.get('_followup') == 'reminded':
        tag += ' [reminded once]'
    return _short(row['title']) + tag


def _checked_today(rows, today, checks, reference):
    yesterday = (checks or {}).get('days', {}).get(_plus_days(today, -1), {})
    completed = [(r.get('completed_at'), r['title']) for r in rows
                 if r['kind'] == 'note' and r.get('state') == 'completed' and r.get('updated_by') == 'user']
    for row in rows:
        if row['kind'] != 'note' or row.get('repeat') != 'weekly':
            continue
        entry = yesterday.get(row.get('id'), {})
        if entry.get('state') == 'completed' and semantic_role(entry.get('by')) == 'user':
            completed.append((entry.get('at'), row['title']))
    completed = [(at, title) for at, title in completed if _is_same_local_day(at, today, reference)]
    completed.sort(key=lambda pair: str(pair[0] or ''), reverse=True)
    for at, title in completed[:MAX_FINISHED]:
        when = f' ({local_time_label(at, reference=reference)})' if _time(at) else ''
        yield _short(title) + when


def state_brief(task=None, task_history=(), life_rows=(), today='', moods=None, reference=None, cfg=None, checks=None):
    reference = _today_reference(today, reference)
    rows = [effective(identity_fields(r), today) for r in life_rows
            if isinstance(r, dict) and isinstance(r.get('title'), str) and r.get('kind') in ('event', 'note', 'plan')]
    lines, finished, active = _task_lines(task, task_history, rows)
    lines.extend(_calendar_lines(rows, today, reference, cfg))

    def todo_order(row):
        if row.get('repeat') == 'daily':
            return (2, '')
        day = str(row.get('date') or '')
        return (0 if day == today else 1 if day and day < today else 3, day)

    todos = [r for r in rows if r['kind'] == 'note' and r.get('state') == 'active' and r.get('repeat') != 'weekly']
    todos.extend(_weekly_open(rows, today, checks, reference))
    if todos:
        todos.sort(key=todo_order)
        titles = ', '.join(_todo_text(row, today) for row in todos[:MAX_OPEN_TODOS])
        extra = ', …' if len(todos) > MAX_OPEN_TODOS else ''
        lines.append(f'open to-dos ({len(todos)}): {titles}{extra}')
    if finished:
        lines.append(f"done recently ({len(finished)}): " + '; '.join(finished))
    checked = list(_checked_today(rows, today, checks, reference))
    if checked:
        lines.append(identity_text('checked today by {user_name}: ', cfg) + '; '.join(checked))

    mood_parts = []
    slots = {semantic_role(person): slot for person, slot in ((moods or {}).get(today) or {}).items()}
    for person, slot in slots.items():
        if isinstance(slot, dict) and (emoji := slot.get('emoji')):
            label = identity_text('{' + person + '_name}', cfg) if person in ('user', 'character') else person
            at = slot.get('at')
            mood_parts.append(f'{label}: {emoji} (updated {local_time_label(at, reference=reference)})' if _time(at) else f'{label} {emoji}')
    if mood_parts:
        lines.append('today: ' + ', '.join(mood_parts))
    if not active and len(lines) == 1:
        return ''
    text = prompts.fill(prompts.text('life.state.brief'), {'lines': '\n'.join(lines)})
    return text + '\n' + prompts.text('life.state.brief.rules')


def due_life_clues(life_rows, today, *, checks=None, reference=None):
    """Compact due/carryover life items for autonomous memory recall queries."""
    rows = [effective(r, today) for r in life_rows if isinstance(r, dict) and isinstance(r.get('title'), str)]
    clues = [f"{r['title']} ({'unconfirmed from yesterday' if r['_carryover'] else 'today'})"
             for r in _weekly_open(rows, today, checks, _today_reference(today, reference))
             if r['_followup'] != 'snoozed']
    for r in rows:
        if r.get('kind') == 'note' and r.get('state') == 'active' and r.get('repeat') not in ('daily', 'weekly') and r.get('date') == today:
            clues.append(f"{r['title']} (today)")
        elif r.get('kind') == 'event' and r.get('state', 'active') == 'active' and r.get('date') == today:
            when = f" {r['time']}" if r.get('time') else ''
            clues.append(f"{r['title']} ({today}{when})")
    return clues
