"""Native Brain memory tools exposed through the shared chat tool loop.

The model decides what is worth keeping; Brain SQLite stores memories, versions and events.
Deleting is not offered to the model: /delete stays with the user.
"""
from contextlib import closing
import json
import logging
from sqlite3 import Error as SQLiteError
import unicodedata
import uuid

from veil.brain.event_story import is_retired
from veil.brain.memory_lookup import MemoryLookup, bound_memory_result, date_bound
from veil.brain.memory_tool_protocol import (
    HOLD, MEMORY_CATALOG, MEMORY_HISTORY, MEMORY_READ, MEMORY_TIMELINE,
    NATIVE_TOOLS, PINNED_LIMIT, SEARCH, TRACE, MemoryToolResult,
)
from veil.brain.recall.brain_retrieval import SEARCH_SPARE_HITS
from veil.brain.storage.brain_authority import (
    AmbiguousMemoryPassage, EditedMemoryBody, ProjectionLocked, Sidecar, UnconfirmedWrite,
)
from veil.brain.storage.brain_lock import write_lock
from veil.brain.storage.brain_read import BrainRead, memory_story, recall_visible
from veil.brain.storage.brain_writer import WriteConflict, connect_write, save_delete_request
from veil.brain.storage.primitives import parse_frontmatter
from veil.core.agent_types import UserError, identity_text
from veil.tools import approvals

CONTENT_LIMIT, TITLE_LIMIT, WHY_LIMIT = 1500, 100, 500
MERGED_MEMORY_LIMIT_BYTES = 48 * 1024
DESCRIPTION = ('Memory tools are separate from file access. Use hold to save lasting experience and '
               'breath_search to find a known memory; use trace for edits and the catalog/timeline tools '
               'for library status. Archived or deleted memories are withheld by the program. ')


