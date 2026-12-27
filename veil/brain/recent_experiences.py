"""Record bounded recent experiences for this role and combine them with autonomous activity for the next turn."""
import json
from datetime import timedelta

from veil import prompts
from veil.brain.content_safety import contains_secret, safe_tool_activity_detail
from veil.brain.learned_evidence import chat_unchanged_since
from veil.brain.storage.brain_lock import write_lock
from veil.brain.storage.primitives import (
    FAILURE_LEDGER, REVIEW_ARCHIVE_PREFIX, REVIEW_LEDGER, aware_record_time, json_fingerprint, legacy_failure_ref, sha256_hex,
)
from veil.core.agent_types import UserError, character_can_read_chat, character_chat_text, message_id_for
from veil.core.facts import activity_deliveries, activity_note
from veil.life.life_state import local_time_label
from veil.tools.recorded_tools import recorded_tool_name, recorded_target

PENDING_DIGEST = 'experience-pending.json'
MAX_ITEMS = 5
MAX_CONTEXT_BYTES = 18000
RECENT_AUTONOMY_LIMIT = 3
RECENT_AUTONOMY_HOURS = 48
RECOVERY_ATTEMPTS = 3
RECOVERY_RETRY = timedelta(hours=1)
RECOVERY_BATCH = 3
_OUTCOME_LABELS = {'完成': 'completed', '部分完成': 'partially completed', '搁置': 'quiet/paused', '失败': 'failed', '被打断': 'interrupted'}
_GLANCE_ERROR_NOTES = (
    ('image_unsupported', '这条模型线路未启用图片输入，后续请求没有发出'),
    ('image_capability_unknown', '未确认模型支持图片，后续请求没有发出'),
    ('tools_capability_unknown', '未确认模型支持工具，后续请求没有发出'),
)


def readable_chat_text(row, mid):
    if (row.get('role') in ('user', 'assistant') and character_can_read_chat(row)
            and not (row.get('recalled') or row.get('virtual_card') or row.get('virtual_card_event'))):
        return character_chat_text(row.get('content'), mid)


def visible_chat(rows, start=0, *, ids=None):
    for index in range(start, len(rows)):
        row = rows[index]
        mid = message_id_for(row)
        if ids is not None and mid not in ids:
            continue
        content = readable_chat_text(row, mid)
        stamp = aware_record_time(row.get('time'))
        if not isinstance(content, str) or not content.strip() or stamp is None:
            continue
        text = ' '.join(content.split())
        version = row['role'] + '\n' + text
        if row.get('edited_at'):
            version += '\n' + row['edited_at']
        item = {'position': index, 'id': mid, 'time': stamp, 'role': row['role'], 'text': text,
                'version': sha256_hex(version), 'edited_at': row.get('edited_at')}
        if row.get('autonomy_run_id'):
            origin = row.get('autonomy_origin')
            item['own'] = str(origin) if isinstance(origin, str) and origin else True
        yield item


def chat_source_version(versions, ids):
    return json_fingerprint([versions.get(mid) for mid in ids])[:16]


def _verified_versions(visible, ids, versions, saved_at):
    if versions:
        if not set(ids).issubset(versions):
            return None
        if any(visible.get(mid, {}).get('version') != v for mid, v in versions.items()):
            return None
        return versions
    if any(not chat_unchanged_since(visible.get(mid), saved_at) for mid in ids):
        return None
    return {mid: visible[mid]['version'] for mid in ids}


def stale_chat_drafts(memory, drafts):
    """After an interrupted edit, compare every draft with one snapshot of the chat."""
    visible = None
    for item in drafts:
        *_, draft = item
        source = draft.get('source') or {}
        ids = source.get('message_ids')
        if not ids:
            continue
        if visible is None:
            rows = memory.store.read_incremental(f'{memory.cfg.id}/chat.jsonl')
            visible = {r['id']: r for r in visible_chat(rows)}
        if version := source.get('version'):
            versions = {mid: visible[mid]['version'] for mid in ids if mid in visible}
            if version != chat_source_version(versions, ids):
                yield item
        elif saved := draft.get('saved_at') or draft.get('at'):
            if not _verified_versions(visible, ids, None, saved):
                yield item


