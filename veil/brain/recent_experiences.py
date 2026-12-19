"""Record bounded recent experiences for this role and combine them with autonomous activity for the next turn."""
import hashlib
import json
from datetime import timedelta

from veil import prompts
from veil.brain.storage.brain_read import aware_record_time
from veil.core.agent_types import UserError
from veil.life.life_state import local_time_label


MAX_ITEMS = 5  # Bounded recent glance and confirmed desktop displays.
MAX_CONTEXT_BYTES = 18000
RECENT_AUTONOMY_LIMIT = 3
RECENT_AUTONOMY_HOURS = 48
_OUTCOME_LABELS = {
    '完成': 'completed',
    '部分完成': 'partially completed',
    '搁置': 'quiet/paused',
    '失败': 'failed',
    '被打断': 'interrupted',
}


def _short(value, limit=240):
    text = ' '.join(str(value or '').split())
    return text if len(text) <= limit else text[:limit - 1] + '…'


def _current_items(store, cfg, *, tolerant=False):
    try:
        rows = store.read(f'{cfg.id}/recent-experiences.json')
    except (OSError, UserError):
        # Reading for chat context treats an unreadable snapshot as empty so chat keeps working;
        # read-modify-write callers must not replace a snapshot they could not read.
        if not tolerant:
            raise
        return []
    items = rows[-1].get('items', []) if rows else []
    return [item for item in items if isinstance(item, dict)
            and aware_record_time(item.get('time')) is not None]


def _bounded(items):
    ordered = sorted(items, key=lambda item: item['time'])
    heart = [item for item in ordered if item.get('kind') == 'heart'][-1:]
    items = [item for item in ordered if item.get('kind') != 'heart'][-MAX_ITEMS:]
    # Keep even an empty heart: it prevents a cleared chat note from resurfacing.
    while items and len(json.dumps([*items, *heart], ensure_ascii=False).encode('utf-8')) > MAX_CONTEXT_BYTES:
        items = items[1:]
    return [*items, *heart]


def record_experience(store, cfg, item):
    # The same Store mutex protects read/modify/replace, including shell callbacks.
    with store.mutex:
        items = _current_items(store, cfg)
        items = [old for old in items if old.get('id') != item['id']]
        store.replace(f'{cfg.id}/recent-experiences.json', {'items': _bounded([*items, item])})


def record_screen_message(store, cfg, *, call_id, text, style, stamp, run_id=None):
    with store.mutex:
        items = _current_items(store, cfg)
        # A late callback from a previous glance cannot contaminate the new one.
        if str(run_id or '').startswith('glance:') and not any(
                item.get('kind') == 'glance' and item.get('id') == run_id for item in items):
            return
        record_experience(store, cfg, {
            'id': 'screen:' + call_id, 'kind': 'screen_message', 'time': stamp,
            'call_id': call_id, 'style': style, 'text': text[:500],
            'display_result': 'shown', 'activity_id': run_id,
        })


def begin_glance(store, cfg, started_at):
    # Replacement happens at START, including a glance which later fails or is interrupted.
    # Keep recent shown messages so a failed or blocked follow-up
    # glance never erases the danmaku/popup Peter just sent; old glance observations stay cleared.
    with store.mutex:
        previous = _current_items(store, cfg, tolerant=True)
        shown_messages = [
            item for item in previous
            if item.get('kind') == 'screen_message'
            and item.get('display_result') == 'shown'
            and isinstance(item.get('text'), str) and item.get('text').strip()
        ]
        kept = sorted(shown_messages, key=lambda item: str(item.get('time') or ''))[-2:]
        store.replace(f'{cfg.id}/recent-experiences.json', {'items': [
            *kept,
            *(item for item in previous if item.get('kind') == 'heart'),
            {
                'id': 'glance:' + started_at, 'kind': 'glance', 'time': started_at,
                'result': 'in progress',
            },
        ]})