class NativeMemoryTools:
    SEARCH_RESULTS_LIMIT = 20

    def __init__(self, memory, max_result_bytes=8192, model=None):
        self.memory, self.max_result_bytes = memory, max_result_bytes
        self.lookup, self.model = MemoryLookup(memory), model if callable(model) else None
        self.search_results, self.description, self.autonomy_mode = {}, DESCRIPTION, False
        self.events = memory.event_memory(self.model)
        self.sidecar = self.events.sidecar if self.events is not None else Sidecar(memory.store, memory.cfg.id, memory.budget.clock)
        if self.events is not None:
            try:
                self.events.dream_pass('startup')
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
            if isinstance(target_id := args.get('target_id'), str):
                return self.memory.title_for(target_id) or target_id
            if isinstance(title := args.get('title'), str) and title:
                return str(title)[:40]
        return name

    def invoke(self, name, args, approval=None, *, should_stop=None):
        try:
            if name in ('memory_catalog', 'memory_read', 'memory_history'):
                return getattr(self.lookup, name.removeprefix('memory_'))(args, self.max_result_bytes)
            if name == 'memory_timeline':
                return self.lookup.timeline(args, self.events)
            if name == 'hold':
                return self._hold(args)
            if name == 'breath_search':
                return self._search(args)
            if name == 'trace':
                return self._trace(args, approval, should_stop=should_stop)
            return 'This tool is not authorized for the current role. Choose an available tool; permissions cannot be bypassed.', '被拒绝', self.preview_summary(name, args)
        except ProjectionLocked as exc:
            return str(exc), '被拒绝', self.preview_summary(name, args)
        except UnconfirmedWrite as exc:
            return str(exc), '出错', self.preview_summary(name, args)
        except Exception:
            return 'The memory tool failed. Check the current memory state before retrying.', '出错', self.preview_summary(name, args)

    def _visible_id(self, memory_id):
        if not isinstance(memory_id, str) or not memory_id:
            return False
        return self.memory._brain_read(lambda r: recall_visible(r.memory(memory_id)), default=False)

    def panel_versions(self, memory_id, *, compare=False):
        def read(reader):
            reader.connection.execute('BEGIN')
            card = reader.memory(memory_id)
            if recall_visible(card):
                event = memory_story(reader.connection, memory_id)
                return reader.versions(memory_id), (event[1] if event else None), card['body']

        snapshot = self.memory._brain_read(read)
        if snapshot is None:
            return None
        versions, story, current = snapshot
        current = story or current
        out = []
        for index, row in enumerate(r for r in reversed(versions) if isinstance(r['old_content'], str)):
            meta, body = parse_frontmatter(row['old_content'])
            out.append({'index': index, 'time': row.get('time', ''), 'reason': row.get('operation_reason') or '',
                        'title': meta.get('title') or meta.get('name') or '', 'body': body,
                        'restorable': not story or 'story' in row['fields']})
        if compare:
            from veil.brain.brain_growth import compute_line_diff
            for row in out:
                row['diff'] = compute_line_diff(row['body'], current)
        return list(reversed(out))

    def panel_restore_version(self, memory_id, index, *, expected_sha256=''):
        chosen = next((r for r in self.panel_versions(memory_id) or [] if r['index'] == index), None)
        if chosen is None or not chosen['body']:
            return False, '找不到这个旧版本。'
        if not chosen['restorable']:
            return False, '这个旧版本只剩检索摘要，不能用它覆盖完整记忆。'
        if len(chosen['body'].encode('utf-8')) > MERGED_MEMORY_LIMIT_BYTES:
            return False, '这个旧版本超过记忆库能保存的长度，没有恢复。'
        args = {'bucket_id': memory_id, 'content': chosen['body'],
                **({'title': chosen['title']} if chosen['title'] else {}),
                **({'expected_sha256': expected_sha256} if expected_sha256 else {}),
                'edit_reason': identity_text('{user_name} restored an earlier version on the memory page.', self.memory.cfg)}
        result, state, _ = self._trace(args, None, by_lan=True)
        return (True, '已恢复，恢复前的样子也留了一份。') if state == '成功' else (False, result)

    def panel_unarchive(self, memory_id):
        row = self.memory._brain_read(lambda r: r.memory(memory_id)) if isinstance(memory_id, str) else None
        if not row or row.get('bucket') != 'archive' or row.get('is_deleted') or row.get('is_tombstone'):
            return False, '找不到这条已归档的记忆。'
        try:
            self.memory.call('trace', {'bucket_id': memory_id, 'restore': True, '_panel_edit': True})
        except Exception:
            return False, '记忆服务这次没有恢复成功，记忆还在归档里。'
        if not self.memory.refresh_visibility(memory_id):
            return False, '记忆服务回答了，但这条还没回到记忆里；稍后刷新再看。'
        return True, '已恢复，它会重新被想起。'

    def panel_archive(self, memory_id):
        if not self._visible_id(memory_id):
            return False, '这条记忆不存在或已经删除。'
        result, state, _ = self._trace({
            'bucket_id': memory_id, 'archive': True,
            'edit_reason': identity_text('{user_name} archived this memory on the memory page.', self.memory.cfg),
        }, None, by_lan=True)
        return (True, '已移入归档，可随时恢复。') if state == '成功' else (False, result)

    def panel_lock(self, memory_id, locked):
        if not self._visible_id(memory_id):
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
                or any(not isinstance(v, str) or not v.strip() for v in fields.values())):
            return False, '没有可保存的修改。'
        limits = {'title': TITLE_LIMIT, 'content': CONTENT_LIMIT, 'why_remembered': WHY_LIMIT}
        if 'content' in fields and len(fields['content']) > CONTENT_LIMIT and self.memory._brain_read(lambda r: memory_story(r.connection, memory_id)):
            limits['content'] = MERGED_MEMORY_LIMIT_BYTES
        too_long = [k for k, v in fields.items() if (len(v.encode('utf-8')) if limits[k] == MERGED_MEMORY_LIMIT_BYTES else len(v)) > limits[k]]
        if too_long:
            names = {'title': '标题', 'content': '内容', 'why_remembered': '为什么记'}
            return False, '、'.join(names[k] for k in too_long) + '太长了，请删短一点再保存。'
        if not self._visible_id(memory_id):
            return False, '这条记忆不存在或已经删除。'
        args = {'bucket_id': memory_id, **fields,
                **({'expected_sha256': expected_sha256} if isinstance(expected_sha256, str) and expected_sha256 else {}),
                'edit_reason': identity_text('{user_name} edited this memory in the memory page.', self.memory.cfg)}
        result, state, _ = self._trace(args, None, by_lan=True)
        return state == '成功', ('已保存，旧版本已留档。' if state == '成功' else result)

    def panel_delete(self, memory_id):
        pending = lambda: self.memory._brain_read(lambda r: r.confirmed_delete_pending(memory_id), default=False)
        if not isinstance(memory_id, str) or (not pending() and not self._visible_id(memory_id)):
            return False, '这条记忆不存在或已经删除。'
        if self._delete(memory_id):
            return False, ('已确认删除，这条记忆不再参与召回；尚未擦除完，可以重试。' if pending() else '未确认删除，稍后可以重试。')
        return True, '已删除。'

    def _pinned_ids(self):
        with BrainRead(self.memory.brain_authority.db_path) as reader:
            return set(reader.pinned_ids())

    def _trace(self, args, approval, *, by_lan=False, should_stop=None):
        memory_id = args.get('bucket_id')
        summary = self.memory.title_for(memory_id) if isinstance(memory_id, str) else None
        banned = ('hard_delete', 'deletion_request_id', 'deletion_decision')
        if any(args.get(k) not in (None, False, '', [], {}) for k in banned):
            return 'This delete operation or argument combination is not available. Use the supported delete flow and its required confirmation.', '被拒绝', str(summary or 'trace')
        restore_requested = args.get('restore') in (1, True)
        if not summary or (self.memory.is_hidden(memory_id) and not (restore_requested and self.memory.is_archived(memory_id))):
            return 'The target memory does not exist, is archived, or is unavailable.', '被拒绝', str(memory_id or 'trace')
        delete = args.get('delete', False)
        if type(delete) is not bool:
            return 'delete must be a Boolean.', '被拒绝', summary
        if not by_lan:
            changes = [k for k, v in args.items() if k not in ('bucket_id', 'edit_reason', 'reinforce')
                       and not (v is None or v is False or v == '' or (type(v) is int and v == -1))]
            if changes and self.sidecar.locked(memory_id):
                return identity_text('{user_name} locked this memory on the memory page, so you cannot change or delete it. Save anything new as a separate memory with hold and link_to.', self.memory.cfg), '被拒绝', summary
            if isinstance(body := args.get('content'), str) and (too_long := self._too_long(body.strip())):
                return f'content would be {too_long[0]} characters; the most this model can write in one answer is about {too_long[1]}. Nothing was changed.', '被拒绝', summary
        edit_reason = args.get('edit_reason', '')
        if not isinstance(edit_reason, str) or len(edit_reason) > WHY_LIMIT:
            return f'edit_reason must be text within the {WHY_LIMIT}-character limit.', '被拒绝', summary
        reason = args.get('delete_reason', '')
        if delete and (not isinstance(reason, str) or not reason.strip() or len(reason) > WHY_LIMIT):
            return f'A delete request must include a reason within the {WHY_LIMIT}-character limit.', '被拒绝', summary
        if delete and self.autonomy_mode:
            return self._queue_delete(memory_id, summary, reason)
        if (old := self.memory.content_for(memory_id)) is None:
            return 'The target memory could not be read, so it was not changed.', '被拒绝', summary
        old_str, new_str = args.get('old_str'), args.get('new_str')
        if not by_lan and isinstance(old_str, str) and old_str and isinstance(new_str, str):
            if too_long := self._too_long(old.replace(old_str, new_str, 1).strip()):
                return f'After that replacement the memory would be {too_long[0]} characters; the most this model can write in one answer is about {too_long[1]}. Nothing was changed.', '被拒绝', summary
        pin = args.get('pinned')
        pin = pin.strip().casefold() in ('1', 'true', 'yes') if isinstance(pin, str) else (pin == 1.0 if isinstance(pin, float) else pin)
        if pin is True or (type(pin) is int and pin == 1):
            if self.autonomy_mode:
                return identity_text('Pinning is available only while chatting with {user_name}, not during autonomous activity.', self.memory.cfg), '被拒绝', summary
            already = self._pinned_ids()
            if memory_id not in already and not any(unicodedata.category(ch)[0] not in 'ZC' for ch in edit_reason):
                return 'Pinning needs edit_reason: say why this memory must always surface first.', '被拒绝', summary
            if memory_id not in already and len(already) >= PINNED_LIMIT:
                return f'{PINNED_LIMIT} memories are already pinned. Unpin one first (trace pinned=0 with importance 1-10) before pinning another.', '被拒绝', summary
        if delete:
            scope = {'op': 'memory_delete', 'memory_id': str(memory_id)}
            prompt = f"{self.memory.cfg.name} 想删除记忆 #{memory_id}：{summary}\n理由：{str(reason or '未提供')[:WHY_LIMIT]}。同意吗？y/N "
            try:
                approvals.authorize_now(approval, kind='action', summary=summary, scope=scope, prompt=prompt, should_stop=should_stop)
            except approvals.ApprovalDenied:
                return identity_text('{user_name} did not approve the deletion; the memory remains.', self.memory.cfg), '被拒绝', summary
            if callable(should_stop) and should_stop():
                return 'Stopped before deletion; the memory remains.', '被拒绝', summary
            if self._delete(memory_id):
                return 'Deletion was not confirmed. Check the memory state before retrying.', '出错', summary
            return identity_text('{user_name} approved; the memory and its saved old versions were erased.', self.memory.cfg), '成功', f'{summary}（已彻底删除）'
        replacement = args.get('content')
        patch = isinstance(old_str, str) and bool(old_str) and isinstance(new_str, str)
        body_edit = (patch and old_str != new_str) or (not patch and isinstance(replacement, str) and bool(replacement.strip()) and replacement.strip() != old.strip())
        if not by_lan and self.events is not None and body_edit and (event_id := self.events.event_for_memory(memory_id)):
            return self._trace_event_story(memory_id, event_id, args, summary, edit_reason, patch, should_stop)
        expected_sha = args.get('expected_sha256') if isinstance(args.get('expected_sha256'), str) else ''
        try:
            safe_args = {
                **{k: v for k, v in args.items() if not k.startswith('_') and k not in (*banned, 'edit_reason', 'delete', 'expected_sha256')},
                'delete': False, '_panel_edit': by_lan, 'edit_reason': edit_reason, 'archive_raw': True,
                **({'_panel_summary_chars': self.events.settings.get('summary_chars', 0)} if by_lan and self.events is not None else {}),
                **({'expected_sha256': expected_sha} if expected_sha else {}),
            }
            edited = not by_lan and any(args.get(k) not in (None, '') for k in ('content', 'title', 'old_str', 'new_str'))
            result = self.memory.call('trace', safe_args, via='edit' if edited else None)
        except WriteConflict:
            return '这段记忆在你编辑期间已被更新，请刷新核对后再保存（你的草稿仍保留）。', '冲突', summary
        except (AmbiguousMemoryPassage, ProjectionLocked) as exc:
            return str(exc), '被拒绝', summary
        except UnconfirmedWrite as exc:
            return str(exc), '出错', summary
        except Exception as exc:
            return ('The memory update failed; nothing was written.' if getattr(exc, 'not_sent', False)
                    else 'The memory update was not confirmed. Check this memory before retrying.'), '出错', summary
        self.memory.refresh_visibility(memory_id)
        version_note = ' Complete memory before the change (including metadata) has been saved.' if isinstance(result, EditedMemoryBody) else ''
        feedback = (f'{result}{version_note}\nReason for this operation: {edit_reason.strip() or "not provided"}. '
                    'The content field and meaning_append/meaning_replace metadata are separate fields.')
        bounded = bound_memory_result(feedback, self.max_result_bytes)
        if isinstance(result, EditedMemoryBody) and not any(safe_args.get(k) for k in ('merge_into', 'archive', 'restore')):
            bounded = MemoryToolResult(bounded, memory_id, edited=True)
        return bounded, '成功', summary + ('（旧版本已留档）' if version_note else '')

    def _trace_event_story(self, memory_id, event_id, args, summary, why, patch, should_stop):
        event = self.events._event(event_id) or {}
        story = event.get('story') or ''
        if is_retired(event) or not story:
            return 'There is no current experience story to revise.', '被拒绝', summary
        if any(n in args and args[n] is not None and (args[n] not in (False, '') or n == 'pinned')
               for n in ('pinned', 'importance', 'why_remembered', 'archive', 'restore', 'merge_into')):
            return 'Change story text and memory metadata separately; nothing was changed.', '被拒绝', summary
        seen_body = self.memory.content_for(memory_id)
        if patch and (seen_body or '').split() not in (story.split(), self.events.projection(story).split()):
            return f'The current memory already differs from this story. Compare memory_read with memory_timeline {event_id} before revising; nothing was changed.', '被拒绝', summary
        if patch:
            before, full = ' '.join(args['old_str'].split()), ' '.join(story.split())
            if (start := full.find(before)) < 0 or start != full.rfind(before):
                return f'The passage must appear exactly once in the full story. Read memory_timeline with event_id {event_id}, then retry; nothing was changed.', '被拒绝', summary
            text = full.replace(before, args['new_str'], 1)
        else:
            if story.split() != (seen_body or '').split():
                return f'This memory is a view of a longer or different story. Read memory_timeline with event_id {event_id}, then use hold with target_id {memory_id} to rewrite the whole story. Nothing was changed.', '被拒绝', summary
            header, body = parse_frontmatter(args['content'])
            text = body if header.get('id') == memory_id else args['content']
        if callable(should_stop) and should_stop():
            return 'Stopped before revision; nothing was changed.', '被拒绝', summary
        if self.events.revise(event_id, text, args.get('title'), seen=seen_body, why=why or 'trace', seen_story=story, archive_raw=True) != 'revised':
            return 'The story could not be revised (changed, locked, or invalid); nothing was changed.', '被拒绝', summary
        return MemoryToolResult('Experience story and its memory view revised together; old version saved.', memory_id, edited=True), '成功', summary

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
            if grant.reason in ('stopped', 'cancelled') or (callable(should_stop) and should_stop()):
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

    def _cache_search_result(self, key, body):
        self.search_results.pop(key, None)
        self.search_results[key] = body
        while len(self.search_results) > self.SEARCH_RESULTS_LIMIT:
            self.search_results.pop(next(iter(self.search_results)))

    def _editable(self, memory_id):
        shown = memory_id in self.search_results or memory_id in getattr(self.memory, 'surfaced_ids', {})
        if not shown or not self.memory.refresh_visibility(memory_id):
            return False
        if memory_id in self.search_results:
            return True
        if (text := self.memory.content_for(memory_id)) is None:
            return False
        self._cache_search_result(memory_id, text)
        return True

    def _related(self, title, content, exclude=()):
        try:
            hits = self.memory.search(f'{title}\n{content}'[:1000], limit=3 + SEARCH_SPARE_HITS, rows=True)
            visible = self.memory.context_visible([(h['id'], '') for h in hits])[:3]
        except Exception:
            return []
        found = []
        for key, _ in visible:
            if key in exclude or (body := self.memory.content_for(key)) is None or not self.memory.refresh_visibility(key):
                continue
            self._cache_search_result(key, body)
            found.append((key, body))
        self.memory.mark_surfaced([k for k, _ in found])
        return found

    def _locked_refusal(self, memory_ids):
        with BrainRead(self.sidecar.db) as reader:
            locked = [r[0] for r in reader.connection.execute(
                'SELECT value FROM json_each(?) JOIN sidecar_state ON memory_id=value WHERE locked=1 ORDER BY key',
                (json.dumps(memory_ids),))]
        return (identity_text('{user_name} locked ', self.memory.cfg) + ', '.join(locked)
                + ' on the memory page, so you cannot change, merge or archive it. Save what is new as a separate memory with link_to instead.') if locked else None

    @staticmethod
    def _event_note(saved):
        return ((' Story revision pending.' if saved.get('story_pending') else '')
                + (' The text is saved, but its search index is pending and will be retried.' if saved.get('index_pending') else ''))

    def _hold(self, args):
        summary = self.preview_summary('hold', args)
        content, title, target_id, link_to, why = args.get('content'), args.get('title'), args.get('target_id'), args.get('link_to'), args.get('why_remembered', '')
        if not isinstance(content, str) or not content.strip() or not isinstance(why, str) or (target_id is None and (not isinstance(title, str) or not title.strip())):
            return 'To create a memory, provide content and title. To update one, provide content.', '被拒绝', summary
        if target_id is None and args.get('merge_ids'):
            return 'Retrieved memories can be merged only when target_id is explicitly specified.', '被拒绝', summary
        if target_id is not None and link_to is not None:
            return 'Use target_id to rewrite the same event, or link_to for a new memory that continues one; not both.', '被拒绝', summary
        if too_long := self._too_long(content.strip()):
            return f'The memory is {too_long[0]} characters; the most this model can write in one answer is about {too_long[1]}. Save it as a shorter whole memory, or split it into stages with link_to. Nothing was saved.', '被拒绝', summary
        if len(why) > WHY_LIMIT or (isinstance(title, str) and len(title) > TITLE_LIMIT):
            return 'The title or why_remembered is too long. Shorten it and save again.', '被拒绝', summary
        importance, pinned = args.get('importance'), args.get('pinned')
        if (importance is not None or pinned is not None) and target_id is not None:
            return 'importance and pinned apply only to a new memory. Change an existing one with trace.', '被拒绝', summary
        if target_id is None:
            if importance is not None and (type(importance) is not int or not 1 <= importance <= 10):
                return 'importance must be a whole number from 1 to 10.', '被拒绝', summary
            if pinned is not None and type(pinned) is not bool:
                return 'pinned must be true or false.', '被拒绝', summary
            if pinned:
                if self.autonomy_mode:
                    return identity_text('Pinning is available only while chatting with {user_name}, not during autonomous activity.', self.memory.cfg), '被拒绝', summary
                if importance is not None:
                    return 'A pinned memory always has importance 10; do not pass importance with pinned.', '被拒绝', summary
                if not why.strip():
                    return 'A pinned memory needs why_remembered: say why it must always surface first.', '被拒绝', summary
                if len(self._pinned_ids()) >= PINNED_LIMIT:
                    return f'{PINNED_LIMIT} memories are already pinned. Unpin one with trace first, or save this one without pinned.', '被拒绝', summary
        if target_id is not None:
            return self._rewrite(args, summary)
        interpretation = ' '.join(str(args.get('interpretation') or '').split())[:300]
        if self.events is not None and link_to is not None and (event_id := self.events.event_for_memory(link_to)):
            if not self._editable(link_to):
                return 'link_to must be a memory you were shown and can still see; nothing was saved.', '被拒绝', summary
            try:
                saved = self.events.record(content.strip(), title.strip(), why=why, event_id=event_id, interpretation=interpretation)
            except Exception:
                return 'The experience could not be updated; nothing was saved.', '出错', summary
            if saved.get('pending'):
                return 'Stage journaled, awaiting recovery. Do not save again.', '出错', summary
            return f'Added to experience {event_id}.{self._event_note(saved)}', '成功', summary
        if self.events is not None and link_to is None:
            try:
                saved = self.events.record(content.strip(), title.strip(), why=why, importance=importance, pinned=pinned, interpretation=interpretation)
            except Exception:
                return 'The event save failed before anything was written; nothing was saved.', '出错', summary
            if saved:
                if saved.get('pending'):
                    return 'The stage is saved but not yet committed; the program will finish it. Do not save it again.', '出错', summary
                if saved.get('locked'):
                    return identity_text('{user_name} locked this memory or it is archived, so its story was not rewritten; the stage is saved.', self.memory.cfg), '成功', summary
                if not saved.get('changed'):
                    return 'The stage is saved; the story projection will be retried later.', '出错', summary
                head = 'Continued the same experience' if saved.get('updated') else 'New experience'
                return f"{head}: 《{saved['title']}》 (event {saved['event_id']}). Later parts of the same thing update this one; use memory_timeline to read it from the start.{self._event_note(saved)}", '成功', f'故事：{summary}'
        if link_to is not None and (not isinstance(link_to, str) or not self._editable(link_to)):
            return 'link_to must be a memory you were shown: an automatic recall, a breath_search result or one the program offered. Search again and use its ID.', '被拒绝', summary
        related = self._related(title.strip(), content.strip()) if link_to is None else []
        hold_args = {k: v for k, v in dict(content=content.strip(), title=title.strip(), why_remembered=why.strip(),
                                           meaning=interpretation, pinned=pinned, importance=importance, link_to=link_to).items() if v}
        memory_id = self.memory.created_id(self.memory.call('hold', hold_args, via='hold'))
        linked = f'，接着「{self.memory.title_for(link_to) or link_to}」' if (memory_id and link_to is not None and link_to != memory_id) else ''
        related_hint = f" Related visible memories: {', '.join(k for k, _ in related)}; use target_id or link_to on a later save if they belong together." if related else ''
        return f'Memory saved. memory_id: {memory_id}' + (f' It continues {link_to}.' if linked else '') + related_hint, '成功', f'新建：{summary}{linked}'

    def _rewrite(self, args, summary):
        target_id, content, why, title = args.get('target_id'), args['content'].strip(), args.get('why_remembered', ''), args.get('title')
        if not isinstance(target_id, str) or not self._editable(target_id):
            return 'target_id must be a memory you were shown: an automatic recall or a breath_search result from this conversation. Search again and use its ID.', '被拒绝', summary
        previous = self.search_results[target_id]
        if not self.memory.visible([(target_id, previous)]):
            return 'This memory is archived or unavailable; no update was made.', '被拒绝', summary
        merge_ids = args.get('merge_ids', [])
        if not isinstance(merge_ids, list) or any(not isinstance(k, str) for k in merge_ids) or len(set(merge_ids)) != len(merge_ids):
            return 'merge_ids must be a list of distinct IDs of memories you were shown. Search again and use only those IDs.', '被拒绝', summary
        source_ids, sources = [k for k in merge_ids if k != target_id], {}
        for key in source_ids:
            if not self._editable(key):
                return 'Every merge_id must be a memory you were shown (automatic recall or breath_search in this conversation). Search again before retrying.', '被拒绝', summary
            sources[key] = self.search_results[key]
        if sources and not self.memory.visible(list(sources.items())):
            return 'A memory selected for merging is archived or unavailable; no update was made.', '被拒绝', summary
        if refusal := self._locked_refusal([target_id, *source_ids]):
            return refusal, '被拒绝', summary
        if self.events is not None and (event_id := self.events.event_for_memory(target_id)):
            return self._rewrite_event(event_id, args, summary, previous, sources)
        if content == previous.strip() and not source_ids and not (isinstance(title, str) and title.strip()) and self.memory.content_for(target_id) == previous:
            return 'This is already exactly what the memory says; nothing was written.', '成功', f'已存在：{summary}'
        trace_args = {
            'bucket_id': target_id, 'content': content, 'edit_reason': 'hold(target_id) 重写', 'archive_raw': True,
            '_seen_bodies': {target_id: previous, **sources},
            **({'title': title.strip()[:TITLE_LIMIT]} if isinstance(title, str) and title.strip() else {}),
            **({'why_remembered': why.strip()} if why.strip() else {}),
        }
        try:
            receipt = self.memory.call('trace', trace_args, via='rewrite')
        except WriteConflict as exc:
            self.search_results.clear()
            return f"{'The target' if exc.args == (target_id,) else 'A source memory'} changed after search. Nothing was updated; search again before retrying.", '出错', summary
        self.search_results[target_id] = content
        for sid in source_ids:
            self.search_results.pop(sid, None)
        result = (identity_text('The memory was rewritten; its previous version was archived and {user_name} can restore it.', self.memory.cfg)
                  if isinstance(receipt, EditedMemoryBody) else 'The requested changes were saved.')
        if source_ids:
            result += f' Archived as copies of it: {", ".join(source_ids)}.'
        return result, '成功', f'重写：{summary}（{target_id}）' + (f'；归档 {len(source_ids)} 条重复' if source_ids else '')

    def _rewrite_event(self, event_id, args, summary, seen, sources):
        target_id, title, content = args['target_id'], args.get('title'), args['content']
        for source_id in sources:
            src_ev = self.events.event_row_for_memory(source_id)
            if src_ev and src_ev['event_id'] != event_id and (is_retired(src_ev) or self.events._lan_edited(src_ev)):
                return identity_text('A memory selected for merging is closed, merged, or edited by {user_name}; nothing was updated.', self.memory.cfg), '被拒绝', summary
        reason = self.events.revise(event_id, content.strip(), title.strip() if isinstance(title, str) else '',
                                    seen=seen, why='hold(target_id)', merge_sources=sources or None)
        if reason != 'revised':
            if reason == 'conflict':
                self.search_results = {}
            msgs = {
                'closed': 'This experience is closed or merged; nothing was rewritten.',
                'empty': 'content must not be empty; nothing was rewritten.',
                'write_failed': 'Saving this revision failed; nothing was rewritten.',
                'conflict': 'The target changed after search, so it was not updated. Run breath_search again before retrying.',
            }
            return msgs.get(reason, identity_text('This experience was changed by {user_name} or is locked; nothing was rewritten.', self.memory.cfg)), '被拒绝', summary
        for sid in sources:
            self.search_results.pop(sid, None)
        if (refreshed := self.memory.content_for(target_id)) is not None:
            self.search_results[target_id] = refreshed
        return f'Experience story rewritten (event {event_id}).' + (f' Archived duplicates: {", ".join(sources)}.' if sources else ''), '成功', summary

    def _search(self, args):
        query = args.get('query')
        if not isinstance(query, str) or not query.strip():
            return 'The search query must be non-empty text.', '被拒绝', 'breath_search'
        try:
            start, end = date_bound(args.get('date_from'), upper=False), date_bound(args.get('date_to'), upper=True)
        except ValueError:
            return 'date_from and date_to must be dates written YYYY-MM-DD.', '被拒绝', 'breath_search'
        if start and end and start > end:
            return 'date_from cannot be later than date_to.', '被拒绝', 'breath_search'
        hits = self.memory.search(query.strip(), limit=3 + SEARCH_SPARE_HITS,
                                  date_from=args['date_from'].strip() if start else '',
                                  date_to=args['date_to'].strip() if end else '', rows=True)
        found = self.memory.context_visible([(h['id'], h) for h in hits])[:3]
        self.memory.mark_surfaced([k for k, _ in found])
        try:
            event_ids = self.events.event_map(k for k, _ in found) if self.events else {}
        except (OSError, SQLiteError, UserError) as exc:
            logging.getLogger(__name__).warning('memory search timeline links unavailable (%s)', type(exc).__name__)
            event_ids = {}
        rendered = []
        for key, body in found:
            title = self.memory.title_for(key) or '标题未登记'
            timeline = f' | memory_timeline event_id: {event_ids[key]}' if key in event_ids else ''
            if (exact := self.memory.content_for(key)) is not None:
                self._cache_search_result(key, exact)
                display, suffix = exact, ''
            else:
                display, suffix = f"{body['title']}\n{body['body']}".strip(), ' | exact local text unavailable; cannot update'
            rendered.append((f'[Memory ID: {key} | Title: {title}{timeline}{suffix}]', display))
        separator = '\n---\n'
        result = separator.join(f'{h}\n{d}' for h, d in rendered) if rendered else 'No relevant memories were found.'
        if rendered and len(result.encode('utf-8')) > self.max_result_bytes:
            marker = '\n[已截断]'
            remaining, picked = self.max_result_bytes - len(marker.encode('utf-8')), []
            for header, display in rendered:
                cost = len(header.encode('utf-8')) + 1 + (len(separator) if picked else 0)
                if cost <= remaining:
                    remaining -= cost
                    picked.append((header, display.encode('utf-8')))
            chunks = []
            for i, (header, body_bytes) in enumerate(picked):
                excerpt = body_bytes[:remaining // (len(picked) - i)].decode('utf-8', errors='ignore')
                remaining -= len(excerpt.encode('utf-8'))
                chunks.append(f'{header}\n{excerpt}')
            result = separator.join(chunks) + marker
        return result, '成功', query.strip()[:40]