def chat_source_guard(memory, versions, *, message_ids=(), saved_at=None):
    """Pin a legacy draft's verified inputs on first read, then compare at commit."""
    ids = versions or set(message_ids or ())
    if not ids:
        return None

    def current():
        nonlocal versions
        rows = memory.store.read_incremental(f'{memory.cfg.id}/chat.jsonl')
        live = {r['id']: r for r in visible_chat(rows, ids=ids)}
        verified = _verified_versions(live, ids, versions, saved_at)
        if not verified:
            return False
        versions = verified
        return True

    return current


def _short(value, limit=240):
    text = ' '.join(str(value or '').split())
    return text if len(text) <= limit else text[:limit - 1] + '…'


def _current_items(store, cfg, *, tolerant=False):
    try:
        rows = store.read(f'{cfg.id}/recent-experiences.json')
    except (OSError, UserError):
        if not tolerant:
            raise
        return []
    items = rows[-1].get('items', []) if rows else []
    return [it for it in items if isinstance(it, dict) and aware_record_time(it.get('time')) is not None]


def _bounded(items):
    ordered = sorted(items, key=lambda it: it['time'])
    heart = [it for it in ordered if it.get('kind') == 'heart'][-1:]
    items = [it for it in ordered if it.get('kind') != 'heart'][-MAX_ITEMS:]
    while items and len(json.dumps([*items, *heart], ensure_ascii=False).encode('utf-8')) > MAX_CONTEXT_BYTES:
        items = items[1:]
    return [*items, *heart]


def record_experience(store, cfg, item):
    with store.mutex:
        items = _current_items(store, cfg)
        run_id = item.get('activity_id') if item.get('kind') == 'screen_message' else None
        if str(run_id or '').startswith('glance:') and not any(r.get('kind') == 'glance' and r.get('id') == run_id for r in items):
            return
        items = [old for old in items if old.get('id') != item['id']]
        store.replace(f'{cfg.id}/recent-experiences.json', {'items': _bounded([*items, item])})


def record_screen_message(store, cfg, *, call_id, text, style, stamp, run_id=None):
    record_experience(store, cfg, {'id': 'screen:' + call_id, 'kind': 'screen_message', 'time': stamp,
                                   'call_id': call_id, 'style': style, 'text': text[:500],
                                   'display_result': 'shown', 'activity_id': run_id})


def begin_glance(store, cfg, started_at):
    with store.mutex:
        previous = _current_items(store, cfg, tolerant=True)
        shown = [it for it in previous if it.get('kind') == 'screen_message' and it.get('display_result') == 'shown'
                 and isinstance(it.get('text'), str) and it['text'].strip()]
        store.replace(f'{cfg.id}/recent-experiences.json', {'items': [
            *sorted(shown, key=lambda it: str(it.get('time') or ''))[-2:],
            *(it for it in previous if it.get('kind') == 'heart'),
            {'id': 'glance:' + started_at, 'kind': 'glance', 'time': started_at, 'result': 'in progress'},
        ]})


