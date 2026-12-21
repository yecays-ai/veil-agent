"""Read-only views over delivered chat, plus the user-selected anniversary."""
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
import json


from veil.chat.interactions import chat_rows, project_message_states


def _rows(chat):
    return [row for row in chat_rows(chat)
            if row.get('role') in ('user', 'assistant') and not row.get('recalled')]


def _day(row):
    try:
        return datetime.fromisoformat(row.get('time') or '').astimezone().date()
    except ValueError:
        return None


def _view(row):
    return {'id': row['message_id'], 'sender': row['role'], 'time': row.get('time'),
            'text': row.get('content') or ''}


def search(chat, query):
    target = query.get('id', [''])[0]
    if target:
        rows = _rows(chat)
        index = next((i for i, row in enumerate(rows) if row['message_id'] == target), None)
        if index is None:
            return 404, {'error': '这条消息已经不在聊天记录里。'}
        return 200, {'items': [_view(row) for row in rows[max(0, index - 5):index + 6]]}
    term = query.get('q', [''])[0].strip().casefold()
    try:
        offset = max(0, int(query.get('offset', ['0'])[0]))
        day = date.fromisoformat(query['day'][0]) if 'day' in query else None
    except ValueError:
        return 400, {'error': '搜索条件不正确。'}
    favorites = query.get('favorites') == ['1']
    if not term and day is None and not favorites:
        return 200, {'items': [], 'more': False}
    stars = project_message_states(chat) if favorites else {}
    matches = [row for row in reversed(_rows(chat))
               if (day is None or _day(row) == day) and term in (row.get('content') or '').casefold()
               and (not favorites or row.get('favorite') or stars.get(row['message_id'], {}).get('character_favorite'))]
    return 200, {'items': [{**_view(row), 'favorite': bool(row.get('favorite')),
                            'character_favorite': bool(stars.get(row['message_id'], {}).get('character_favorite'))}
                           for row in matches[offset:offset + 30]],
                 'more': len(matches) > offset + 30}


def together(chat, body=None):
    today = date.today()
    name = f'{chat.cfg.id}/together.json'
    if body is not None:
        raw = body.get('since')
        try:
            start = date.fromisoformat(raw) if raw else None
            if not isinstance(raw, str) or (start and start > today):
                raise ValueError
        except (TypeError, ValueError):
            return 400, {'error': '请选择今天或更早的日期。'}
        chat.store.replace(name, {'since': start.isoformat() if start else ''})
        return 200, {'ok': True}
    try:
        saved = json.loads((chat.store.root / name).read_text(encoding='utf-8'))
    except FileNotFoundError:
        saved = {}
    since = date.fromisoformat(saved['since']) if saved.get('since') else None
    counts, voices = Counter(), defaultdict(set)
    rows = _rows(chat)
    for row in rows:
        if (day := _day(row)) and day <= today:
            counts[day] += 1
            voices[day].add(row['role'])
    streak = 0
    cursor = today if len(voices[today]) == 2 else today - timedelta(days=1)
    while len(voices[cursor]) == 2:
        streak += 1
        cursor -= timedelta(days=1)
    keepsakes = [{'id': row['message_id'], 'text': row['content'][:140]}
                 for row in reversed(rows) if row.get('favorite') and (row.get('content') or '').strip()][:8]
    return 200, {'since': since.isoformat() if since else '', 'today': today.isoformat(),
                 'keepsakes': keepsakes,
                 'days': (today - since).days + 1 if since else None,
                 'streak': streak, 'lit_today': len(voices[today]) == 2,
                 'activity': {day.isoformat(): count for day, count in counts.items()
                              if (today - day).days < 364}}
