"""Dream model input and the receipt of exactly what fit in the request."""
import json
import sqlite3

from veil.brain.consolidation_state import inputs_summary_for
from veil.brain.content_safety import contains_secret
from veil.brain.recall.brain_retrieval import search_rows
from veil.brain.storage.primitives import json_fingerprint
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
            query = [f"{m['title']} {m['body']} {m['why_remembered']}" for m in chosen_new]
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


def pack_memory(m):
    item = {
        'ref': 'memory:' + m['id'], 'memory_id': m['id'], 'created': m['created'][:19],
        'importance': m['importance'], 'pinned': m['pinned'], 'title': m['title'],
        'excerpt': m['event_story'] or m['body'],
        **({'why_remembered': m['why_remembered']} if m['why_remembered'] else {}),
        **({'meaning': m['meaning']} if m['meaning'] else {}),
        **({'user_chat_refs': m['chat_refs']} if m['chat_refs'] else {}),
    }
    if m['event_id']:
        item.update(event_ref='event:' + m['event_id'], stage_count=m['stage_count'],
                    status=m.get('event_status'), locked=bool(m.get('locked')),
                    **({'event_first_at': m['event_first_at']} if m.get('event_first_at') else {}))
        # A partial quote cannot prove that an event ended.
        ending = m.get('ending_evidence')
        if ending:
            item['ending_evidence'] = ending
    return item


def build_payload(batch, *, as_of):
    existing, source_chats = batch['existing_cognition'], batch.get('source_chats') or {}
    return {
        'as_of': as_of,
        'existing_cognition': {
            'facts': existing['facts'], 'growth': existing['growth'],
            'section_capacity': existing.get('section_capacity') or {}, 'lan_text': existing.get('lan_text') or {},
            'relationship': existing['relationship_items'], 'ongoing': existing['ongoing_items'],
        },
        'new_experiences': [{**pack_memory(m), **({'source_chat': source_chats[m['id']]} if m['id'] in source_chats else {})}
                            for m in batch['new_memories']],
        'related_past_anchors': [pack_memory(m) for m in batch['anchor_memories']],
        'autonomous_experiences': [
            {'ref': a['id'], **{k: v for k, v in a.items() if k not in ('fingerprint', 'legacy', 'id')}}
            for a in batch['autonomy_items']
        ],
    }


def fit_messages(system, batch, max_tokens, *, as_of, calibration, tools=None):
    memories, wakes = batch['new_memories'], batch['autonomy_items']
    limit = min(len(memories) + len(wakes), batch.get('batch_limit', float('inf')))
    timeline = sorted(wakes + memories, key=lambda item: item.get('created') or item['started_at'])
    while limit:
        # Take both ends of one timeline. A one-item window alternates between them.
        old = (limit + batch.get('oldest_first', 0)) // 2
        picked = {m['id'] for m in timeline[:old] + timeline[len(timeline) - limit + old:]}
        new = [m for m in memories if m['id'] in picked]
        activity = [a for a in wakes if a['id'] in picked]
        anchors = batch['anchor_memories']
        if 'batch_limit' in batch:
            anchors = anchors[:limit - 1]
        selected = dict(batch, new_memories=new, autonomy_items=activity, anchor_memories=anchors)
        payload = build_payload(selected, as_of=as_of)
        messages = [{'role': 'system', 'content': system},
                    {'role': 'user', 'content': json.dumps(payload, ensure_ascii=False, allow_nan=False)}]
        tokens = estimate_request_tokens(messages, tools, calibration=calibration)
        sent = _delivery_receipt(selected, payload, trimmed_new=len(memories) - len(new), trimmed_auto=len(wakes) - len(activity))
        if tokens <= max_tokens:
            if contains_secret(payload, system):
                return None, 0, 0, 'sensitive_payload', sent
            return messages, tokens, request_byte_size(messages, tools), '', sent
        if limit == 1 and selected['anchor_memories']:
            batch = dict(batch, anchor_memories=[])
            continue
        limit //= 2
    return None, 0, 0, 'payload_too_large', sent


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
            receipt[group].append(dict(item, whole=True, ending_evidence=shown.get('ending_evidence', {})))
            refs.add(shown['ref'])
            refs.update(shown.get('user_chat_refs', ()))
            if 'event_ref' in shown:
                refs.add(shown['event_ref'])
            if 'source_chat' in shown:
                refs.add(shown['source_chat']['ref'])
    summary = inputs_summary_for(dict(selected, trimmed_new_count=trimmed_new, trimmed_auto_count=trimmed_auto))
    return dict(receipt, batch_key=batch_key(selected), batch_refs=sorted(refs),
                existing_cognition={k: selected['existing_cognition'][k] for k in ('facts', 'growth')}, inputs_summary=summary)