def glance_activity_outcome(activity, cfg, store=None):
    result, reason = activity.get('result', ''), str(activity.get('result_reason') or '')
    delivered = {recorded_tool_name(a) for a in activity.get('tools') or ()
                 if isinstance(a, dict) and a.get('state') == '成功'}
    # Older custom names were saved in the glance summary without a canonical name.
    # The original tool ledger can identify them, but only within this exact glance.
    if store and activity.get('started_at') and result in ('失败', '搁置', '部分完成'):
        from veil.tools.tool_groups import group_of
        from veil.tools.tool_facts import tool_fact_rows
        unknown = {name for name in delivered if name and group_of(name) == 'other'}
        if unknown:
            run_id = 'glance:' + activity['started_at']
            try:
                rows = (r for r in store.read_incremental(f'{cfg.id}/tools.jsonl')
                        if isinstance(r, dict) and r.get('autonomy_run_id') == run_id)
                delivered.update(recorded_tool_name(r) for r, orphaned in tool_fact_rows(rows)
                                 if not orphaned and r.get('tool') in unknown and r.get('state') == '成功')
            except (OSError, UserError):
                pass  # No confirmed historical receipt; never infer delivery.
    labels = [label for name, label in (('ambush_screen', '屏幕消息已显示'), ('bubble_up', '聊天消息已送达')) if name in delivered]
    if result in ('失败', '搁置', '部分完成'):
        if labels:
            result = '部分完成'
        reason = next((msg for code, msg in _GLANCE_ERROR_NOTES if ':' + code in reason), reason)
        if labels:
            reason = '；'.join([*labels, reason] if reason else labels)
    return {**activity, 'result': result, 'result_reason': reason}


def record_glance(store, cfg, activity):
    activity = glance_activity_outcome(activity, cfg)
    entry = {
        'id': 'glance:' + activity['started_at'], 'kind': 'glance', 'time': activity['started_at'],
        'foreground': {k: str(activity.get('foreground', {}).get(k) or '')[:200] for k in ('application', 'title')},
        'account': str(activity.get('note') or activity.get('decision') or '')[:600],
        'actions': [{k: str(a.get(k) or '')[:lim] for k, lim in (('tool', 80), ('path', 120), ('state', 40))}
                    for a in activity.get('tools', [])[:4] if isinstance(a, dict)],
        'result': activity.get('result', ''),
        'result_reason': activity.get('result_reason', '')[:300] if activity.get('result_reason') != activity.get('decision') else '',
        **({'visual_status': vs[:60]} if (vs := str(activity.get('visual_status') or '').strip()) else {}),
        **({'deferred_thought': activity['deferred_thought'][:500]}
           if isinstance(activity.get('deferred_thought'), str) and activity['deferred_thought'].strip() else {}),
    }
    record_experience(store, cfg, entry)


def _recent_autonomy_entries(store, cfg, *, now_stamp=None, limit=RECENT_AUTONOMY_LIMIT):
    try:
        rows = store.read_incremental(f'{cfg.id}/autonomy.jsonl')
    except (OSError, UserError):
        return []
    if not rows:
        return []
    ref = aware_record_time(now_stamp) if now_stamp else None
    cutoff = (ref - timedelta(hours=RECENT_AUTONOMY_HOURS)) if ref is not None else None
    picked = []
    for row in activity_deliveries(store, cfg, reversed(rows[-12:])):
        if not isinstance(row, dict) or (when := aware_record_time(started := row.get('started_at'))) is None:
            continue
        if ref is not None and (fin := aware_record_time(row.get('finished_at') or row.get('time'))) is not None and fin > ref:
            continue
        if cutoff is not None and when < cutoff and picked:
            continue
        ok, bad = [], []
        for it in [t for t in (row.get('tools') or ()) if isinstance(t, dict)][:6]:
            tname, target, state = str(recorded_tool_name(it) or '').strip(), str(recorded_target(it, it.get('tool_target') or it.get('path')) or '').strip(), str(it.get('state') or '').strip()
            if not (label := f'{tname}({target})' if target and target != tname else tname):
                continue
            if state == '成功':
                ok.append(_short(label, 80))
            elif state in ('出错', '被拒绝', '结果未确认'):
                bad.append(f'{_short(label, 60)} [{state}]')
        saved = [str(p)[:80] for p in (row.get('lab_files_changed') or ()) if isinstance(p, str) and p.strip()]
        note = _short(activity_note(row), 220)
        picked.append({
            'id': 'autonomy:' + str(started), 'kind': 'autonomy', 'time': str(started),
            'when': local_time_label(started, now_stamp),
            'outcome': _OUTCOME_LABELS.get(row.get('result'), str(row.get('result') or 'recorded')),
            **({'confirmed_actions': ok[:4]} if ok else {}),
            **({'failed_or_unconfirmed': bad[:3]} if bad else {}),
            **({'saved_files': saved[:3]} if saved else {}),
            **({'thought_then': note} if note else {}),
            **({'unsent_thought': _short(row['deferred_thought'], 240)}
               if isinstance(row.get('deferred_thought'), str) and row['deferred_thought'].strip() else {}),
            **({'stop_reason': _short(row['result_reason'], 160)}
               if row.get('result') in ('失败', '部分完成', '被打断') and row.get('result_reason') else {}),
        })
        if len(picked) >= limit:
            break
    return list(reversed(picked))


