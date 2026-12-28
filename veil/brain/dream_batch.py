"""Dream model input and the receipt of exactly what fit in the request."""
import json
import sqlite3

from veil.brain.consolidation_state import inputs_summary_for
from veil.brain.content_safety import contains_secret
from veil.brain.event_story import preview
from veil.brain.recall.brain_retrieval import search_rows
from veil.brain.storage.primitives import json_fingerprint, sha256_hex, short_text
from veil.core.facts import estimate_request_tokens, request_byte_size


def dream_anchors(db, chosen_new, old_mems, chosen_auto, sources, anchor_limit, completed):
    pool = {m['id']: m for m in old_mems}
    linked_ids = {key for m in chosen_new for key in m.get('links') or ()}
    linked_events = {key for m in chosen_new for key in m.get('candidate_links') or ()}
    linked = [m for m in old_mems if m['id'] in linked_ids or m['event_id'] in linked_events]
    quiet = sorted((m for m in old_mems if m.get('event_status') in ('open', 'uncertain')),
                   key=lambda m: (m['last_active'] or m['created'], m['id']))
    window = [quiet[(completed + i) % len(quiet)] for i in range(min(2, max(1, anchor_limit - 1), len(quiet)))]
    hits = []
    if db and (sources or len({m['id'] for m in linked + window}) < anchor_limit):
        query = [s['text'] for s in sources.values()]
        if not query:
            query = [f"{m['title']} {m['body'][:240]} {m['why_remembered']}" for m in chosen_new]
            query.extend(f"{a['decision']} {a['focus']}" for a in chosen_auto)
        try:
            rows, _ = search_rows(db, '\n'.join(query), limit=anchor_limit + len(chosen_new))
            hits = [pool[r['id']] for r in rows if r['id'] in pool]
        except (OSError, sqlite3.Error):
            pass
    important = sorted((m for m in old_mems if m['pinned'] or m['importance'] >= 7),
                       key=lambda m: (not m['pinned'], -m['importance'], m['id']))
    direct = hits[:anchor_limit - len(window)] if sources else []
    ordered = direct + window + linked + hits + important
    return list({m['id']: m for m in ordered}.values())[:anchor_limit]


def batch_key(batch):
    existing = batch['existing_cognition']
    return json_fingerprint([
        [(m['id'], m['fingerprint']) for m in batch['new_memories']],
        [(m['id'], m['fingerprint'], m.get('ending_evidence')) for m in batch['anchor_memories']],
        [(a['started_at'], a['fingerprint']) for a in batch['autonomy_items']],
        json_fingerprint([existing['facts'], existing['growth'], [r['text'] for r in existing['relationship_items']]])[:12],
    ])[:24]


def build_payload(batch, *, as_of, excerpt_chars=260):
    def pack_mem(m):
        full = m['event_story'] or m['body']
        item = {
            'ref': 'memory:' + m['id'], 'memory_id': m['id'], 'created': m['created'][:19],
            'importance': m['importance'], 'pinned': m['pinned'], 'title': short_text(m['title'], 100),
            'excerpt': preview(full, excerpt_chars), 'truncated': len(full) > excerpt_chars,
            **({'why_remembered': short_text(m['why_remembered'], 120)} if m['why_remembered'] else {}),
            **({'meaning': short_text(m['meaning'], 120)} if m['meaning'] else {}),
            **({'user_chat_refs': m['chat_refs']} if m['chat_refs'] else {}),
        }
        if m['event_id']:
            item.update(event_ref='event:' + m['event_id'], stage_count=m['stage_count'],
                        status=m.get('event_status'), locked=bool(m.get('locked')),
                        **({'event_first_at': m['event_first_at']} if m.get('event_first_at') else {}))
            # A partial quote cannot prove that an event ended.
            ending = m.get('ending_evidence')
            if ending and all(len(quote) <= excerpt_chars for quote in ending.values()):
                item['ending_evidence'] = ending
        return item

    existing, source_chats = batch['existing_cognition'], batch.get('source_chats') or {}
    return {
        'as_of': as_of,
        **({'previous_night': batch['previous_night']} if batch.get('previous_night') else {}),
        'existing_cognition': {
            'facts': existing['facts'], 'growth': existing['growth'],
            'section_capacity': existing.get('section_capacity') or {}, 'lan_text': existing.get('lan_text') or {},
            'relationship': existing['relationship_items'], 'ongoing': existing['ongoing_items'],
        },
        'new_experiences': [{**pack_mem(m), **({'source_chat': source_chats[m['id']]} if m['id'] in source_chats else {})}
                            for m in batch['new_memories']],
        'related_past_anchors': [pack_mem(m) for m in batch['anchor_memories']],
        'autonomous_experiences': [
            {'ref': a['id'], 'started_at': a['started_at'][:19], 'result': a['result'], 'decision': short_text(a['decision'], 180),
             'focus': short_text(a['focus'], 120), **({'next_step': a['next_step']} if a.get('next_step') else {}),
             'ok_tools': a['ok_tools'][:4], 'lab_files_changed': a['lab_files_changed'][:4]}
            for a in batch['autonomy_items']
        ],
    }


