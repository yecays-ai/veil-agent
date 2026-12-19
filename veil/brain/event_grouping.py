"""Select event candidates and ask the model whether a new stage belongs to one."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime

from veil import prompts
from veil.brain.json_response import parse_json_object
from veil.brain.event_story import is_retired, preview, render_stages
from veil.brain.storage import brain_events
from veil.brain.storage.brain_read import BrainRead, record_time


MIN_MERGE_CONFIDENCE = 0.6


def _first_sentence(text, limit=140):
    text = ' '.join((text or '').split())
    if not text:
        return ''
    for index, char in enumerate(text):
        if char in '。！？.!?' and index >= 4:
            return text[:index + 1]
    return text[:limit]


def rank(stage, events, hits):
    owners = {event.get('memory_id'): event['event_id'] for event in events}
    scores = {}
    for hit in hits:
        if owner := owners.get(hit['id']):
            score, reasons = scores.get(owner, (0, []))
            scores[owner] = score + 4, [*reasons, 'memory search hit']
    now = record_time(stage['at']) or record_time(stage['saved_at'])
    for event in events[:5]:
        last = record_time(event.get('last_at'))
        if last and abs((now - last).total_seconds()) <= 3 * 86400:
            key = event['event_id']
            score, reasons = scores.get(key, (0, []))
            scores[key] = score + 1, [*reasons, 'recent event']
    return sorted(scores.items(), key=lambda pair: pair[1][0], reverse=True)


def candidates(db_path, ranked):
    """Grouping only owns a read snapshot. It cannot modify the role or its memory."""
    ids = [key for key, _ in ranked]
    candidates = []
    with BrainRead(db_path) as reader:
        db = reader.connection
        db.execute('BEGIN')
        rows = {r['event_id']: r for r in brain_events.read_rows(db, 'events', event_ids=ids)}
        for key, (_, signals) in ranked:
            row = rows.get(key)
            if not row or is_retired(row):
                continue
            # Use the same snapshot for the story and its two most recent stages.
            recent = db.execute(
                "SELECT at,text FROM event_stages WHERE event_id=? AND state='committed' "
                "ORDER BY julianday(COALESCE(at,json_extract(payload_json,'$.saved_at'))) DESC,"
                "ord DESC,stage_id DESC LIMIT 2", (key,)).fetchall()
            story = row.get('story') or render_stages(brain_events.ordered_stages(
                brain_events.read_rows(db, 'event-stages', key, stage_scope='committed')))
            candidates.append({'event_id': key, 'title': row.get('title'), 'signals': signals,
                               'span': [row.get('first_at'), row.get('last_at')],
                               'story': preview(story, 800), 'recent': [
                                   f'{str(at)[:16]} {preview(text or "", 800)}' for at, text in reversed(recent)]})
    return rows, candidates


def decide(stage, title, candidates, evidence, model):
    """One relationship decision, using only the supplied candidates and their evidence."""
    new_text = str(stage.get('text') or '')
    grouping_text = new_text
    if len(new_text) > 4000:
        # Ticket 421 review: a long stage's ending can be the part that says what it continues.
        # Send head and tail instead of silently dropping everything after the opening.
        head, tail = 2600, 1400
        grouping_text = new_text[:head] + ' …[middle omitted]… ' + new_text[-tail:]
    payload = {'new_stage': {'title': title, 'text': grouping_text,
                             **({'text_truncated': True, 'full_chars': len(new_text)}
                                if len(new_text) > 4000 else {}),
                             'at': stage['at']},
               'evidence': evidence, 'candidates': candidates}
    content = json.dumps(payload, ensure_ascii=False)
    while len(content) > 24000 and candidates:
        # Keep the request bounded without cutting the JSON itself.
        candidates = candidates[:-1]
        payload['candidates'] = candidates
        content = json.dumps(payload, ensure_ascii=False)
    if not candidates:
        return None
    messages = [
        {'role': 'system', 'content': prompts.text('memory.event.group')},
        {'role': 'user', 'content': content},
    ]
    try:
        output = model(messages, 'event-group', 400)[0]
        payload = parse_json_object(output)
    except Exception:
        return None
    if not isinstance(payload, dict) or 'event_id' not in payload:
        return None
    chosen = payload.get('event_id')
    if chosen is not None and chosen not in [item['event_id'] for item in candidates]:
        return None
    try:
        confidence = max(0.0, min(1.0, float(payload.get('confidence'))))
    except (TypeError, ValueError):
        confidence = 0.5
    return {'event_id': chosen, 'confidence': confidence}


def new_event(stage, title, candidate_ids, status):
    when = record_time(stage.get('at')) or record_time(stage.get('saved_at')) or datetime.now().astimezone()
    event_id = 'e-' + when.strftime('%Y%m%d') + '-' + hashlib.sha1(
        f'{stage["stage_id"]}|{title}'.encode('utf-8')).hexdigest()[:6]
    return {'event_id': event_id, 'title': (title or _first_sentence(stage['text'], 60) or 'Event')[:100],
            'status': status, 'first_at': stage['at'], 'last_at': stage['at'],
            'first_saved_at': stage.get('saved_at'), 'last_saved_at': stage.get('saved_at'),
            'stage_count': 0, 'dirty': False,
            'candidate_links': candidate_ids}