def _attach_glance_causality(items, now_stamp=None):
    screen_by_glance = {}
    for it in items:
        if it.get('kind') == 'screen_message' and it.get('activity_id'):
            screen_by_glance.setdefault(it['activity_id'], []).append({
                'style': it.get('style', ''), 'text': it.get('text', ''),
                'when': local_time_label(it.get('time'), now_stamp),
                'display_result': it.get('display_result', 'shown'),
            })
    return [{**it, **({'when': local_time_label(it['time'], now_stamp)} if it.get('time') else {}),
             **({'said_because_of_glance': screen_by_glance[it['id']]}
                if it.get('kind') == 'glance' and it.get('id') in screen_by_glance else {})} for it in items]


def latest_heart_note(store, cfg, replies):
    with store.mutex:
        notes = [r for r in _current_items(store, cfg, tolerant=True) if r.get('kind') == 'heart']
    for row in replies:
        if 'heart_note' in row:
            notes.append(row)
        if isinstance(row.get('heart_followup'), dict) and 'heart_note' in row['heart_followup']:
            notes.append(row['heart_followup'])
    dated = ((s, r) for r in reversed(notes) if (s := aware_record_time(r.get('heart_note_time') or r.get('time'))) is not None)
    stamp, latest = max(dated, key=lambda p: p[0], default=(None, {}))
    text = latest.get('heart_note')
    return {'time': stamp.isoformat(), 'text': text} if isinstance(text, str) and text.strip() else None


def heart_context(store, cfg, replies, cutoff, *, now_stamp, autonomous):
    note = latest_heart_note(store, cfg, replies)
    if not note:
        return None
    source, window_start = aware_record_time(note['time']), aware_record_time(cutoff) if cutoff else None
    if (window_start and source < window_start) or (autonomous and aware_record_time(now_stamp) - source > timedelta(hours=RECENT_AUTONOMY_HOURS)):
        return None
    return note


def recent_experience_context(store, cfg, *, now_stamp=None, for_autonomy=False):
    with store.mutex:
        glance_items = _bounded([it for it in _current_items(store, cfg, tolerant=True) if it.get('kind') != 'heart'])
    combined = [*_attach_glance_causality(glance_items, now_stamp=now_stamp),
                *([] if for_autonomy else _recent_autonomy_entries(store, cfg, now_stamp=now_stamp))]
    if not combined:
        return None
    combined.sort(key=lambda it: str(it.get('time') or ''))
    while combined and len(json.dumps(combined, ensure_ascii=False).encode('utf-8')) > MAX_CONTEXT_BYTES - 1200:
        combined.pop(0)
    return (prompts.text('memory.recent_experiences.frame').rstrip('\n') + '\nRecords: '
            + json.dumps(combined, ensure_ascii=False, separators=(',', ':'))) if combined else None


def experience_entry_key(source_key, index):
    return f'{source_key}:entry:{index}' if source_key else ''


