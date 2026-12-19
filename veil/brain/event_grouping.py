"""Select event candidates and ask the model whether a new stage belongs to one."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime

from veil import prompts
from veil.brain.event_story import is_retired, preview
from veil.brain.json_response import parse_json_object
from veil.brain.storage.brain_read import record_time


MIN_MERGE_CONFIDENCE = 0.6


def _first_sentence(text, limit=140):
    text = ' '.join((text or '').split())
    if not text:
        return ''
    for index, char in enumerate(text):
        if char in '。！？.!?' and index >= 4:
            return text[:index + 1]
    return text[:limit]


def _candidate_scores(service, stage, title, events):
    scores = {}
    now = record_time(stage.get('at')) or record_time(stage.get('saved_at')) or datetime.now().astimezone()

    def add(event_id, points, reason):
        row = scores.setdefault(event_id, {'score': 0.0, 'reasons': []})
        row['score'] += points
        row['reasons'].append(reason)

    ids = []
    try:
        # Ticket 421: the whole stage is the query up to the embedding budget; a long development
        # must not be grouped from its opening only. The grouping model still sees the full text.
        query = f'{title}\n{stage["text"]}'
        cap = int(service.settings.get('search_query_chars') or 0)
        if cap > 0:
            query = query[:cap]
        hits = service.memory.call('breath_search', {'query': query, 'max_results': 8}, search_rows=True)
        ids = [hit['id'] for hit in hits]
    except Exception:
        ids = []
    owners = {event['memory_id']: event['event_id'] for event in events
              if isinstance(event.get('memory_id'), str)}
    for memory_id in ids:
        if memory_id in owners:
            add(owners[memory_id], 4, 'memory search hit')
    for event in events[:5]:
        last = record_time(event.get('last_at'))
        if last is not None and abs((now - last).total_seconds()) <= 3 * 86400:
            add(event['event_id'], 1, 'recent event')
    return scores


def _model_choose(service, stage, ranked, title, events):
    """One structured decision over the candidate events and the raw evidence. None on any failure."""
    candidates = []
    for event_id, info in ranked[:5]:
        event = events.get(event_id)
        if not event or is_retired(event):
            continue
        recent = [f"{str(row.get('at'))[:16]} {preview(str(row.get('text') or ''), 800)}"
                  for row in service.stages(event_id)[-2:]]
        # Ticket 421: the existing story is part of the comparison. Deciding from two recent stages
        # alone made different discussions look alike.
        story = preview(str(event.get('story') or service._story(event_id) or ''), 800)
        candidates.append({'event_id': event_id, 'title': event.get('title'),
                           'span': [event.get('first_at'), event.get('last_at')],
                           'story': story, 'recent': recent, 'signals': info['reasons']})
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
               'evidence': service._evidence_preview(record_time(stage.get('at')) or record_time(stage.get('saved_at'))
                                                  or datetime.now().astimezone(), stage.get('source')),
               'candidates': candidates}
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
        output = service._event_model(messages, 'event-group', 400)[0]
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


def _new_event(stage, title, candidate_ids, status):
    when = record_time(stage.get('at')) or record_time(stage.get('saved_at')) or datetime.now().astimezone()
    event_id = 'e-' + when.strftime('%Y%m%d') + '-' + hashlib.sha1(
        f'{stage["stage_id"]}|{title}'.encode('utf-8')).hexdigest()[:6]
    return {'event_id': event_id, 'title': (title or _first_sentence(stage['text'], 60) or 'Event')[:100],
            'status': status, 'first_at': stage['at'], 'last_at': stage['at'],
            'first_saved_at': stage.get('saved_at'), 'last_saved_at': stage.get('saved_at'),
            'stage_count': 0, 'dirty': False,
            'candidate_links': candidate_ids}


def attach(service, stage, title):
    active = service.visible_events()
    scores = _candidate_scores(service, stage, title, active)
    if not scores:
        status = 'uncertain' if active else 'open'
        return _new_event(stage, title, [], status), False, 0.4
    ranked = sorted(scores.items(), key=lambda item: item[1]['score'], reverse=True)
    # Similar words/day only produce candidates. The merge itself must be an event-relationship decision;
    # a high score alone never merges (review of #407).
    events = {}
    decision = None
    if service.model is not None:
        ids = [event_id for event_id, _ in ranked[:5]]
        events = {row['event_id']: row for row in service._read_events('events', event_ids=ids)}
        decision = _model_choose(service, stage, ranked, title, events)
    if decision is not None and decision['confidence'] >= MIN_MERGE_CONFIDENCE:
        if decision['event_id'] is None:
            # The model saw the candidates and judged this a separate event: create it normally
            # instead of parking it as "uncertain" like a failed model call.
            return _new_event(stage, title, [], 'open'), False, decision['confidence']
        event = events.get(decision['event_id'])
        if event is None or is_retired(event) or not service._visible(event):
            return _new_event(stage, title, [], 'uncertain'), False, decision['confidence']
        return event, True, decision['confidence']
    links = [event_id for event_id, _ in ranked[:3]]
    confidence = decision['confidence'] if decision else round(min(0.9, ranked[0][1]['score'] / 8), 2)
    return _new_event(stage, title, links, 'uncertain'), False, confidence