def glance_activity_outcome(activity, cfg):
    """Describe the run from confirmed delivery, even for records saved by older versions."""
    result = activity.get('result', '')
    reason = str(activity.get('result_reason') or '')
    aliases = {alias: name for name, alias in (getattr(cfg, 'tool_aliases', None) or {}).items()}
    delivered = {aliases.get(action.get('tool'), action.get('tool'))
                 for action in activity.get('tools') or ()
                 if isinstance(action, dict) and action.get('state') == '成功'}
    labels = [label for name, label in (('screen_pop', '屏幕消息已显示'), ('send_message', '聊天消息已送达'))
              if name in delivered]
    if result in ('失败', '搁置', '部分完成'):
        if labels:
            result = '部分完成'
        for code, message in (
            ('image_unsupported', '这条模型线路未启用图片输入，后续请求没有发出'),
            ('image_capability_unknown', '未确认模型支持图片，后续请求没有发出'),
            ('tools_capability_unknown', '未确认模型支持工具，后续请求没有发出'),
        ):
            if ':' + code in reason:
                reason = message
                break
        if labels:
            reason = '；'.join([*labels, reason] if reason else labels)
    return {**activity, 'result': result, 'result_reason': reason}


def record_glance(store, cfg, activity):
    activity = glance_activity_outcome(activity, cfg)
    entry = {
        'id': 'glance:' + activity['started_at'], 'kind': 'glance',
        'time': activity['started_at'],
        'foreground': {key: str(activity.get('foreground', {}).get(key) or '')[:200]
                       for key in ('application', 'title')},
        # This is the model's own account, never a copy of the raw UIA observation or screenshot bytes.
        'account': str(activity.get('note') or activity.get('decision') or '')[:600],
        'actions': [{key: str(action.get(key) or '')[:limit]
                     for key, limit in (('tool', 80), ('path', 120), ('state', 40))}
                    for action in activity.get('tools', [])[:4] if isinstance(action, dict)],
        'result': activity.get('result', ''),
        'result_reason': (activity.get('result_reason', '')[:300]
                          if activity.get('result_reason') != activity.get('decision') else ''),
    }
    visual_status = str(activity.get('visual_status') or '').strip()
    if visual_status:
        entry['visual_status'] = visual_status[:60]
    if isinstance(activity.get('deferred_thought'), str) and activity['deferred_thought'].strip():
        entry['deferred_thought'] = activity['deferred_thought'][:500]
    record_experience(store, cfg, entry)


def _recent_autonomy_entries(store, cfg, *, now_stamp=None, limit=RECENT_AUTONOMY_LIMIT):
    """Read-only projection of recent autonomous wakes (including garden & unsent thoughts)."""
    try:
        rows = store.read(f'{cfg.id}/autonomy.jsonl')
    except (OSError, UserError):
        return []
    if not rows:
        return []
    ref = aware_record_time(now_stamp) if now_stamp else None
    cutoff = (ref - timedelta(hours=RECENT_AUTONOMY_HOURS)) if ref is not None else None
    picked = []
    for row in reversed(rows[-12:]):
        if not isinstance(row, dict):
            continue
        started = row.get('started_at')
        when = aware_record_time(started)
        if when is None:
            continue
        if ref is not None:
            finished = aware_record_time(row.get('finished_at') or row.get('time'))
            if finished is not None and finished > ref:
                continue
        if cutoff is not None and when < cutoff and picked:
            continue
        outcome = _OUTCOME_LABELS.get(row.get('result'), str(row.get('result') or 'recorded'))
        tools = [item for item in (row.get('tools') or ()) if isinstance(item, dict)]
        confirmed_actions = []
        failed_actions = []
        for item in tools[:6]:
            tool_name = str(item.get('tool') or '').strip()
            target = str(item.get('tool_target') or item.get('path') or '').strip()
            state = str(item.get('state') or '').strip()
            label = f'{tool_name}({target})' if target and target != tool_name else tool_name
            if not label:
                continue
            if state == '成功':
                confirmed_actions.append(_short(label, 80))
            elif state in ('出错', '被拒绝', '结果未确认'):
                failed_actions.append(f'{_short(label, 60)} [{state}]')
        entry = {
            'id': 'autonomy:' + str(started),
            'kind': 'autonomy',
            'time': str(started),
            'when': local_time_label(started, now_stamp),
            'outcome': outcome,
        }
        if confirmed_actions:
            entry['confirmed_actions'] = confirmed_actions[:4]
        if failed_actions:
            entry['failed_or_unconfirmed'] = failed_actions[:3]
        saved = [str(p)[:80] for p in (row.get('lab_files_changed') or ()) if isinstance(p, str) and p.strip()]
        if saved:
            entry['saved_files'] = saved[:3]
        note = _short(row.get('note') or row.get('decision') or '', 220)
        if note and note not in ('本次没有采取行动。', '安静休息。'):
            entry['thought_then'] = note
        if isinstance(row.get('deferred_thought'), str) and row['deferred_thought'].strip():
            entry['unsent_thought'] = _short(row['deferred_thought'], 240)
        if row.get('result') in ('失败', '部分完成', '被打断') and row.get('result_reason'):
            entry['stop_reason'] = _short(row['result_reason'], 160)
        picked.append(entry)
        if len(picked) >= limit:
            break
    return list(reversed(picked))