def erase_experience_drafts(store, role, memory_id, db):
    """Scrub live/legacy ledgers for an erased memory while leaving unrelated drafts intact."""
    from veil.paths import atomic_write_bytes

    base = store.root / role
    ledger, failures = base / REVIEW_LEDGER, base / FAILURE_LEDGER
    with store.mutex:
        records, writes = {}, {}
        pending = base / PENDING_DIGEST
        if pending.is_file():
            from veil.brain.storage import brain_events

            # SQLite can commit a stage before its memory ID reaches the experience ledger.
            keys = {s.get('source_key') for e in brain_events.read_rows(db, 'events', memory_id=memory_id)
                    for s in brain_events.read_rows(db, 'event-stages', e['event_id'])}
            saved = json.loads(pending.read_bytes())
            kept = [d for d in saved['decisions'] if d.get('id') != memory_id and d.get('continues') != memory_id
                    and (d['kind'] != 'entry' or experience_entry_key(d['source_key'], d['entry_index']) not in keys)]
            if len(kept) != len(saved['decisions']):
                writes[pending] = json.dumps(dict(saved, decisions=kept), ensure_ascii=False).encode()

        for path in (failures, *base.glob(f'archive/{REVIEW_ARCHIVE_PREFIX}*/{REVIEW_LEDGER}'), ledger):
            if path.is_file():
                rows = records[path] = []
                for raw in path.read_bytes().splitlines(keepends=True):
                    try:
                        row = json.loads(raw)
                    except (ValueError, UnicodeError):
                        row = None
                    rows.append((raw, row if isinstance(row, dict) else None))
        refs = {(r.get('source_key') or '', r.get('ref')) for _, r in records.get(ledger, ())
                if r and r.get('kind') == 'recovery-state' and r.get('memory_id') == memory_id}
        legacy_refs = {ref for _, ref in refs if isinstance(ref, str) and ref.startswith('legacy:')}
        needles = [memory_id.encode(), *(ref.encode() for ref in legacy_refs)]
        for path, rows in records.items():
            lines, changed = [raw for raw, _ in rows], False
            for idx, (raw, row) in enumerate(rows):
                if row is None:
                    if any(key in raw for key in needles):
                        raise ValueError('Damaged experience record may belong to the memory being erased')
                    continue
                source = row.get('source_key') or ''
                target = (memory_id in (row.get('id'), row.get('memory_id'), row.get('update'))
                          or (path == failures and bool(row.get('draft')) and legacy_failure_ref(row) in legacy_refs))
                updates = {k: '' for k in ('title', 'text', 'draft', 'seen', 'output') if target and row.get(k)}
                items, kept = row.get('items') or [], []
                for i, item in enumerate(items):
                    if isinstance(item, dict):
                        ref = item.get('ref') or f"{row.get('time') or ''}:{i}"
                        if (item.get('id') or row.get('memory_id')) == memory_id or (source, ref) in refs or ref in legacy_refs:
                            continue
                        if i != len(kept):
                            if not item.get('ref'):
                                item = {**item, 'ref': ref}
                            if (item.get('kind') or ('update' if row.get('memory_id') else 'entry')) == 'entry' and not item.get('entry_index'):
                                item = {**item, 'entry_index': i}
                    kept.append(item)
                if kept != items:
                    updates['items'] = kept
                if target and not kept and row.get('kind') in ('deferred-update', 'update-pending-review'):
                    lines[idx], changed = b'', True
                elif updates:
                    lines[idx], changed = (json.dumps({**row, **updates}, ensure_ascii=False) + '\n').encode(), True
            if changed:
                writes[path] = b''.join(lines)
        for path, data in writes.items():
            atomic_write_bytes(path, data)


def experience_health(status):
    """One current-work verdict for health inspection, diagnostics and maintenance notices."""
    last, recovery = status.get('last') or {}, status.get('recovery') or {}
    if status.get('enabled') is False:
        return 'paused'
    if status.get('available') is False:
        return 'unknown'
    if status.get('enabled') and status.get('available') and status.get('worker_exited'):
        return 'stalled'
    backlog = sum(int(recovery.get(key) or 0) for key in ('pending', 'needs-review', 'needs-source'))
    pending = status.get('pending_chars')
    if last.get('kind') == 'error' and (pending is None or pending > 0 or backlog):
        return 'error'
    if any(recovery.get(key) for key in ('needs-review', 'needs-source')):
        return 'attention'
    if last.get('kind') == 'budget':
        return 'budget'
    if last:
        return 'observed'
    return 'idle' if status.get('enabled') and status.get('available') else 'unknown'