def _input_sizes(batch):
    new = len(batch['new_memories'])
    anchors = len(batch['anchor_memories'])
    activity = len(batch['autonomy_items'])
    if limit := batch.get('batch_limit'):
        # Split the retry allowance between sources, giving unused places to the other.
        anchors = min(anchors, limit - 1)
        activity = min(activity, max(limit // 2, limit - new))
        new = min(new, limit - activity)

    yield new, anchors, activity, float('inf')
    yield new, anchors, activity, 800
    for excerpt in (260, 180, 120):
        yield new, anchors, activity, excerpt
        # Drop optional anchors first. Keep one item per source until the shortest excerpt.
        keep_new, keep_anchors, keep_activity = new, anchors, activity
        while keep_anchors > 2:
            keep_anchors = max(2, keep_anchors - 2)
            yield new, keep_anchors, activity, excerpt
        while keep_activity > 1:
            keep_activity = max(1, keep_activity - 2)
            yield new, keep_anchors, keep_activity, excerpt
        while keep_new > 1:
            keep_new = max(1, keep_new - 2)
            yield keep_new, keep_anchors, keep_activity, excerpt
    while keep_anchors:
        keep_anchors -= 1
        yield keep_new, keep_anchors, keep_activity, excerpt
    if keep_new and keep_activity:
        yield 1, 0, 0, excerpt


def fit_messages(system, batch, max_tokens, *, as_of, calibration):
    seen = set()
    for new, anchors, activity, excerpt in _input_sizes(batch):
        selected = dict(batch, new_memories=batch['new_memories'][:new],
                        anchor_memories=batch['anchor_memories'][:anchors],
                        autonomy_items=batch['autonomy_items'][:activity])
        payload = build_payload(selected, as_of=as_of, excerpt_chars=excerpt)
        # Shorter limits can yield the same text, including the same complete quotes.
        content = json.dumps(payload, ensure_ascii=False, allow_nan=False)
        key = sha256_hex(content)
        if key in seen:
            continue
        seen.add(key)
        if contains_secret(payload, system):
            return None, 0, 0, 'sensitive_payload', None
        messages = [{'role': 'system', 'content': system},
                    {'role': 'user', 'content': content}]
        tokens = estimate_request_tokens(messages, calibration=calibration)
        if tokens <= max_tokens:
            sent = _delivery_receipt(selected, payload, trimmed_new=len(batch['new_memories']) - new,
                                     trimmed_auto=len(batch['autonomy_items']) - activity)
            return messages, tokens, request_byte_size(messages), '', sent
    return None, 0, 0, 'payload_too_large', None


def ongoing_versions(items):
    return {'ongoing:' + item['id']: json_fingerprint(item) for item in items if item['id']}


def _delivery_receipt(selected, payload, *, trimmed_new, trimmed_auto):
    ongoing = ongoing_versions(payload['existing_cognition']['ongoing'])
    refs = set(ongoing)
    refs.update(a['ref'] for a in payload['autonomous_experiences'])
    receipt = {k: selected.get(k) or [] for k in ('autonomy_items', 'active_memory_ids', 'active_autonomy_ids')}
    receipt['ongoing_versions'] = ongoing
    for group, wire in (('new_memories', 'new_experiences'), ('anchor_memories', 'related_past_anchors')):
        receipt[group] = []
        for item, shown in zip(selected[group], payload[wire], strict=True):
            receipt[group].append(dict(item, whole=not shown['truncated'], ending_evidence=shown.get('ending_evidence', {})))
            refs.add(shown['ref'])
            refs.update(shown.get('user_chat_refs', ()))
            if 'event_ref' in shown:
                refs.add(shown['event_ref'])
            if 'source_chat' in shown:
                refs.add(shown['source_chat']['ref'])
    summary = inputs_summary_for(dict(selected, trimmed_new_count=trimmed_new, trimmed_auto_count=trimmed_auto))
    return dict(receipt, batch_key=batch_key(selected), batch_refs=sorted(refs), more=selected.get('more', False),
                existing_cognition={k: selected['existing_cognition'][k] for k in ('facts', 'growth')}, inputs_summary=summary)
