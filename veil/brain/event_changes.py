"""Apply event ownership, source and visibility changes in the caller's Brain transaction."""
from __future__ import annotations

import json
import uuid
from datetime import datetime

from veil.brain.storage import brain_events, brain_read, brain_writer
from veil.brain.storage.brain_authority import ProjectionConflict
from veil.brain.storage.primitives import (
    CLOSED_EMPTIED,
    CLOSED_FINISHED,
    event_edit_state,
    is_finished,
    is_retired,
    record_time,
    reopened,
)


def _refresh_event(db, event, *, close_empty=False):
    event = dict(event)
    stages = brain_events.read_rows(db, 'event-stages', event['event_id'], stage_scope='committed')
    event.update(brain_events.stage_summary(stages))
    if not stages and close_empty:
        event.update(story='', status='closed', closed_reason=CLOSED_EMPTIED, dirty=False,
                     last_story_at=datetime.now().astimezone().isoformat())
        if mid := event.get('memory_id'):
            row = db.execute('SELECT is_deleted, is_tombstone FROM memories WHERE id=?', (mid,)).fetchone()
            if row is not None and not row[0] and not row[1]:
                brain_writer.apply_update_memory(db, mid, {'body': '这段经历已全部移到别处，不再从这里想起。'},
                                                 vector=None, state='pending', operation_reason='事件清空归档')
                brain_writer.apply_set_state(db, mid, archived=True, reason='事件清空归档')
    else:
        event.update(story_pending=True, dirty=True)
    brain_events.upsert_event(db, event, commit=False, ensure=False)
    return len(stages)


def edit_state(db, event, *, all_panel_edits=False):
    if not (key := event.get('memory_id')):
        return None
    return event_edit_state(brain_read.memory_edit_guards(db, [key]).get(key), event, all_panel_edits=all_panel_edits)


def regroup_stages(db, stage_ids, why, *, source_id=None, target_id=None, title=''):
    stage_ids = list(dict.fromkeys(stage_ids))
    if not stage_ids:
        return None
    stages = db.execute("SELECT event_id,at FROM event_stages WHERE state='committed' AND "
                        "stage_id IN (SELECT value FROM json_each(?))", (json.dumps(stage_ids),)).fetchall()
    if len(stages) != len(stage_ids):
        return None
    source_id = source_id or stages[0][0]
    if source_id == target_id or any(owner != source_id for owner, _ in stages):
        return None
    events = {e['event_id']: e for e in brain_events.read_rows(db, 'events', event_ids=[source_id, target_id] if target_id else [source_id])}
    source, target = events.get(source_id), events.get(target_id)
    if not source or (target_id and (not target or target.get('status') == 'merged')):
        return None
    for event in events.values():
        state = edit_state(db, event)
        if state == 'edited' and target_id:
            brain_events.append_ledger(db, 'event-review', {'event_id': source_id, 'at': datetime.now().astimezone().isoformat(),
                                                            'reason': 'A user-edited event was not regrouped.'})
        if state:
            return None
    split = target is None
    count, = db.execute("SELECT COUNT(*) FROM event_stages WHERE event_id=? AND state='committed'", (source_id,)).fetchone()
    if len(stage_ids) == count and (split or brain_events.has_unfinished_stages(db, [source_id])):
        return None
    if split:
        when = record_time(min(at or '' for _, at in stages)) or datetime.now().astimezone()
        target_id = f'e-{when:%Y%m%d}-{uuid.uuid4().hex[:12]}'
        target = {'event_id': target_id, 'title': (title or source.get('title') or 'Event')[:100],
                  'status': 'open', 'story': '', 'related_to': [source_id]}
    brain_events.relocate_stages(db, source_id, target_id, stage_ids)
    _refresh_event(db, source, close_empty=not split)
    _refresh_event(db, reopened(target) if is_finished(target) else target)
    brain_events.append_ledger(db, 'event-op', {
        'at': datetime.now().astimezone().isoformat(), 'from': source_id, 'to': target_id, 'why': why,
        **({'op': 'split', 'stages': stage_ids} if split else {'op': 'move', 'stage': stage_ids[0]}),
    })
    return target_id


def withdraw_chat_drafts(db, story, drafts, *, retry):
    affected, cards = {}, {}
    for eid, sid, mid, seq, _ in drafts:
        if eid:
            stages, revisions = affected.setdefault(eid, (set(), set()))
            if sid:
                stages.add(sid)
            else:
                revisions.add(seq)
        elif mid:
            cards.setdefault(mid, []).append(seq)
    for mid, removed in cards.items():
        brain_writer.retire_card_revisions(db, mid, removed)
    changed = bool(cards)
    for event in brain_events.read_rows(db, 'events', event_ids=list(affected)):
        if not (mid := event.get('memory_id')):
            continue
        if event.get('status') == 'merged':
            # A restored copy may already have been rewritten independently.
            if not db.execute('SELECT 1 FROM memories WHERE id=? AND body=?',
                              (mid, story.projection(event.get('story') or ''))).fetchone():
                continue
        elif is_retired(event):
            continue
        if retry and edit_state(db, event, all_panel_edits=True):
            continue
        _withdraw_sources(db, story, event, *affected[event['event_id']])
        changed = True
    return changed