def _attach_glance_causality(items, now_stamp=None):
    """Link screen messages (danmaku/popup) causally to the glance that triggered them."""
    screen_by_glance = {}
    for item in items:
        if item.get('kind') == 'screen_message' and item.get('activity_id'):
            screen_by_glance.setdefault(item['activity_id'], []).append({
                'style': item.get('style', ''),
                'text': item.get('text', ''),
                'when': local_time_label(item.get('time'), now_stamp),
                'display_result': item.get('display_result', 'shown'),
            })
    enriched = []
    for item in items:
        copy = dict(item)
        if copy.get('time'):
            copy['when'] = local_time_label(copy['time'], now_stamp)
        if copy.get('kind') == 'glance' and copy.get('id') in screen_by_glance:
            copy['said_because_of_glance'] = screen_by_glance[copy['id']]
        enriched.append(copy)
    return enriched


def latest_heart_note(store, cfg, replies):
    """An explicit release shadows earlier notes, even after a restart."""
    with store.mutex:
        notes = [row for row in _current_items(store, cfg, tolerant=True) if row.get('kind') == 'heart']
    for row in replies:
        if 'heart_note' in row:
            notes.append(row)
        if isinstance(row.get('heart_followup'), dict) and 'heart_note' in row['heart_followup']:
            notes.append(row['heart_followup'])
    # In a single timestamp prefer the later bubble/follow-up over its first draft.
    dated = ((stamp, row) for row in reversed(notes)
             if (stamp := aware_record_time(row.get('heart_note_time') or row.get('time'))) is not None)
    stamp, latest = max(dated, key=lambda pair: pair[0], default=(None, {}))
    text = latest.get('heart_note')
    if isinstance(text, str) and text.strip():
        return {'time': stamp.isoformat(), 'text': text}


def heart_context(store, cfg, replies, cutoff, *, now_stamp, autonomous):
    """Project a dated experience within the existing history and wake windows."""
    note = latest_heart_note(store, cfg, replies)
    if not note:
        return None
    source = aware_record_time(note['time'])
    window_start = aware_record_time(cutoff) if cutoff else None
    if window_start and source < window_start:
        return None
    age = aware_record_time(now_stamp) - source
    if autonomous and age > timedelta(hours=RECENT_AUTONOMY_HOURS):
        return None
    return note