def recovery_items(rows):
    reviews, states = {}, {}
    for row in rows:
        if row.get('kind') == 'recovery-state':
            states[str(row.get('source_key') or ''), str(row.get('ref') or '')] = row
        if row.get('kind') != 'manual-review':
            continue
        for idx, raw in enumerate(row.get('items') or []):
            if not isinstance(raw, dict):
                continue
            kind = str(raw.get('kind') or ('update' if row.get('memory_id') else 'entry'))
            item = {
                **raw, 'ref': str(raw.get('ref') or f"{row.get('time') or ''}:{idx}"), 'kind': kind,
                'source_key': str(row.get('source_key') or ''),
                'covers': list(row.get('covers') or raw.get('covers') or []),
                'message_ids': list(row.get('message_ids') or raw.get('message_ids') or []),
                'source': row.get('source') or raw.get('source'), 'legacy': bool(row.get('legacy')),
                'time': raw.get('failure_time') or row.get('time') or '',
                'entry_index': int(raw.get('entry_index') or (idx if kind == 'entry' else 0)),
            }
            reviews[item['source_key'], item['ref']] = item
    for key, item in reviews.items():
        state = states.get(key) or {}
        status = 'historical' if item.get('dismissed_at') else str(state.get('status') or '')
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
        item.update(status=status, attempts=int(state.get('attempts') or 0), last_error=last_error,
                    next_retry_at=str(state.get('next_retry_at') or ''),
                    memory_id=str(state.get('memory_id') or item.get('id') or ''),
                    event_id=str(state.get('event_id') or ''))
    return sorted(reviews.values(), key=lambda it: it['time'])


def recovery_counts(items):
    counts = dict.fromkeys(('pending', 'needs-review', 'needs-source', 'recovered', 'covered', 'historical', 'archived'), 0)
    for it in items:
        if it['status'] in counts:
            counts[it['status']] += 1
    return {'total': len(items), **counts}


