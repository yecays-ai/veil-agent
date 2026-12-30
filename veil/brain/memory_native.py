"""Native Brain memory tools exposed through the shared chat tool loop.

The model decides what is worth keeping; Brain SQLite stores memories, versions and events.
The role can request deletion. The user decides.
"""
from contextlib import closing
import logging
import re
import unicodedata
import uuid

from veil.brain.experience_memory import chat_source_version, visible_chat
from veil.brain.memory_agent import record_memory, revise_memory
from veil.brain.memory_lookup import MemoryLookup, bound_memory_result, date_bound
from veil.brain.memory_tool_protocol import (
    CONTENT_LIMIT, HOLD, MEMORY_CATALOG, MEMORY_HISTORY, MEMORY_READ, MEMORY_TIMELINE,
    MERGED_MEMORY_LIMIT_BYTES, NATIVE_TOOLS, PINNED_LIMIT, SEARCH, TITLE_LIMIT, TRACE, WHY_LIMIT,
    MemoryToolResult, turn_provenance,
)
from veil.brain.recall.brain_retrieval import match_terms, recall_text
from veil.brain.recall.recall_budget import excerpt
from veil.brain.storage.brain_authority import (
    AmbiguousMemoryPassage, EditedMemoryBody, ProjectionLocked, UnconfirmedWrite, trace_changes,
)
from veil.brain.storage.brain_lock import write_lock
from veil.brain.storage.brain_read import BrainRead, effective_memory_body
from veil.brain.storage.brain_writer import MemoryCapacityError, WriteConflict, connect_write, save_delete_request
from veil.brain.storage.primitives import archived_card, card_revision, event_clock_time, normalize_paragraphs, parse_frontmatter, recall_visible
from veil.core.agent_types import identity_text
from veil.core.facts import visible_activity
from veil.tools import approvals

RETIRED_DELETE_FIELDS = ('hard_delete', 'deletion_request_id', 'deletion_decision')
_SOURCE_REF = re.compile(r'^(chat|autonomy):([A-Za-z0-9_.:+-]{1,120})$')


def _merge_provenance(memory, explicit_sources):
    """Combine live turn provenance with optional explicit chat:/autonomy: source refs."""
    base = turn_provenance.get()
    out = dict(base) if isinstance(base, dict) else {}
    refs = [raw.split(':', 1) for raw in explicit_sources or ()]
    kinds = [out['kind']] if out.get('kind') else []
    activities = {key for kind, key in refs if kind == 'autonomy'}
    live = out.get('activity_id', '').removeprefix('autonomy:')
    historical = activities - {live}
    if historical:
        rows = memory.store.read_incremental(f'{memory.cfg.id}/autonomy.jsonl')
        known = {r['started_at']: r for r in rows if isinstance(r, dict) and r.get('started_at') in historical}
        if not all(key in known and visible_activity(known[key]) for key in historical):
            raise ProjectionLocked('Activity unavailable. Check my_log for the original activity ID.')
    if live:
        activities.add(live)
    if activities:
        out['activity_ids'] = ['autonomy:' + key for key in sorted(activities)]
        out.setdefault('activity_id', out['activity_ids'][0])
        kinds.append('autonomy')
    # Explicit references date the experience. A later chat or wake can merely be when it was saved.
    stamps = [stamp for key in (historical or activities) if (stamp := event_clock_time(key))]
    mids = [key for kind, key in refs if kind == 'chat'] if refs else out.get('message_ids')
    if refs:
        out.pop('message_ids', None)
    expected = out.pop('chat_versions', {})
    if mids:
        rows = memory.store.read_incremental(f'{memory.cfg.id}/chat.jsonl')
        ids = set(mids)
        cited = sorted(visible_chat(rows, ids=ids), key=lambda r: (r['time'], r['id']))
        versions = {r['id']: r['version'] for r in cited}
        if len(versions) != len(ids) or any(mid in expected and expected[mid] != versions[mid][:16] for mid in ids):
            raise ProjectionLocked('A cited message is missing or no longer current. Check the source and retry.')
        ids = list(versions)
        out.update(message_ids=ids, version=chat_source_version(versions, ids), versions=versions, count=len(ids))
        if not historical:
            stamps.clear()
        stamps.extend(r['time'] for r in cited)
        kinds.append('chat')
    if stamps:
        out['from'], out['to'] = min(stamps).isoformat(), max(stamps).isoformat()
    if kinds:
        out['kind'] = '+'.join(dict.fromkeys(kinds))
    return out or None


def _validate_sources(raw):
    if raw is None:
        return None, None
    if not isinstance(raw, list) or len(raw) > 20 or any(not isinstance(it, str) or not _SOURCE_REF.match(it.strip()) for it in raw):
        return None, 'sources must be a list of refs like "chat:<id>" or "autonomy:<id>".'
    return [it.strip() for it in raw], None