def recent_experience_context(store, cfg, *, now_stamp=None, for_autonomy=False):
    """Unified, bounded, read-only recent experience projection across glance, autonomy, and garden."""
    with store.mutex:
        glance_items = _bounded([item for item in _current_items(store, cfg, tolerant=True)
                                 if item.get('kind') != 'heart'])
    autonomy_items = [] if for_autonomy else _recent_autonomy_entries(store, cfg, now_stamp=now_stamp)
    combined = [*_attach_glance_causality(glance_items, now_stamp=now_stamp), *autonomy_items]
    if not combined:
        return None
    combined.sort(key=lambda item: str(item.get('time') or ''))
    while combined and len(json.dumps(combined, ensure_ascii=False).encode('utf-8')) > MAX_CONTEXT_BYTES - 1200:
        combined.pop(0)
    if not combined:
        return None
    return (prompts.text('memory.recent_experiences.frame').rstrip('\n') + '\nRecords: '
            + json.dumps(combined, ensure_ascii=False, separators=(',', ':')))


RECOVERY_ATTEMPTS = 3     # ticket 478: bounded automatic retries for one recovery item
RECOVERY_RETRY = timedelta(hours=1)
RECOVERY_BATCH = 3        # per run, so a broken item never blocks normal tidying


class ExperienceRecoveryMixin:
    @staticmethod
    def _draft_hash(text):
        return hashlib.sha1(str(text or '').encode('utf-8')).hexdigest()

    def legacy_failure_ref(self, failure):
        digest = self._draft_hash(failure.get('draft'))
        identity = self._draft_hash(
            f"{failure.get('time')}\0{failure.get('stage')}\0{failure.get('source_key')}\0"
            f"{failure.get('ref')}\0{failure.get('id')}\0{failure.get('title')}\0{digest}")
        return 'legacy:' + identity[:16]

    def _recovery_key(self, source_key, ref):
        return (str(source_key or ''), str(ref or ''))

    def _latest_recovery_states(self, rows):
        states = {}
        for row in rows:
            if row.get('kind') != 'recovery-state':
                continue
            key = self._recovery_key(row.get('source_key'), row.get('ref'))
            if key[1]:
                states[key] = row
        return states

    def _set_recovery_state(self, review, status, *, attempts, last_error='', memory_id='', next_retry_at=''):
        """Append one append-only state row for a pending draft. Latest row wins; nothing is deleted."""
        row = {
            'kind': 'recovery-state',
            'source_key': review.get('source_key') or '',
            'ref': review.get('ref') or '',
            'item_kind': review.get('kind') or '',
            'status': status,
            'attempts': int(attempts or 0),
            'last_error': str(last_error or '')[:300],
            'memory_id': memory_id or review.get('id') or '',
            'next_retry_at': next_retry_at or '',
            'time': self.budget.clock(),
        }
        self.store.append(self.path, row)

    def _save_review(self, source_key, items, *, covers=(), message_ids=(), source=None, legacy=False, stamp=None):
        row = {'kind': 'manual-review', 'source_key': source_key, 'items': items,
               'covers': covers, 'message_ids': message_ids, 'time': stamp or self.budget.clock()}
        if source is not None:
            row['source'] = source
        if legacy:
            row['legacy'] = True
        self.store.append(self.path, row)
        return row

    def recovery_items(self, rows=None):
        """All durable pending/closed drafts, with the latest state per (source_key, ref)."""
        rows = self._events() if rows is None else rows
        reviews = {}
        for row in rows:
            kind = row.get('kind')
            if kind == 'deferred-update':
                key = str(row.get('deferred_key') or '')
                if key:
                    item = {'kind': 'update', 'id': row.get('memory_id'), 'ref': 'deferred',
                            'draft': row.get('text'), 'seen': row.get('seen'), 'source_key': key,
                            'message_ids': list(row.get('message_ids') or []), 'source': row.get('source'),
                            'covers': list(row.get('covers') or []), 'time': row.get('time') or '',
                            'deferred': True, 'legacy': True}
                    reviews[self._recovery_key(key, 'deferred')] = item
                continue
            if kind not in ('manual-review', 'update-pending-review'):
                continue
            items = row.get('items')
            if not isinstance(items, list) or not items:
                if kind == 'update-pending-review':
                    items = [{
                        'ref': row.get('ref') or f"update:{row.get('memory_id') or ''}",
                        'kind': 'update', 'id': row.get('memory_id'),
                        'draft': row.get('draft'), 'seen': row.get('seen'), 'dismissed_at': row.get('dismissed_at'),
                        'problem': 'fact_mismatch', 'what': 'fact_mismatch',
                    }]
                else:
                    continue
            for index, raw in enumerate(items):
                if not isinstance(raw, dict):
                    continue
                item = dict(raw)
                item['ref'] = str(item.get('ref') or f"{row.get('time') or ''}:{index}")
                item['kind'] = str(item.get('kind') or ('update' if row.get('memory_id') else 'entry'))
                item['source_key'] = str(row.get('source_key') or '')
                item['covers'] = list(row.get('covers') or item.get('covers') or [])
                item['message_ids'] = list(row.get('message_ids') or item.get('message_ids') or [])
                item['source'] = row.get('source') or item.get('source')
                item['legacy'] = bool(row.get('legacy'))
                item['time'] = item.get('failure_time') or row.get('time') or ''
                item['entry_index'] = int(item.get('entry_index') or (index if item['kind'] == 'entry' else 0))
                reviews[self._recovery_key(item['source_key'], item['ref'])] = item
        states = self._latest_recovery_states(rows)
        old_finished = {row.get('deferred_key'): row.get('kind') for row in rows
                        if row.get('kind') in ('deferred-applied', 'deferred-conflict')}
        out = []
        for key, item in reviews.items():
            state = states.get(key) or {}
            status = 'historical' if item.get('dismissed_at') else str(state.get('status') or '')
            if not status and item.get('deferred') and item['source_key'] in old_finished:
                status = 'recovered' if old_finished[item['source_key']] == 'deferred-applied' else 'historical'
            last_error = str(state.get('last_error') or '')
            if not status:
                if item.get('deferred') and not item.get('legacy'):
                    status, last_error = 'pending', 'target locked during write'
                elif item['kind'] == 'update' and not isinstance(item.get('seen'), str):
                    status, last_error = 'needs-review', 'missing source version'
                elif not item['source_key'] or not item['message_ids']:
                    status, last_error = 'needs-source', 'legacy record has no source window'
                elif item.get('problem') not in ('', None, 'fact_mismatch'):
                    status, last_error = 'needs-review', 'draft still fails quality review'
                else:
                    status = 'pending'
            item['status'] = status
            item['attempts'] = int(state.get('attempts') or 0)
            item['last_error'] = last_error
            item['next_retry_at'] = str(state.get('next_retry_at') or '')
            item['memory_id'] = str(state.get('memory_id') or item.get('id') or '')
            item['event_id'] = str(state.get('event_id') or '')
            item['state_time'] = str(item.get('dismissed_at') or state.get('time') or '')
            out.append(item)
        out.sort(key=lambda row: str(row.get('time') or ''))
        return out

    def recovery_summary(self, events=None):
        items = self.recovery_items(events)
        counts = {'pending': 0, 'needs-review': 0, 'needs-source': 0,
                  'recovered': 0, 'covered': 0, 'historical': 0, 'archived': 0}
        for item in items:
            if item['status'] in counts:
                counts[item['status']] += 1
        clean = [{'ref': item['ref'], 'kind': item['kind'], 'status': item['status'],
                  'title': str(item.get('title') or '')[:80],
                  'memory_id': item['memory_id'],
                  'time': str(item.get('time') or '')[:19],
                  'attempts': item['attempts'],
                  'chars': len(str(item.get('draft') or '')),
                  'last_error': item['last_error'][:120]}
                 for item in items[:12]]
        terminal_times = [item.get('state_time') or '' for item in items
                          if item['status'] in ('recovered', 'covered', 'historical', 'archived')]
        return {'total': len(items), **counts,
                'last_terminal_time': max(terminal_times, default=''), 'items': clean}

    def _ensure_recovery_ledger(self, rows=None):
        """Import every retained failure draft not already represented in the durable ledger."""
        rows = self._events() if rows is None else rows
        try:
            failures = self.store.read(self.failures_path)
        except Exception:
            return {}
        known = {str(item['ref']) for row in rows if row.get('kind') == 'manual-review'
                 for item in row.get('items') or [] if isinstance(item, dict) and item.get('ref')}
        known.update(str(row.get('ref') or '') for row in rows
                     if row.get('kind') == 'update-pending-review' and row.get('draft'))
        legacy_sources = {}
        for failure in failures:
            draft = failure.get('draft')
            if not isinstance(draft, str) or not draft.strip():
                continue
            ref = self.legacy_failure_ref(failure)
            if ref in known:
                if failure.get('source_key'):
                    legacy_sources[ref] = dict(source_key=failure['source_key'],
                                              message_ids=failure.get('message_ids') or [])
                continue
            review = {
                'ref': ref,
                'kind': str(failure.get('kind') or ('update' if failure.get('id') else 'entry')),
                'id': failure.get('id'),
                'title': failure.get('title'),
                'continues': failure.get('continues'),
                'seen': failure.get('seen'),
                'entry_index': int(failure.get('entry_index') or 0),
                'problem': failure.get('problem') or failure.get('what') or 'legacy failure',
                'draft': draft,
                'failure_time': failure.get('time') or '',
                'model': failure.get('model') or '',
                'what': failure.get('what') or 'legacy',
            }
            rows.append(self._save_review(
                failure.get('source_key') or '', [review], covers=list(failure.get('covers') or []),
                message_ids=list(failure.get('message_ids') or []), legacy=True, stamp=failure.get('time')))
            known.add(ref)
        return legacy_sources

    def _message_coverage(self, message_ids, event_id):
        """Fraction of this batch's messages already present in an existing event stage."""
        wanted = {str(item) for item in (message_ids or []) if item}
        if not wanted or not event_id:
            return 0.0
        try:
            for stage in self.events.stages(event_id):
                source = stage.get('source') if isinstance(stage.get('source'), dict) else {}
                got = {str(item) for item in (source.get('message_ids') or [])}
                if wanted & got:
                    return len(wanted & got) / len(wanted)
        except Exception:
            return 0.0
        return 0.0

    @staticmethod
    def _normalized(text):
        return ' '.join(str(text or '').split())

    def _recover_item(self, item):
        kind = item.get('kind')
        source_key = item.get('source_key') or ''
        covers = item.get('covers') or []
        message_ids = item.get('message_ids') or []
        draft = str(item.get('draft') or '').strip()
        if not draft or self._problem(draft):
            return 'needs-review', {'reason': 'draft fails safety or length review'}
        if kind == 'entry':
            if not source_key or not message_ids or not draft or not item.get('title'):
                return 'needs-source', {'reason': 'missing source window or title'}
            if item.get('problem'):
                return 'needs-review', {'reason': 'draft still fails quality review'}
            source = item.get('source') or {'kind': 'chat', 'from': covers[0] if covers else '',
                                            'to': covers[-1] if covers else '',
                                            'message_ids': message_ids, 'count': len(message_ids)}
            memory_id = self._save_entry(
                {'title': item['title'], 'text': draft,
                 **({'continues': item['continues']} if item.get('continues') else {})},
                covers, source, source_key, int(item.get('entry_index') or 0))
            if memory_id:
                return 'recovered', {'memory_id': memory_id}
            return 'covered', {'reason': 'same batch/index already written'}
        if kind == 'update':
            memory_id = str(item.get('id') or item.get('memory_id') or '')
            saved = self._save_update(
                {'id': memory_id, 'text': draft}, item.get('seen'),
                source_key=source_key if item.get('deferred') else f'{source_key}:{memory_id}',
                source=item.get('source'), recovery=item)
            if saved is True:
                return 'recovered', {'memory_id': memory_id}
            status, reason = {
                'locked': ('pending', 'target locked'),
                'closed': ('historical', 'target event merged or closed'),
                'missing': ('historical', 'target missing or hidden'),
                'covered': ('covered', 'already in the target experience'),
                'no-version': ('needs-review', 'missing source version'),
                'changed': ('needs-review', 'target changed since the draft'),
                'needs-review': ('needs-review', 'draft still fails quality review'),
            }.get(saved, ('needs-review', 'target changed or update not saved'))
            return status, {'reason': reason}
        return 'needs-review', {'reason': 'unknown recovery kind'}

    @staticmethod
    def _verified_recovery_item(item, visible):
        source_key = item.get('source_key') or ''
        ids = item.get('message_ids') or []
        if source_key.startswith('chat:') and not item.get('deferred'):
            ids = [part.split('#', 1)[0] for part in source_key[5:].split('|')]
        if not source_key or not ids or any(mid not in visible for mid in ids):
            return None
        ids = list(dict.fromkeys(ids))
        start, end = visible[ids[0]]['time'], visible[ids[-1]]['time']
        source = item.get('source')
        return {**item, 'message_ids': ids,
                'covers': [start.isoformat(timespec='minutes'), end.isoformat(timespec='minutes')],
                'source': {**(source if isinstance(source, dict) else {}), 'kind': 'chat',
                           'from': start.isoformat(), 'to': end.isoformat(),
                           'message_ids': ids, 'count': len(ids)}}

    def _recover_pending(self, force=False, legacy_sources=None, rows=None):
        """Consume the durable pending queue with a bounded, per-item try/except. Never blocks tidying."""
        attempted = written = 0
        visible = None
        for item in self.recovery_items(rows):
            if item['status'] not in ('pending', 'needs-source', 'needs-review'):
                continue
            next_retry = aware_record_time(item.get('next_retry_at'))
            if item.get('deferred') and item.get('memory_id') and self.sidecar.locked(item['memory_id']):
                continue
            if next_retry is not None and self._now() < next_retry and not force:
                continue
            if attempted == RECOVERY_BATCH:
                break
            attempted += 1
            try:
                if not item.get('draft') or item.get('problem') not in ('', None, 'fact_mismatch'):
                    status, detail = 'archived', {'reason': 'draft cannot be verified for automatic recovery'}
                else:
                    if visible is None:
                        visible = {row['id']: row for row in self._visible(self.store.read(self.chat_path))
                                   if row.get('id')}
                    # Recover older imports' source fields without changing their ledger identity.
                    source = item if item.get('source_key') else {**item, **(legacy_sources or {}).get(item['ref'], {})}
                    verified = self._verified_recovery_item(source, visible)
                    if verified is None:
                        status, detail = 'archived', {'reason': 'no visible source messages'}
                    else:
                        status, detail = self._recover_item(verified)
                        if status in ('needs-source', 'needs-review'):
                            status = 'archived'
                written += status == 'recovered'
                next_at = ((self._now() + RECOVERY_RETRY).isoformat(timespec='seconds') if status == 'pending' else '')
                self._set_recovery_state(item, status, attempts=item['attempts'],
                                         last_error=str(detail.get('reason') or ''),
                                         memory_id=str(detail.get('memory_id') or ''),
                                         next_retry_at=next_at)
            except Exception as exc:
                attempts = int(item.get('attempts') or 0) + 1
                next_at = ((self._now() + RECOVERY_RETRY).isoformat(timespec='seconds')
                           if attempts < RECOVERY_ATTEMPTS else '')
                self._set_recovery_state(item, 'pending' if attempts < RECOVERY_ATTEMPTS else 'archived',
                                         attempts=attempts, last_error=type(exc).__name__,
                                         next_retry_at=next_at)
                try:
                    self._record_failure('recovery', 'apply_failed', error=type(exc).__name__,
                                         detail=str(exc)[:300],
                                         source_key=item.get('source_key') or '',
                                         covers=item.get('covers') or [],
                                         message_ids=item.get('message_ids') or [])
                except Exception:
                    pass
        return {'attempted': attempted, 'written': written}