class ExperienceRecoveryMixin:
    def _set_recovery_state(self, review, status, *, attempts, last_error='', memory_id='', next_retry_at=''):
        self.store.append(self.path, {
            'kind': 'recovery-state', 'source_key': review.get('source_key') or '', 'ref': review.get('ref') or '',
            'status': status, 'attempts': int(attempts or 0), 'last_error': str(last_error or '')[:300],
            'memory_id': memory_id or review.get('id') or '', 'next_retry_at': next_retry_at or '', 'time': self.budget.clock(),
        })

    def _save_review(self, source_key, items, *, covers=(), message_ids=(), source=None):
        row = {'kind': 'manual-review', 'source_key': source_key, 'items': items, 'covers': covers,
               'message_ids': message_ids, 'time': self.budget.clock(), **({'source': source} if source is not None else {})}
        with write_lock(self.store, self.cfg.id):
            alive_items = [it for it in items if not it.get('id') or self.memory.refresh_visibility(it['id'])]
            if not alive_items:
                return None
            row['items'] = alive_items
            self.store.append(self.path, row)
        return row

    def recovery_items(self, rows=None):
        rows = self._events() if rows is None else rows
        return recovery_items(rows)

    def recovery_summary(self, events=None):
        items = self.recovery_items(events)
        clean = [{'ref': it['ref'], 'kind': it['kind'], 'status': it['status'],
                  'title': safe_tool_activity_detail(str(it.get('title') or ''), limit=80),
                  'memory_id': it['memory_id'], 'time': str(it.get('time') or '')[:19],
                  'attempts': it['attempts'], 'chars': len(str(it.get('draft') or '')),
                  'last_error': it['last_error'][:120]} for it in items[:12]]
        return {**recovery_counts(items), 'items': clean}

    def _recover_item(self, item):
        source_key, draft = item['source_key'], str(item.get('draft') or '').strip()
        if contains_secret(draft, item.get('title')):
            return 'archived', 'draft cannot be verified for automatic recovery', ''
        if item['kind'] == 'entry' and item.get('title'):
            mid = self._save_entry({**item, 'text': draft}, item['source'], source_key, item['entry_index'])
            return ('recovered', '', mid) if mid else ('covered', 'already written', '')
        if item['kind'] != 'update':
            return 'archived', 'missing title or unknown recovery kind', ''
        mid = item['memory_id']
        res = self._save_update({'id': mid, 'text': draft}, item.get('seen'), source=item['source'],
                                source_key=source_key if item.get('deferred') else f'{source_key}:{mid}', recovery=True)
        if res is True:
            return 'recovered', '', mid
        status, reason = {
            'locked': ('pending', 'target locked'), 'closed': ('historical', 'target event merged or closed'),
            'missing': ('historical', 'target missing or hidden'), 'covered': ('covered', 'already in the target experience'),
            'no-version': ('archived', 'missing source version'), 'changed': ('archived', 'target changed since the draft'),
        }.get(res, ('archived', 'target changed or update not saved'))
        return status, reason, ''

    def _verified_recovery_item(self, item, visible):
        source_key, ids = item.get('source_key') or '', item.get('message_ids') or []
        if source_key.startswith('chat:') and not item.get('deferred'):
            ids = [part.split('#', 1)[0].split('@', 1)[0] for part in source_key[5:].split('|')]
        if not source_key or not ids:
            return None
        ids = list(dict.fromkeys(ids))
        source = item['source'] if isinstance(item.get('source'), dict) else {}
        saved_at = item['time']
        if item['ref'].startswith('legacy:') and not item.get('failure_time'):
            # Old imports sometimes stamped the review with the import time.
            saved_at = next((r.get('time') for r in self.failures() if legacy_failure_ref(r) == item['ref']), None)
        versions = _verified_versions(visible, ids, source.get('versions'), saved_at)
        if not versions:
            return None
        start, end = visible[ids[0]]['time'], visible[ids[-1]]['time']
        return {**item, 'message_ids': ids, 'covers': [start.isoformat(timespec='minutes'), end.isoformat(timespec='minutes')],
                'source': {**source, 'kind': 'chat', 'versions': versions, 'version': chat_source_version(versions, ids),
                           'from': start.isoformat(), 'to': end.isoformat(), 'message_ids': ids, 'count': len(ids)}}

    def _recover_pending(self, force=False, rows=None):
        attempted = written = 0
        visible = None
        for item in self.recovery_items(rows):
            if item['status'] not in ('pending', 'needs-source', 'needs-review'):
                continue
            if item.get('deferred') and item.get('memory_id') and self.sidecar.locked(item['memory_id']):
                continue
            if not force and (nr := aware_record_time(item.get('next_retry_at'))) is not None and self._now() < nr:
                continue
            if attempted == RECOVERY_BATCH:
                break
            attempted += 1
            attempts, memory_id = item['attempts'], ''
            try:
                if not item.get('draft') or item.get('problem'):
                    status, reason = 'archived', 'draft cannot be verified for automatic recovery'
                else:
                    if visible is None:
                        visible = {r['id']: r for r in visible_chat(self.store.read_incremental(self.chat_path))}
                    if (verified := self._verified_recovery_item(item, visible)) is None:
                        status, reason = 'archived', 'source messages missing or changed'
                    else:
                        status, reason, memory_id = self._recover_item(verified)
            except Exception as exc:
                attempts += 1
                status, reason = ('pending' if attempts < RECOVERY_ATTEMPTS else 'archived'), type(exc).__name__
            written += status == 'recovered'
            next_at = (self._now() + RECOVERY_RETRY).isoformat(timespec='seconds') if status == 'pending' else ''
            self._set_recovery_state(item, status, attempts=attempts, last_error=reason, memory_id=memory_id, next_retry_at=next_at)
        return {'attempted': attempted, 'written': written}