class NativeMemoryTools:
    def __init__(self, memory, max_result_bytes=8192):
        self.memory, self.max_result_bytes = memory, max_result_bytes
        self.lookup = MemoryLookup(memory)
        self.autonomy_mode = False
        self.events = memory.event_memory()
        self.sidecar = memory.sidecar
        if self.events is not None:
            try:
                self.events.recover_interrupted()
            except Exception as exc:
                logging.getLogger(__name__).warning('startup event recovery failed (%s)', type(exc).__name__)
        self.tools = [HOLD, SEARCH, TRACE, MEMORY_HISTORY, MEMORY_CATALOG, MEMORY_READ,
                      *([MEMORY_TIMELINE] if self.events is not None else [])]

    def _memory_limit(self):
        vals = []
        for raw in (getattr(self.memory.cfg, 'max_output_tokens', 0),
                    (getattr(self.memory.cfg, 'tools', None) or {}).get('max_output_tokens', 0)):
            try:
                vals.append(int(raw or 0))
            except (TypeError, ValueError):
                vals.append(0)
        tokens = max(vals)
        return tokens * 4 if tokens > 0 else 0

    def _too_long(self, text):
        limit = self._memory_limit()
        return (len(text), limit) if limit and len(text) > limit else None

    def handles(self, name):
        return name in NATIVE_TOOLS

    def preview_summary(self, name, args):
        if isinstance(args, dict):
            if isinstance(target_id := args.get('target_id') or args.get('link_to'), str):
                return self.memory.title_for(target_id) or target_id
            if isinstance(title := args.get('title'), str) and title:
                return str(title)[:40]
        return name

    def invoke(self, name, args, approval=None, *, should_stop=None):
        try:
            if name in ('mem_shelf', 'read_memory', 'memory_history'):
                lookup = {'mem_shelf': self.lookup.catalog, 'read_memory': self.lookup.read, 'memory_history': self.lookup.history}
                return lookup[name](args, self.max_result_bytes)
            if name == 'memory_timeline':
                return self.lookup.timeline(args, self.events)
            if name == 'hold':
                return self._hold(args)
            if name == 'recall':
                return self._search(args)
            if name == 'trace_mem':
                return self._trace(args, approval, should_stop=should_stop)
            return 'This tool is not authorized for the current role. Choose an available tool; permissions cannot be bypassed.', '被拒绝', self.preview_summary(name, args)
        except (MemoryCapacityError, ProjectionLocked) as exc:
            return str(exc), '被拒绝', self.preview_summary(name, args)
        except UnconfirmedWrite as exc:
            return str(exc), '出错', self.preview_summary(name, args)
        except Exception as exc:
            if name == 'hold' and isinstance(args, dict) and args.get('target_id') is not None:
                kind = getattr(exc, 'memory_failure_type', None) or self.memory.tool_failure(name, exc)
                status = ('nothing was written' if getattr(exc, 'not_sent', False) is True
                          else 'write unconfirmed')
                return (f'Memory rewrite failed ({kind}): {status}. Read the target before retrying.',
                        '出错', 'hold')
            return 'The memory tool failed. Check the current memory state before retrying.', '出错', self.preview_summary(name, args)

    def _visible_id(self, memory_id, *, include_archive=False):
        if not isinstance(memory_id, str) or not memory_id or memory_id in self.memory.replacing_ids:
            return False
        row = self.memory._brain_read(lambda r: r.memories([memory_id], visibility_only=True).get(memory_id))
        return recall_visible(row) or (include_archive and archived_card(row))

    def _effective_card(self, memory_id):
        def read(reader):
            row = reader.memory(memory_id)
            if row is None:
                return None
            eff = effective_memory_body(reader.connection, memory_id, row['body'], archived=archived_card(row))
            return {**row, 'body': eff}
        return self.memory._brain_read(read)

    def panel_versions(self, memory_id, *, compare=False):
        def read(reader):
            reader.connection.execute('BEGIN')
            card = reader.memory(memory_id)
            if recall_visible(card) or archived_card(card):
                eff = effective_memory_body(reader.connection, memory_id, card['body'], archived=archived_card(card))
                return reader.versions(memory_id), eff

        snapshot = self.memory._brain_read(read)
        if snapshot is None:
            return None
        versions, current = snapshot
        out = []
        for index, row in enumerate(r for r in reversed(versions) if isinstance(r['old_content'], str)):
            meta, body = parse_frontmatter(row['old_content'])
            out.append({'index': index, 'time': row.get('time', ''), 'reason': row.get('operation_reason') or '',
                        'title': meta.get('title') or meta.get('name') or '', 'body': body,
                        'restorable': True})
        if compare:
            from veil.brain.brain_growth import compute_line_diff
            for row in out:
                row['diff'] = compute_line_diff(row['body'], current)
        return list(reversed(out))

    def panel_restore_version(self, memory_id, index, *, expected_sha256=''):
        chosen = next((r for r in self.panel_versions(memory_id) or [] if r['index'] == index), None)
        if chosen is None or not chosen['body']:
            return False, '找不到这个旧版本。'
        if not self._visible_id(memory_id):
            return False, '这条记忆已归档或不可用。'
        if len(chosen['body'].encode('utf-8')) > MERGED_MEMORY_LIMIT_BYTES:
            with BrainRead(self.memory.brain_authority.db_path) as reader:
                if not any(parse_frontmatter(r['old_content'])[1] == chosen['body'] for r in reader.versions(memory_id)):
                    return False, '找不到对应的历史原文，没有恢复。'
        args = {'bucket_id': memory_id, 'content': chosen['body'], '_restoring': True,
                **({'title': chosen['title']} if chosen['title'] else {}),
                **({'expected_sha256': expected_sha256} if expected_sha256 else {}),
                'edit_reason': identity_text('{user_name} restored an earlier version on the memory page.', self.memory.cfg)}
        result, state, _ = self._apply_trace(args, memory_id, by_lan=True)
        return (True, '已恢复，恢复前的样子也留了一份。') if state == '成功' else (False, result)

    def panel_unarchive(self, memory_id):
        row = self.memory._brain_read(lambda r: r.memory(memory_id)) if isinstance(memory_id, str) else None
        if not archived_card(row):
            return False, '找不到这条已归档的记忆。'
        try:
            self.memory.call('trace_mem', {'bucket_id': memory_id, 'restore': True, '_panel_edit': True})
        except ProjectionLocked as exc:
            return False, str(exc)
        except Exception:
            return False, '记忆服务这次没有恢复成功，记忆还在归档里。'
        if not self.memory.refresh_visibility(memory_id):
            return False, '记忆服务回答了，但这条还没回到记忆里；稍后刷新再看。'
        return True, '已恢复，它会重新被想起。'

    def panel_archive(self, memory_id):
        if not self._visible_id(memory_id):
            return False, '这条记忆不存在或已经删除。'
        result, state, _ = self._apply_trace({
            'bucket_id': memory_id, 'archive': True,
            'edit_reason': identity_text('{user_name} archived this memory on the memory page.', self.memory.cfg),
        }, memory_id, by_lan=True)
        return (True, '已移入归档，可随时恢复。') if state == '成功' else (False, result)

    def panel_lock(self, memory_id, locked):
        if not self._visible_id(memory_id, include_archive=True):
            return False, '这条记忆不存在或已经删除。'
        self.sidecar.set_locked(memory_id, bool(locked))
        return True, ('已锁定：他不能改、不能合并、不能归档这条。' if locked else '已解锁。')

    def panel_seen(self, memory_id):
        if isinstance(memory_id, str):
            self.sidecar.seen(memory_id)
        return True, '好。'

    def panel_edit(self, memory_id, changes, expected_sha256=''):
        fields = {k: v for k, v in changes.items() if k in ('title', 'content', 'why_remembered')}
        if (not isinstance(memory_id, str) or not fields or len(fields) != len(changes)
                or any(not isinstance(v, str) or (k != 'why_remembered' and not v.strip()) for k, v in fields.items())):
            return False, '没有可保存的修改。'
        limits = {'title': TITLE_LIMIT, 'why_remembered': WHY_LIMIT}
        too_long = [k for k, limit in limits.items() if len(fields.get(k, '')) > limit]
        content = fields.get('content', '')
        if len(content) > CONTENT_LIMIT:
            previous = self.memory.content_for(memory_id) or ''
            if not (self.events and self.events.event_for_memory(memory_id)) and len(content) > len(previous):
                too_long.append('content')
        if too_long:
            names = {'title': '标题', 'content': '内容', 'why_remembered': '为什么记'}
            return False, '、'.join(names[k] for k in too_long) + '太长了，请删短一点再保存。'
        if not self._visible_id(memory_id):
            if self.memory.is_archived(memory_id):
                return False, '这条记忆已归档，请先恢复活跃再编辑。'
            return False, '这条记忆不存在或已经删除。'
        args = {'bucket_id': memory_id, **fields,
                **({'expected_sha256': expected_sha256} if isinstance(expected_sha256, str) and expected_sha256 else {}),
                'edit_reason': identity_text('{user_name} edited this memory in the memory page.', self.memory.cfg)}
        result, state, _ = self._apply_trace(args, memory_id, by_lan=True)
        return state == '成功', ('已保存，旧版本已留档。' if state == '成功' else result)

    def panel_delete(self, memory_id, *, expected_sha256=''):
        pending = lambda: self.memory._brain_read(lambda r: r.confirmed_delete_pending(memory_id), default=False)
        if not isinstance(memory_id, str) or (not pending() and not self._visible_id(memory_id, include_archive=True)):
            return False, '这条记忆不存在或已经删除。'
        try:
            self.memory.erase(memory_id, expected_sha256=expected_sha256)
        except WriteConflict:
            return False, '这条记忆已更新，未删除。请重新打开后核对。'
        except Exception:
            return False, ('已确认删除，这条记忆不再参与召回；尚未擦除完，可以重试。' if pending() else '未确认删除，稍后可以重试。')
        return True, '已删除。'

    def _pinned_ids(self):
        with BrainRead(self.memory.brain_authority.db_path) as reader:
            return set(reader.pinned_ids())

    def _is_autonomous(self):
        return bool(self.autonomy_mode or getattr(getattr(self.memory, '_turn_local', None), 'isolated', None) is not None)

    def _priority_error(self, pinned, importance, reason, memory_id=None):
        if importance is not None and (type(importance) is not int or not 1 <= importance <= 10):
            return 'importance must be a whole number from 1 to 10.'
        if pinned is not None and type(pinned) is not bool:
            return 'pinned must be true or false.'
        if not pinned:
            return None
        if self._is_autonomous():
            return identity_text('Pinning is available only while chatting with {user_name}, not during autonomous activity.', self.memory.cfg)
        if memory_id is None and importance is not None:
            return 'A pinned memory always has importance 10; do not pass importance with pinned.'
        already = self._pinned_ids()
        if memory_id in already:
            return None
        if not any(unicodedata.category(ch)[0] not in 'ZC' for ch in reason):
            field = 'edit_reason' if memory_id else 'why_remembered'
            return f'Pinning needs {field}: say why this memory must always surface first.'
        if len(already) >= PINNED_LIMIT:
            return f'{PINNED_LIMIT} memories are already pinned. Unpin one first with trace_mem pinned=false.'

    def _regroup_stage(self, card, memory_id, args, summary, edit_reason):
        move_stage, move_to, split_stages = args.get('move_stage'), args.get('move_to'), args.get('split_stages')
        if move_stage and split_stages:
            return 'Use either move_stage+move_to or split_stages, not both.', '被拒绝', summary
        if self.events is None or not (event_id := self.events.event_for_memory(memory_id)):
            return 'This memory has no experience stages to move or split.', '被拒绝', summary
        if self.memory.surfaced_versions.get(memory_id) != card_revision(card):
            return 'This memory changed or has not been read. Read it again before moving or splitting stages.', '被拒绝', summary
        why = edit_reason.strip() or '纠正归组'
        if move_stage:
            if not isinstance(move_stage, str) or not isinstance(move_to, str) or not move_to.strip():
                return 'move_stage requires move_to (a shown target memory_id or event_id).', '被拒绝', summary
            target = move_to.strip()
            target_mid = (ev.get('memory_id') if (ev := self.events.event(target)) else target)
            if not target_mid or target_mid not in self.memory.surfaced_versions or not self.memory.refresh_visibility(target_mid):
                return 'move_to must be a shown active memory_id or event_id. Read or search it first.', '被拒绝', summary
            if not self.events.move_stage(move_stage.strip(), target, why=why, source_id=event_id):
                return 'Not moved. Check the source, target, locks and whether the stage is a separate paragraph.', '被拒绝', summary
            return MemoryToolResult(f'Moved stage {move_stage.strip()} to {target} (provenance preserved).', target_mid, edited=True), '成功', f'{summary}（移出阶段）'
        if not isinstance(split_stages, list) or not split_stages or any(not isinstance(s, str) or not s.strip() for s in split_stages):
            return 'split_stages must be a non-empty list of stage IDs from memory_timeline.', '被拒绝', summary
        title = args['title'].strip()[:TITLE_LIMIT] if isinstance(args.get('title'), str) and args['title'].strip() else ''
        new_eid = self.events.split_event(event_id, [s.strip() for s in split_stages], title=title, why=why)
        if not new_eid:
            return 'Not split. Choose intact paragraphs from one unlocked, unedited memory.', '被拒绝', summary
        new_ev = self.events.event(new_eid) or {}
        new_mid = new_ev.get('memory_id') or ''
        if new_mid:
            self.memory.mark_surfaced({new_mid: ''})
        return MemoryToolResult(f'Split stages into new memory {new_mid} (event {new_eid}, provenance preserved).', new_mid or memory_id, edited=True), '成功', f'{summary}（拆分经历）'

    def _validate_trace_target(self, args):
        memory_id = args.get('bucket_id')
        card = self._effective_card(memory_id) if isinstance(memory_id, str) else None
        summary = card and (card['title'] or card['name'])
        if any(args.get(k) not in (None, False, '', [], {}) for k in RETIRED_DELETE_FIELDS):
            msg = 'This delete operation or argument combination is not available. Use the supported delete flow and its required confirmation.'
            return None, (msg, '被拒绝', str(summary or 'trace_mem'))
        restore_requested = args.get('restore') in (1, True)
        available = bool(
            summary
            and memory_id not in self.memory.replacing_ids
            and (recall_visible(card) or (restore_requested and archived_card(card)))
        )
        if not available:
            return None, ('The target memory does not exist, is archived, or is unavailable.', '被拒绝', str(memory_id or 'trace_mem'))
        delete = args.get('delete', False)
        if type(delete) is not bool:
            return None, ('delete must be a Boolean.', '被拒绝', summary)
        if card['locked']:
            msg = identity_text(
                '{user_name} locked this memory on the memory page, so you cannot change or delete it. '
                'Save anything new as a separate memory with hold and link_to.',
                self.memory.cfg,
            )
            return None, (msg, '被拒绝', summary)
        edit_reason = args.get('edit_reason', '')
        if not isinstance(edit_reason, str) or len(edit_reason) > WHY_LIMIT:
            return None, (f'edit_reason must be text within the {WHY_LIMIT}-character limit.', '被拒绝', summary)
        explicit_sources, src_err = _validate_sources(args.get('sources'))
        if src_err:
            return None, (src_err, '被拒绝', summary)
        return (memory_id, card, summary, delete, edit_reason, explicit_sources), None

    @staticmethod
    def _normalize_pinned(args):
        pin = args.get('pinned')
        if type(pin) in (str, int):
            mapped = {
                '1': True, 'true': True, 'yes': True,
                '0': False, 'false': False, 'no': False,
            }.get(str(pin).strip().casefold(), pin)
            return mapped, {**args, 'pinned': mapped}
        return pin, args

    def _prepare_trace_edit(self, card, memory_id, args, summary, edit_reason, explicit_sources):
        old = card['body']
        if old is None:
            return None, ('The target memory could not be read, so it was not changed.', '被拒绝', summary)
        old_str, new_str = args.get('old_str'), args.get('new_str')
        patch = isinstance(old_str, str) and bool(old_str) and isinstance(new_str, str)
        if (old_str or new_str) and (not patch or args.get('content')):
            return None, ('Use either content or one old_str/new_str pair, never both.', '被拒绝', summary)
        submitted = new_str if patch else args.get('content')
        if isinstance(submitted, str) and (too_long := self._too_long(submitted.strip())):
            msg = (
                f'content would be {too_long[0]} characters; the most this model can write '
                f'in one answer is about {too_long[1]}. Nothing was changed.'
            )
            return None, (msg, '被拒绝', summary)
        if 'title' in args:
            new_title = args.get('title')
            if not isinstance(new_title, str) or not new_title.strip() or len(new_title) > TITLE_LIMIT:
                return None, (f'title must be non-empty text within {TITLE_LIMIT} characters.', '被拒绝', summary)
        if 'why_remembered' in args:
            new_why = args.get('why_remembered')
            if not isinstance(new_why, str) or len(new_why) > WHY_LIMIT:
                return None, (f'why_remembered must be text within {WHY_LIMIT} characters.', '被拒绝', summary)
        pin, args = self._normalize_pinned(args)
        if error := self._priority_error(pin, args.get('importance'), edit_reason, memory_id):
            return None, (error, '被拒绝', summary)
        merge = args.get('merge_into')
        if merge and (not isinstance(merge, str) or merge not in self.memory.surfaced_versions):
            return None, ('Choose a shown active memory as the merge target.', '被拒绝', summary)
        editing = patch or bool(merge or args.get('content')) or 'title' in args or 'why_remembered' in args
        revision = self.memory.surfaced_versions.get(memory_id) if editing else None
        current_revision = card_revision(card) if editing else None
        fully_read = editing and revision == current_revision
        # A unique exact passage can be corrected without replacing the unread remainder.
        excerpt_patch = patch and not merge and getattr(revision, 'revision', None) == current_revision
        if editing and not fully_read and not (excerpt_patch and 'title' not in args and 'why_remembered' not in args):
            return None, ('This memory changed or has not been read. Read it again before editing.', '被拒绝', summary)
        provenance = _merge_provenance(self.memory, explicit_sources)
        trace_args = {**args, **({'expected_sha256': current_revision} if editing else {})}
        if editing and provenance:
            trace_args['_source_versions'] = provenance.pop('versions', None)
            trace_args['_revision'] = {'source': provenance}
            if patch or not args.get('content'):
                trace_args['_revision']['patch'] = True
        return (trace_args, args, patch, merge, fully_read, old, old_str, new_str), None

    def _trace(self, args, approval, *, should_stop=None):
        validated, err = self._validate_trace_target(args)
        if err is not None:
            return err
        memory_id, card, summary, delete, edit_reason, explicit_sources = validated
        if 'merge_into' in args and (not args['merge_into'] or set(args) - {'bucket_id', 'merge_into', 'edit_reason'}):
            return 'Use merge_into alone to archive a duplicate. To combine text use hold(target_id, merge_ids, content).', '被拒绝', summary
        if delete:
            reason = args.get('delete_reason', '')
            if not isinstance(reason, str) or not reason.strip() or len(reason) > WHY_LIMIT:
                return f'A delete request must include a reason within the {WHY_LIMIT}-character limit.', '被拒绝', summary
            if self._is_autonomous():
                return self._queue_delete(memory_id, summary, reason)
            return self._approve_delete(memory_id, summary, reason, approval, should_stop)
        if args.get('move_stage') or args.get('split_stages'):
            return self._regroup_stage(card, memory_id, args, summary, edit_reason)
        close_event = args.get('close_event', False)
        if type(close_event) is not bool:
            return 'close_event must be a Boolean.', '被拒绝', summary
        if close_event:
            return self._close_event(card, memory_id, args, summary, edit_reason)
        prepared, err = self._prepare_trace_edit(card, memory_id, args, summary, edit_reason, explicit_sources)
        if err is not None:
            return err
        trace_args, normalized_args, patch, merge, fully_read, old, old_str, new_str = prepared
        result = self._apply_trace(trace_args, summary, by_lan=False)
        if result[1] == '成功' and fully_read and not merge:
            updated = {**card, **trace_changes(normalized_args)}
            if patch:
                updated['body'] = old.replace(old_str, new_str, 1)
            self.memory.mark_surfaced({memory_id: card_revision(updated)})
        return result

    def _close_event(self, card, memory_id, args, summary, edit_reason):
        others = ('content', 'old_str', 'new_str', 'title', 'why_remembered', 'pinned', 'importance', 'archive', 'restore', 'merge_into')
        if any(args.get(k) not in (None, False, '') for k in others):
            return 'Use close_event on its own without other changes; nothing was changed.', '被拒绝', summary
        if not edit_reason.strip():
            return 'Closing an event requires edit_reason explaining what confirmed it ended.', '被拒绝', summary
        if self.memory.surfaced_versions.get(memory_id) != card_revision(card):
            return 'This memory changed or has not been read. Read it again before closing its event.', '被拒绝', summary
        if self.events is None or not (event_id := self.events.event_for_memory(memory_id)):
            return 'This memory has no open experience event to close.', '被拒绝', summary
        outcome = self.events.close_event(event_id, edit_reason.strip())
        if outcome == 'closed':
            return f'Experience event {event_id} closed (remains searchable and reopens on new stages).', '成功', f'{summary}（已结案）'
        if outcome == 'already':
            return f'Experience event {event_id} is already closed.', '成功', summary
        if outcome in ('locked', 'edited'):
            return identity_text('{user_name} locked or edited this experience, so its event cannot be closed automatically.', self.memory.cfg), '被拒绝', summary
        return f'The experience event could not be closed ({outcome}).', '被拒绝', summary

    def _apply_trace(self, args, summary, *, by_lan):
        memory_id, edit_reason = args['bucket_id'], args.get('edit_reason', '')
        expected_sha = args.get('expected_sha256') if isinstance(args.get('expected_sha256'), str) else ''
        excluded = (*RETIRED_DELETE_FIELDS, 'edit_reason', 'delete', 'expected_sha256',
                    'sources', 'move_stage', 'move_to', 'split_stages')
        safe_args = {k: v for k, v in args.items() if not k.startswith('_') and k not in excluded}
        safe_args.update({
            'delete': False,
            '_panel_edit': by_lan,
            'edit_reason': edit_reason,
            'archive_raw': True,
        })
        if by_lan and args.get('_restoring'):
            safe_args['_restoring'] = True
        if expected_sha:
            safe_args['expected_sha256'] = expected_sha
        for key in ('_revision', '_source_versions'):
            if isinstance(args.get(key), dict):
                safe_args[key] = args[key]
        try:
            edited = not by_lan and any(args.get(k) not in (None, '') for k in ('content', 'title', 'old_str', 'new_str'))
            result = self.memory.call('trace_mem', safe_args, via='edit' if edited else None)
        except WriteConflict:
            return '这段记忆在你编辑期间已被更新，请刷新核对后再保存（你的草稿仍保留）。', '冲突', summary
        except (AmbiguousMemoryPassage, MemoryCapacityError, ProjectionLocked) as exc:
            return str(exc), '被拒绝', summary
        except UnconfirmedWrite as exc:
            return str(exc), '出错', summary
        except Exception as exc:
            msg = ('The memory update failed; nothing was written.' if getattr(exc, 'not_sent', False)
                   else 'The memory update was not confirmed. Check this memory before retrying.')
            return msg, '出错', summary
        version_note = (
            ' Complete memory before the change (including metadata) has been saved.'
            if isinstance(result, EditedMemoryBody) else ''
        )
        feedback = f'{result}{version_note}\nReason for this operation: {edit_reason.strip() or "not provided"}.'
        bounded = bound_memory_result(feedback, self.max_result_bytes)
        if isinstance(result, EditedMemoryBody) and not any(safe_args.get(k) for k in ('merge_into', 'archive', 'restore')):
            bounded = MemoryToolResult(bounded, memory_id, edited=True)
        return bounded, '成功', summary + ('（旧版本已留档）' if version_note else '')

    def _approve_delete(self, memory_id, summary, reason, approval, should_stop):
        scope = {'op': 'memory_delete', 'memory_id': str(memory_id)}
        prompt = f"{self.memory.cfg.name} 想删除记忆 #{memory_id}：{summary}\n理由：{str(reason or '未提供')[:WHY_LIMIT]}。同意吗？y/N "
        try:
            approvals.authorize_now(approval, kind='action', summary=summary, scope=scope, prompt=prompt, should_stop=should_stop)
        except approvals.ApprovalDenied as exc:
            return *approvals.refusal(exc.reason, self.memory.cfg, '{user_name} did not approve the deletion; the memory remains.'), summary
        if callable(should_stop) and should_stop():
            return 'Stopped before deletion; the memory remains.', '被拒绝', summary
        if self._delete(memory_id):
            return 'Deletion was not confirmed. Check the memory state before retrying.', '出错', summary
        return identity_text('{user_name} approved; the memory and its saved old versions were erased.', self.memory.cfg), '成功', f'{summary}（已彻底删除）'

    def _save_delete_request(self, row):
        with write_lock(self.memory.store, self.memory.cfg.id), closing(connect_write(self.memory.brain_authority.db_path)) as conn:
            save_delete_request(conn, row)

    def _queue_delete(self, memory_id, summary, reason):
        request = {'request_id': uuid.uuid4().hex, 'memory_id': memory_id, 'title': summary, 'reason': reason.strip(), 'status': 'pending'}
        try:
            self._save_delete_request(request)
        except Exception:
            try:
                self._save_delete_request({**request, 'status': 'failed'})
            except Exception:
                pass
            return 'The pending deletion request could not be saved safely; the memory was not deleted. Retry later.', '出错', summary
        self.memory.messages.put(f'待处理的删除申请：记忆 #{memory_id}「{summary}」，理由：{reason or "未提供"}。')
        return identity_text('The memory was placed in pending deletion for {user_name} to review.', self.memory.cfg), '成功', summary

    def process_pending_deletions(self, approval, *, should_stop=None):
        notes = []
        for row in self.memory._brain_read(lambda r: r.pending_delete_requests(), default=[]):
            if callable(should_stop) and should_stop():
                break
            if row.get('status') != 'pending':
                continue
            memory_id, title = row.get('memory_id'), row.get('title')
            if not isinstance(memory_id, str):
                self._save_delete_request({**row, 'status': 'rejected', 'decision_reason': '请求记录无效'})
                continue
            if self.memory.deleted_for(memory_id):
                self._save_delete_request({**row, 'status': 'approved_external'})
                self.memory.messages.put(f'记忆 #{memory_id}「{title}」已在记忆面板处理；没有重复删除。')
                notes.append(f'Memory {memory_id} ({title}) was already handled in the memory panel; no duplicate deletion was performed.')
                continue
            if self.memory.is_archived(memory_id):
                self._save_delete_request({**row, 'status': 'rejected', 'decision_reason': '目标记忆已归档'})
                continue
            prompt = f"{self.memory.cfg.name} 的自主删除申请：记忆 #{memory_id}「{title}」\n理由：{row.get('reason') or '未提供'}。同意删除吗？y/N "
            scope = {'op': 'memory_pending_delete', 'request_id': str(row.get('request_id') or ''), 'memory_id': str(memory_id)}
            grant = approvals.ask_now(approval, kind='action', summary=str(title or memory_id), scope=scope, prompt=prompt, should_stop=should_stop)
            if grant.reason not in ('approved', 'denied') or (callable(should_stop) and should_stop()):
                break
            accepted = grant.status == approvals.STATUS_APPROVED
            if accepted:
                try:
                    approvals.consume(grant, expected_kind='action', expected_scope=scope, should_stop=should_stop)
                except approvals.ApprovalDenied:
                    continue
                if callable(should_stop) and should_stop():
                    break
                if self._delete(memory_id):
                    self.memory.messages.put(f'Deletion request #{memory_id} was not completed; check its state before retrying.')
                    continue
                status, note = 'approved', f'已同意并删除自主申请的记忆 #{memory_id}「{title}」。 {self.memory.cfg.name} 的理由：{row.get("reason") or "未提供"}'
            else:
                status, note = 'rejected', f'未同意删除记忆 #{memory_id}「{title}」；申请已关闭。 {self.memory.cfg.name} 的理由：{row.get("reason") or "未提供"}'
            self._save_delete_request({**row, 'status': status, **({'reason': '', 'title': ''} if accepted else {})})
            self.memory.messages.put(note)
            outcome = 'was approved and deleted' if accepted else 'was not approved; its pending marker was removed'
            notes.append(f'The pending deletion request for memory {memory_id} ({title}) {outcome}. Request reason: {row.get("reason") or "not provided"}.')
        return notes

    def _delete(self, memory_id):
        try:
            self.memory.erase(memory_id)
            return None
        except Exception:
            return 'The deletion was not confirmed. Check its state before retrying with /delete.'

    @staticmethod
    def _event_note(saved):
        return ' The text is saved, but its search index is pending and will be retried.' if saved.get('index_pending') else ''

    def _validate_hold_args(self, args, summary):
        content = args.get('content')
        title = args.get('title')
        target_id = args.get('target_id')
        link_to = args.get('link_to')
        why = args.get('why_remembered', '')
        needs_title = target_id is None and link_to is None
        if (not isinstance(content, str) or not content.strip() or not isinstance(why, str)
                or (needs_title and (not isinstance(title, str) or not title.strip()))):
            return None, ('To create a memory, provide content and title. To update one, provide content.', '被拒绝', summary)
        if target_id is None and args.get('merge_ids'):
            return None, ('Retrieved memories can be merged only when target_id is explicitly specified.', '被拒绝', summary)
        if target_id is not None and link_to is not None:
            return None, ('Use target_id to rewrite the same event, or link_to to append new progress to it; not both.', '被拒绝', summary)
        if too_long := self._too_long(content.strip()):
            msg = (f'The memory is {too_long[0]} characters; the most this model can write in one answer is about {too_long[1]}. '
                   'Save it as a shorter whole memory, or split it into stages with link_to. Nothing was saved.')
            return None, (msg, '被拒绝', summary)
        if len(why) > WHY_LIMIT or (isinstance(title, str) and len(title) > TITLE_LIMIT):
            return None, ('The title or why_remembered is too long. Shorten it and save again.', '被拒绝', summary)
        explicit_sources, src_err = _validate_sources(args.get('sources'))
        if src_err:
            return None, (src_err, '被拒绝', summary)
        return {
            'content': content, 'title': title, 'target_id': target_id,
            'link_to': link_to, 'why': why, 'explicit_sources': explicit_sources,
        }, None

    def _format_hold_result(self, saved, fields, link_to, summary):
        memory_id = saved['memory_id']
        if saved.get('duplicate') and not saved.get('changed'):
            return MemoryToolResult(f'This entry is already saved (memory {memory_id}). Nothing changed.', memory_id), '成功', summary
        if versions := saved.get('_versions'):
            before, after = versions
            if before is None or self.memory.surfaced_versions.get(memory_id) == before:
                self.memory.mark_surfaced({memory_id: after})
        elif not saved.get('event_id'):
            self.memory.mark_surfaced({memory_id: card_revision({**fields, 'body': fields['content']})})
        if event_id := saved.get('event_id'):
            stage_id = saved.get('stage_id') or ''
            if saved.get('duplicate'):
                msg = f'Updated interpretation for stage {stage_id} in memory {memory_id}.'
                return MemoryToolResult(msg, memory_id, edited=True), '成功', f'修订理解：{summary}'
            note = self._event_note(saved)
            if saved.get('separate_linked'):
                msg = f'Target memory {link_to} is locked; saved as a separate linked memory {memory_id} (event {event_id}, stage {stage_id}).{note}'
                return MemoryToolResult(msg, memory_id), '成功', f'新建：{summary}（接着 {link_to}）'
            if link_to:
                msg = f'Updated memory {memory_id} (event {event_id}, stage {stage_id}): appended new progress.{note}'
                return MemoryToolResult(msg, memory_id, edited=True), '成功', f'续记：{summary}'
            msg = f"Saved memory {memory_id} 《{saved['title']}》 (event {event_id}, stage {stage_id}).{note}"
            return MemoryToolResult(msg, memory_id), '成功', f'新建：{summary}'
        linked = f'，接着「{self.memory.title_for(link_to) or link_to}」' if link_to and link_to != memory_id else ''
        text = f'Memory saved. memory_id: {memory_id}' + (f' It continues {link_to}.' if linked else '')
        return MemoryToolResult(text, memory_id), '成功', f'新建：{summary}{linked}'

    def _hold(self, args):
        summary = self.preview_summary('hold', args)
        parsed, error = self._validate_hold_args(args, summary)
        if error is not None:
            return error
        target_id, link_to = parsed['target_id'], parsed['link_to']
        importance, pinned = args.get('importance'), args.get('pinned')
        if target_id is not None:
            if importance is not None or pinned is not None:
                return 'importance and pinned apply only to a new memory. Change an existing one with trace_mem.', '被拒绝', summary
            return self._rewrite(args, summary, explicit_sources=parsed['explicit_sources'])
        if error := self._priority_error(pinned, importance, parsed['why']):
            return error, '被拒绝', summary
        if link_to is not None and (not isinstance(link_to, str) or link_to not in self.memory.surfaced_versions
                                    or not self.memory.refresh_visibility(link_to)):
            msg = ('link_to must be a memory you were shown: an automatic recall, a recall result '
                   'or one the program offered. Search again and use its ID.')
            return msg, '被拒绝', summary
        raw_fields = {
            'content': parsed['content'].strip(),
            'title': parsed['title'].strip() if isinstance(parsed['title'], str) else '',
            'why_remembered': parsed['why'].strip(),
            'meaning': ' '.join(str(args.get('interpretation') or '').split())[:300],
            'pinned': pinned,
            'importance': importance,
            'link_to': link_to,
        }
        fields = {k: v for k, v in raw_fields.items() if v}
        source = _merge_provenance(self.memory, parsed['explicit_sources'])
        saved = record_memory(self.memory, fields, events=self.events, via='hold', source=source)
        return self._format_hold_result(saved, fields, link_to, summary)

    def _rewrite(self, args, summary, *, explicit_sources=None):
        target_id = args.get('target_id')
        content = args['content'].strip()
        why = args.get('why_remembered', '')
        title = args.get('title')
        merge_ids = args.get('merge_ids', [])
        if not isinstance(merge_ids, list) or any(not isinstance(k, str) for k in merge_ids) or len(set(merge_ids)) != len(merge_ids):
            return 'merge_ids must be a list of distinct IDs of memories you were shown. Search again and use only those IDs.', '被拒绝', summary
        seen = self.memory.surfaced_versions.copy()
        if not isinstance(target_id, str) or target_id not in seen:
            return 'target_id must be a memory you were shown. Search again and use its ID.', '被拒绝', summary
        source_ids = [k for k in merge_ids if k != target_id]
        ids = [target_id, *source_ids]
        cards = self.memory.visible_records(ids, with_story=True)
        if any(k not in seen for k in source_ids) or len(cards) != len(ids):
            return 'Use only memories you were shown and can still read. Search again before retrying.', '被拒绝', summary
        if locked := [key for key in ids if cards[key]['locked']]:
            refusal = (identity_text('{user_name} locked ', self.memory.cfg) + ', '.join(locked)
                       + ' on the memory page, so you cannot change, merge or archive it. Save what is new as a separate memory with link_to instead.')
            return refusal, '被拒绝', summary
        if any(card_revision(cards[key]) != seen[key] for key in ids):
            return 'Memory changed or was partly read. Read the full current version before rewriting or merging.', '被拒绝', summary
        sources = {key: cards[key]['body'] for key in source_ids}
        provenance = _merge_provenance(self.memory, explicit_sources)
        try:
            reason, event_id, receipt = revise_memory(
                self.memory, target_id, content, cards[target_id]['body'], events=self.events, via='rewrite',
                reason='hold(target_id) 重写', title=title.strip()[:TITLE_LIMIT] if isinstance(title, str) else '',
                why=why.strip(), sources=sources, source=provenance, archive_raw=True,
                expected_revisions={key: seen[key] for key in ids})
        except WriteConflict as exc:
            subject = 'The target' if exc.args == (target_id,) else 'A source memory'
            return f'{subject} changed after search. Nothing was updated; search again before retrying.', '出错', summary
        if reason == 'unchanged':
            return 'This is already exactly what the memory says; nothing was written.', '成功', f'已存在：{summary}'
        if reason != 'revised':
            msgs = {
                'closed': 'This experience is closed or merged; nothing was rewritten.',
                'empty': 'content must not be empty; nothing was rewritten.',
                'conflict': 'The target changed after search, so it was not updated. Run recall again before retrying.',
                'merge_blocked': 'A memory selected for merging is closed, merged, or edited by {user_name}; nothing was updated.',
            }
            fallback = 'This experience was changed by {user_name} or is locked; nothing was rewritten.'
            return identity_text(msgs.get(reason, fallback), self.memory.cfg), '被拒绝', summary
        with self.memory.mutex:
            for key in source_ids:
                self.memory.surfaced_versions.pop(key, None)
        card = {**cards[target_id], 'body': normalize_paragraphs(content) if event_id else content}
        if isinstance(title, str) and title.strip():
            card['title'] = title.strip()[:TITLE_LIMIT]
        if why.strip():
            card['why_remembered'] = why.strip()
        self.memory.mark_surfaced({target_id: card_revision(card)})
        if event_id:
            dup_note = f' Archived duplicates: {", ".join(sources)}.' if sources else ''
            return MemoryToolResult(f'Memory {target_id} rewritten (event {event_id}).{dup_note}', target_id, edited=True), '成功', summary
        result = (identity_text('The memory was rewritten; its previous version was archived and {user_name} can restore it.', self.memory.cfg)
                  if isinstance(receipt, EditedMemoryBody) else 'The requested changes were saved.')
        if source_ids:
            result += f' Archived as copies of it: {", ".join(source_ids)}.'
        dup_label = f'；归档 {len(source_ids)} 条重复' if source_ids else ''
        return MemoryToolResult(result, target_id, edited=True), '成功', f'重写：{summary}（{target_id}）{dup_label}'

    def _validate_search_args(self, args):
        query = args.get('query')
        if not isinstance(query, str) or not query.strip():
            return None, ('The search query must be non-empty text.', '被拒绝', 'recall')
        try:
            start = date_bound(args.get('date_from'), upper=False)
            end = date_bound(args.get('date_to'), upper=True)
        except ValueError:
            return None, ('date_from and date_to must be dates written YYYY-MM-DD.', '被拒绝', 'recall')
        if start and end and start > end:
            return None, ('date_from cannot be later than date_to.', '被拒绝', 'recall')
        offset = args.get('offset', 0)
        if type(offset) is not int or offset < 0:
            return None, ('offset must be a non-negative integer.', '被拒绝', 'recall')
        size = args.get('limit', self.memory.retrieval_settings['candidate_k'])
        if type(size) is not int or not 1 <= size <= 32:
            return None, ('limit must be an integer from 1 to 32.', '被拒绝', 'recall')
        return {
            'query': query,
            'date_from': args['date_from'].strip() if start else '',
            'date_to': args['date_to'].strip() if end else '',
            'offset': offset,
            'size': size,
        }, None

    def _fit_search_results(self, rendered, query, offset, more, *, has_explicit_limit):
        separator = '\n---\n'
        marker = '\n[已截断]'
        chunks = [f'{h}\n{d}' for _, _, h, d in rendered]
        tails = [f'\nnext_offset: {offset + pos}' for pos, *_ in rendered[1:]] + [more]
        if not has_explicit_limit:
            # Page at a record boundary. If even the first record is oversized,
            # retain the searchable previews and full-text links below.
            remaining = self.max_result_bytes
            for i, chunk in enumerate(chunks):
                tail = tails[i]
                remaining -= len(chunk.encode()) + (len(separator) if i else 0)
                if remaining < len(tail):
                    if i:
                        more = tails[i - 1]
                        rendered, chunks = rendered[:i], chunks[:i]
                    break
        result = separator.join(chunks) + more
        found = [key for _, key, _, _ in rendered]
        completed_ids = set(found)
        if len(result.encode()) <= self.max_result_bytes:
            return rendered, chunks, found, completed_ids, result, more
        remaining = self.max_result_bytes - len(marker.encode())
        for i, (pos, _, header, _) in enumerate(rendered):
            cost = len(header.encode()) + 1 + (len(separator) if i else 0)
            if cost + len(tails[i]) > remaining:
                more = f'\nnext_offset: {offset + pos}'
                rendered = rendered[:i]
                break
            remaining -= cost
        if not rendered:
            return None
        remaining -= len(more)
        terms = match_terms(query)
        chunks, found, completed_ids = [], [], set()
        for i, (_, key, header, display) in enumerate(rendered):
            space = remaining // (len(rendered) - i)
            part = excerpt(display, terms, lambda s, n=space: len(s.encode()) <= n)
            if part.strip():
                found.append(key)
                if part == display:
                    completed_ids.add(key)
            remaining -= len(part.encode())
            chunks.append(f'{header}\n{part}')
        result = separator.join(chunks) + marker + more
        return rendered, chunks, found, completed_ids, result, more

    @staticmethod
    def _wrap_search_result(result, rendered, chunks, found, completed_ids, offset, more):
        separator = '\n---\n'
        wrapped = MemoryToolResult(
            result,
            found[0] if found else '',
            complete_read=len(completed_ids) == len(found),
            completed_ids=completed_ids,
        )
        # A later request-budget cut must resume at the first ID not shown.
        start = 0
        wrapped.recall_page = []
        wrapped.read_bounds = {}
        for (pos, key, header, _), chunk in zip(rendered, chunks):
            if key in found:
                wrapped.read_bounds[key] = (start + len(header) + 1, start + len(chunk))
            wrapped.recall_page.append((start, start + len(header), offset + pos))
            start += len(chunk) + len(separator)
        wrapped.recall_tail = (start - len(separator), more)
        return wrapped

    def _search(self, args):
        params, error = self._validate_search_args(args)
        if error is not None:
            return error
        query, offset, size = params['query'], params['offset'], params['size']
        hits = self.memory.search(
            query.strip(), limit=size + 1, offset=offset,
            date_from=params['date_from'], date_to=params['date_to'],
        )
        rows = self.memory.visible_records((h['id'] for h in hits[:size]), with_story=True)
        more = f'\nnext_offset: {offset + size}' if len(hits) > size else ''
        rendered = []
        for pos, hit in enumerate(hits[:size]):
            key = hit['id']
            if key not in rows:
                continue
            title = rows[key]['title'] or rows[key]['name'] or '标题未登记'
            event_id = rows[key].get('event_id') if self.events else None
            timeline = f' | memory_timeline event_id: {event_id}' if event_id else ''
            header = f'[Memory ID: {key} | Title: {title}{timeline}]'
            rendered.append((pos, key, header, recall_text(rows[key])))
        if not rendered:
            return 'No relevant memories were found.' + more, '成功', query.strip()[:40]
        fitted = self._fit_search_results(rendered, query, offset, more, has_explicit_limit='limit' in args)
        if fitted is None:
            return 'Result capacity too small for a memory entry.', '出错', 'recall'
        rendered, chunks, found, completed_ids, result, more = fitted
        self.memory.mark_surfaced({key: card_revision(rows[key]) if key in completed_ids else '' for key in found})
        wrapped = self._wrap_search_result(result, rendered, chunks, found, completed_ids, offset, more)
        return wrapped, '成功', query.strip()[:40]