def _withdraw_sources(db, story, event, removed, retired):
    eid, mid = event['event_id'], event['memory_id']
    remaining, base, tail, first = brain_events.retire_chat_sources(db, event, removed, retired)
    event.update(brain_events.stage_summary(remaining))
    # Source invalidation applies even to a locked/archived card. A hand-written body is independent.
    manual = event.get('story_source') == 'panel'
    if not manual and (guard := brain_read.memory_edit_guards(db, [mid]).get(mid)) and guard['lan_edited']:
        manual, titled = brain_events.legacy_panel_edits(db, event)
        if titled:
            event['title_source'] = 'panel'
    if manual:
        base, tail = event['story'], []
    if not base and not tail:
        event.update(status='closed', closed_reason='source_changed', story_pending=False, dirty=False,
                     story_coverage=[], story_through_id=None)
        brain_events.upsert_event(db, event, commit=False, ensure=False)
        brain_writer.apply_set_state(db, mid, archived=True, reason='自动整理的原消息已变更')
        return
    old_story = event.get('story')
    changes = story.restore_after_withdrawal(
        event, remaining, base, tail, manual=manual,
        replace_title=event.get('title_source', first) in (removed | retired),
    )
    saved = brain_writer.apply_update_memory(db, mid, changes, operation_reason='原消息已变更',
                                             archive_body=old_story if event['story'] != old_story else None, event_id=eid)
    if saved.get('changed'):
        event['withdrawn_versions'].append(saved['version_seq'])
    brain_events.upsert_event(db, event, commit=False, ensure=False)


def close_event_tx(db, event_id, why, if_current):
    event = next(iter(brain_events.read_rows(db, 'events', event_id)), None) if event_id else None
    if not event:
        return 'unknown'
    state = edit_state(db, event, all_panel_edits=True)
    if state == 'unknown':
        return state
    if is_finished(event):
        return 'already'
    if is_retired(event):
        return 'retired'
    if if_current is not None and (event.get('status') != 'open' or not if_current()):
        return 'stale'
    if state:
        return state
    stamp, reason = datetime.now().astimezone().isoformat(), ' '.join(str(why or '').split())[:200]
    brain_events.upsert_event(db, {**event, 'status': 'closed', 'closed_reason': CLOSED_FINISHED,
                                   'closed_at': stamp, 'closed_why': reason}, commit=False, ensure=False)
    brain_events.append_ledger(db, 'event-op', {'at': stamp, 'op': 'close', 'event_id': event_id, 'why': reason})
    return 'closed'


def validate_attach(source, target, stages, snapshots, projection):
    for row, count, seen in zip((source, target), stages, snapshots):
        if (row.get('story_pending') or row['memory_id'] != seen['id'] or row['event_id'] != seen['event_id']
                or row.get('story') != seen['event_story'] or count != seen['stage_count']):
            return 'conflict'
        if projection(row.get('story')).split() != seen['body'].split():
            return 'needs_full_revision'
    return None


def recover_stage_owner(db, draft):
    """Follow historical same-card merges without reviving a retired story."""
    seed = draft['event_row']
    mid, eid = seed.get('memory_id'), draft['event_id']
    seen = set()
    while True:
        current, stages = brain_events.event_snapshot(db, eid)
        if not current or current.get('status') != 'merged':
            break
        seen.add(eid)
        eid = current.get('merged_from')
        if not eid or eid in seen or not mid or current.get('memory_id') != mid:
            raise ProjectionConflict('stage owner retired')
    if seen and (not current or current.get('memory_id') != mid):
        raise ProjectionConflict('stage owner missing or moved')
    if is_retired(current) and not (
        current.get('closed_reason') == CLOSED_EMPTIED and not stages and mid and current.get('memory_id') == mid
    ):
        raise ProjectionConflict('stage owner retired')
    event = current or seed
    event = reopened(event) if current and current.get('status') == 'closed' else dict(event)
    if not event.get('memory_id') and not mid:
        rows = brain_events.read_ledger(db, 'event-projection', stage_ids=(draft['stage_id'],))
        mid = next((r['memory_id'] for r in reversed(rows) if r.get('memory_id')), None)
    event['memory_id'] = event.get('memory_id') or mid
    return event, current, stages


def repair_duplicate_events(db):
    groups, moved = {}, 0
    for event in brain_events.read_rows(db, 'events', event_scope='duplicates'):
        groups.setdefault(event['memory_id'], []).append(event)
    for memory_id, group in groups.items():
        # A retry must be able to append to its original owner before that owner is retired.
        guard = brain_read.memory_edit_guards(db, [memory_id]).get(memory_id)
        if any(event_edit_state(guard, ev) for ev in group):
            continue
        if brain_events.has_unfinished_stages(db, (ev['event_id'] for ev in group)):
            continue
        keep = max(group, key=lambda it: int(it.get('stage_count') or 0))
        before, count = {'story': keep.get('story'), 'stage_count': keep.get('stage_count')}, 0
        for other in group:
            if other is not keep:
                count += brain_events.relocate_stages(db, other['event_id'], keep['event_id'])
                brain_events.upsert_event(db, {**other, 'status': 'merged', 'merged_from': keep['event_id']}, commit=False, ensure=False)
        after = _refresh_event(db, keep)
        brain_events.append_ledger(db, 'event-op', {
            'at': datetime.now().astimezone().isoformat(), 'op': 'merge', 'into': keep['event_id'],
            'memory_id': memory_id, 'stages': count, 'before': before, 'after': {'stage_count': after},
        })
        moved += count
    return moved
