"""Native Brain memory tools exposed through the shared chat tool loop.

The model decides what is worth keeping; Brain SQLite stores memories, versions and events.
Deleting is not offered to the model: /delete stays with the user.
"""
import unicodedata
import logging
from sqlite3 import Error as SQLiteError
import uuid

from veil.core.agent_types import identity_text, UserError
from veil.tools import approvals
from veil.brain.storage.brain_authority import (
    AmbiguousMemoryPassage, EditedMemoryBody, ProjectionLocked, UnconfirmedWrite,
)
from veil.brain.storage.brain_writer import WriteConflict
from veil.brain.recall.brain_retrieval import SEARCH_SPARE_HITS
from veil.brain.event_story import is_retired
from veil.brain.memory_sidecar import Sidecar
from veil.brain.memory_lookup import MemoryLookup, bound_memory_result, date_bound
from veil.brain.storage.veil_brain import parse_frontmatter
from veil.brain.memory_tool_protocol import (
    HOLD, SEARCH, TRACE, PINNED_LIMIT, MEMORY_CATALOG, MEMORY_HISTORY, MEMORY_READ, MEMORY_TIMELINE, MemoryToolResult,
    NATIVE_TOOLS,
)

CONTENT_LIMIT, TITLE_LIMIT, WHY_LIMIT = 1500, 100, 500
MERGED_MEMORY_LIMIT_BYTES = 48 * 1024

DESCRIPTION = ('Memory tools are separate from file access. Use hold to save lasting experience and '
               'breath_search to find a known memory; use trace for edits and the catalog/timeline tools '
               'for library status. Archived or deleted memories are withheld by the program. ')


class NativeMemoryTools:
    def __init__(self, memory, max_result_bytes=8192, model=None):
        self.memory, self.max_result_bytes = memory, max_result_bytes
        self.lookup = MemoryLookup(memory)
        self.model = model if callable(model) else None
        self.search_results = {}
        self.description = DESCRIPTION
        self.autonomy_mode = False
        self.events = memory.event_memory(self.model)
        self.sidecar = (self.events.sidecar if self.events is not None else
                        Sidecar(memory.store, memory.cfg.id, memory.budget.clock))
        if self.events is not None:
            # Startup recovery: finish a stage/event write interrupted last run even when the chat-tidy
            # feature is not configured at all. Lock checks must already be bound.
            try:
                self.events.dream_pass('startup')
            except Exception as exc:
                logging.getLogger(__name__).warning('startup event recovery failed (%s)', type(exc).__name__)
        self.tools = [HOLD, SEARCH, TRACE, MEMORY_HISTORY, MEMORY_CATALOG, MEMORY_READ,
                      *([MEMORY_TIMELINE] if self.events is not None else [])]

    def _memory_limit(self):
        """Ticket 421: a long memory is allowed; the ceiling is the real budget of a tool turn."""
        try:
            model_tokens = int(getattr(self.memory.cfg, 'max_output_tokens', 0) or 0)
        except (TypeError, ValueError):
            model_tokens = 0
        try:
            tool_tokens = int((getattr(self.memory.cfg, 'tools', None) or {}).get(
                'max_output_tokens', 0) or 0)
        except (TypeError, ValueError):
            tool_tokens = 0
        tokens = max(model_tokens, tool_tokens)
        return tokens * 4 if tokens > 0 else 0

    def _too_long(self, text):
        limit = self._memory_limit()
        return (len(text), limit) if limit and len(text) > limit else None

    def handles(self, name):
        return name in NATIVE_TOOLS

    def preview_summary(self, name, args):
        title = args.get('title') if isinstance(args, dict) else None
        target_id = args.get('target_id') if isinstance(args, dict) else None
        if isinstance(target_id, str):
            return self.memory.title_for(target_id) or target_id
        return str(title)[:40] if isinstance(title, str) and title else name

    def invoke(self, name, args, approval=None, *, should_stop=None):
        try:
            readers = {'memory_catalog': self.lookup.catalog, 'memory_read': self.lookup.read,
                       'memory_history': self.lookup.history}
            if name in readers:
                return readers[name](args, self.max_result_bytes)
            if name == 'memory_timeline':
                return self.lookup.timeline(args, self.events)
            if name == 'hold':
                return self._hold(args)
            if name == 'breath_search':
                return self._search(args)
            if name == 'trace': return self._trace(args, approval, should_stop=should_stop)
            return ('This tool is not authorized for the current role. Choose an available tool; '
                    'permissions cannot be bypassed.'), '被拒绝', self.preview_summary(name, args)
        except ProjectionLocked as exc:
            return str(exc), '被拒绝', self.preview_summary(name, args)
        except UnconfirmedWrite as exc:
            return str(exc), '出错', self.preview_summary(name, args)
        except Exception:
            return 'The memory tool failed. Check the current memory state before retrying.', '出错', self.preview_summary(name, args)

    def _visible_id(self, memory_id):
        """Existence by ID, never by a bounded list; same bucket/delete rules as the page."""
        if not isinstance(memory_id, str) or not memory_id:
            return False
        try:
            from veil.brain.storage.brain_read import BrainRead, recall_visible
            with BrainRead(self.memory.brain_authority.db_path) as reader:
                return recall_visible(reader.memory(memory_id))
        except Exception:
            return False

    def panel_versions(self, memory_id, *, compare=False):
        """Earlier versions of one memory, newest first, as plain text Lan can read and restore."""
        from veil.brain.storage.brain_read import memory_story, recall_visible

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
        for index, row in enumerate(row for row in reversed(versions) if isinstance(row['old_content'], str)):
            meta, body = parse_frontmatter(row['old_content'])
            restorable = not story or 'story' in row['fields']
            out.append({'index': index, 'time': row.get('time', ''), 'reason': row.get('operation_reason') or '',
                        'title': meta.get('title') or meta.get('name') or '', 'body': body, 'restorable': restorable})
        if compare:
            from veil.brain.brain_growth import compute_line_diff
            for row in out:
                row['diff'] = compute_line_diff(row['body'], current)
        return list(reversed(out))

    def panel_restore_version(self, memory_id, index, *, expected_sha256=''):
        versions = self.panel_versions(memory_id)
        chosen = next((row for row in versions or [] if row['index'] == index), None)
        if chosen is None or not chosen['body']:
            return False, '找不到这个旧版本。'
        if not chosen['restorable']:
            return False, '这个旧版本只剩检索摘要，不能用它覆盖完整记忆。'
        fields = {'content': chosen['body']}
        if chosen['title']:
            fields['title'] = chosen['title']
        # Restoring puts back exactly what was there; only the per-memory byte limit stops a restore.
        if len(chosen['body'].encode('utf-8')) > MERGED_MEMORY_LIMIT_BYTES:
            return False, '这个旧版本超过记忆库能保存的长度，没有恢复。'
        args = {'bucket_id': memory_id, **fields, 'edit_reason': identity_text('{user_name} restored an earlier version on the memory page.', self.memory.cfg)}
        if expected_sha256:
            args['expected_sha256'] = expected_sha256
        result, state, _ = self._trace(args, None, by_lan=True)
        if state != '成功':
            return False, result
        note = '已恢复，恢复前的样子也留了一份。'
        return True, note

    def panel_unarchive(self, memory_id):
        row = self.memory._brain_read(lambda reader: reader.memory(memory_id)) if isinstance(memory_id, str) else None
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
        """Move a memory into the archive through the same reversible trace path Lan uses."""
        if not self._visible_id(memory_id):
            return False, '这条记忆不存在或已经删除。'
        args = {'bucket_id': memory_id, 'archive': True,
                'edit_reason': identity_text('{user_name} archived this memory on the memory page.', self.memory.cfg)}
        result, state, _ = self._trace(args, None, by_lan=True)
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
        """Lan's edit from the memory page; uses the same archived trace path as Peter's edits.

        ``expected_sha256`` is checked inside the Brain write transaction, not just before it.
        """
        fields = {key: value for key, value in changes.items() if key in ('title', 'content', 'why_remembered')}
        if (not isinstance(memory_id, str) or not fields or len(fields) != len(changes)
                or any(not isinstance(value, str) or not value.strip() for value in fields.values())):
            return False, '没有可保存的修改。'
        limits = {'title': TITLE_LIMIT, 'content': CONTENT_LIMIT, 'why_remembered': WHY_LIMIT}
        if 'content' in fields and len(fields['content']) > CONTENT_LIMIT:
            from veil.brain.storage.brain_read import memory_story
            if self.memory._brain_read(lambda r: memory_story(r.connection, memory_id)):
                limits['content'] = MERGED_MEMORY_LIMIT_BYTES
        too_long = [key for key, value in fields.items()
                    if (len(value.encode('utf-8')) if limits[key] == MERGED_MEMORY_LIMIT_BYTES
                        else len(value)) > limits[key]]
        if too_long:
            names = {'title': '标题', 'content': '内容', 'why_remembered': '为什么记'}
            return False, '、'.join(names[key] for key in too_long) + '太长了，请删短一点再保存。'
        if not self._visible_id(memory_id):
            return False, '这条记忆不存在或已经删除。'
        args = {'bucket_id': memory_id, **fields, 'edit_reason': identity_text('{user_name} edited this memory in the memory page.', self.memory.cfg)}
        if isinstance(expected_sha256, str) and expected_sha256:
            args['expected_sha256'] = expected_sha256
        result, state, _ = self._trace(args, None, by_lan=True)
        return state == '成功', '已保存，旧版本已留档。' if state == '成功' else result

    def panel_delete(self, memory_id):
        """Lan's delete from the memory page; same erase as /delete 编号 确认."""
        def pending():
            return self.memory._brain_read(lambda reader: reader.confirmed_delete_pending(memory_id), default=False)
        if not isinstance(memory_id, str) or (not pending() and not self._visible_id(memory_id)):
            return False, '这条记忆不存在或已经删除。'
        if self._delete(memory_id):
            if pending():
                return False, '已确认删除，这条记忆不再参与召回；尚未擦除完，可以重试。'
            return False, '未确认删除，稍后可以重试。'
        return True, '已删除。'

    def _pinned_ids(self):
        from veil.brain.storage.brain_read import BrainRead
        with BrainRead(self.memory.brain_authority.db_path) as reader:
            return set(reader.pinned_ids())

    def _trace(self, args, approval, *, by_lan=False, should_stop=None):
        memory_id = args.get('bucket_id')
        summary = self.memory.title_for(memory_id) if isinstance(memory_id, str) else None
        banned = ('hard_delete', 'deletion_request_id', 'deletion_decision')
        if any(args.get(key) not in (None, False, '', [], {}) for key in banned):
            return 'This delete operation or argument combination is not available. Use the supported delete flow and its required confirmation.', '被拒绝', str(summary or 'trace')
        restore_requested = args.get('restore') in (1, True)
        if not summary:
            return 'The target memory does not exist, is archived, or is unavailable.', '被拒绝', str(memory_id or 'trace')
        if self.memory.is_hidden(memory_id):
            # P3-3: trace archive=True is reversible by trace restore=True. Tombstoned,
            # deleted or missing memories still cannot be restored through this path.
            if not (restore_requested and self.memory.is_archived(memory_id)):
                return 'The target memory does not exist, is archived, or is unavailable.', '被拒绝', str(memory_id or 'trace')
        delete = args.get('delete', False)
        if type(delete) is not bool:
            return 'delete must be a Boolean.', '被拒绝', summary
        if not by_lan:
            # Ticket 363: a memory Lan locked stays exactly as she left it; reading and reinforcing still work.
            changes = [key for key, value in args.items()
                       if key not in ('bucket_id', 'edit_reason', 'reinforce')
                       and not (value is None or value is False or value == '' or (type(value) is int and value == -1))]
            if changes and self.sidecar.locked(memory_id):
                return (identity_text('{user_name} locked this memory on the memory page, so you cannot change or delete it. '
                        'Save anything new as a separate memory with hold and link_to.', self.memory.cfg)), '被拒绝', summary
            body = args.get('content')
            too_long = self._too_long(body.strip()) if isinstance(body, str) else None
            if too_long:
                return (f'content would be {too_long[0]} characters; the most this model can write in one answer '
                        f'is about {too_long[1]}. Nothing was changed.'), '被拒绝', summary
        edit_reason = args.get('edit_reason', '')
        if not isinstance(edit_reason, str) or len(edit_reason) > WHY_LIMIT:
            return f'edit_reason must be text within the {WHY_LIMIT}-character limit.', '被拒绝', summary
        reason = args.get('delete_reason', '')
        if delete and (not isinstance(reason, str) or not reason.strip() or len(reason) > WHY_LIMIT):
            return f'A delete request must include a reason within the {WHY_LIMIT}-character limit.', '被拒绝', summary
        if delete and self.autonomy_mode:
            return self._queue_delete(memory_id, summary, reason)
        old = self.memory.content_for(memory_id)
        if old is None:
            return 'The target memory could not be read, so it was not changed.', '被拒绝', summary
        old_str, new_str = args.get('old_str'), args.get('new_str')
        if not by_lan and isinstance(old_str, str) and old_str and isinstance(new_str, str):
            body = old.replace(old_str, new_str, 1).strip()
            too_long = self._too_long(body)
            if too_long:
                return (f'After that replacement the memory would be {too_long[0]} characters; the most this '
                        f'model can write in one answer is about {too_long[1]}. Nothing was changed.'), '被拒绝', summary
        pin = args.get('pinned')
        if isinstance(pin, str):
            pin = pin.strip().casefold() in ('1', 'true', 'yes')
        elif isinstance(pin, float):
            pin = pin == 1.0
        if pin is True or (type(pin) is int and pin == 1):
            if self.autonomy_mode:
                return identity_text('Pinning is available only while chatting with {user_name}, not during autonomous activity.', self.memory.cfg), '被拒绝', summary
            already = self._pinned_ids()
            if memory_id not in already and not any(unicodedata.category(ch)[0] not in 'ZC' for ch in edit_reason):
                return ('Pinning needs edit_reason: say why this memory must always surface first.'), '被拒绝', summary
            if memory_id not in already and len(already) >= PINNED_LIMIT:
                return (f'{PINNED_LIMIT} memories are already pinned. Unpin one first '
                        '(trace pinned=0 with importance 1-10) before pinning another.'), '被拒绝', summary
        if delete:
            delete_scope = {'op': 'memory_delete', 'memory_id': str(memory_id)}
            prompt = f"{self.memory.cfg.name} 想删除记忆 #{memory_id}：{summary}\n理由：{str(args.get('delete_reason') or '未提供')[:WHY_LIMIT]}。同意吗？y/N "
            try: approvals.authorize_now(approval, kind='action', summary=summary, scope=delete_scope, prompt=prompt, should_stop=should_stop)
            except approvals.ApprovalDenied: return identity_text('{user_name} did not approve the deletion; the memory remains.', self.memory.cfg), '被拒绝', summary
            if callable(should_stop) and should_stop():
                return 'Stopped before deletion; the memory remains.', '被拒绝', summary
            failure = self._delete(memory_id)
            if failure:
                return 'Deletion was not confirmed. Check the memory state before retrying.', '出错', summary
            return identity_text('{user_name} approved; the memory and its saved old versions were erased.', self.memory.cfg), '成功', f'{summary}（已彻底删除）'
        replacement = args.get('content')
        patch = isinstance(old_str, str) and bool(old_str) and isinstance(new_str, str)
        body_edit = patch and old_str != new_str or (
            not patch and isinstance(replacement, str) and replacement.strip()
            and replacement.strip() != old.strip())
        if not by_lan and self.events is not None and body_edit:
            event_id = self.events.event_for_memory(memory_id)
            if event_id:
                return self._trace_event_story(memory_id, event_id, args, summary, edit_reason, patch, should_stop)
        expected_sha = args.get('expected_sha256') if isinstance(args.get('expected_sha256'), str) else ''
        try:
            safe_args = {key: value for key, value in args.items()
                         if not key.startswith('_') and key not in (*banned, 'edit_reason', 'delete', 'expected_sha256')}
            safe_args['delete'] = False
            safe_args['_panel_edit'] = by_lan
            if by_lan and self.events is not None:
                safe_args['_panel_summary_chars'] = self.events.settings.get('summary_chars', 0)
            # BrainWriter archives the old version inside the same write transaction. Keep the
            # exact raw Markdown (title included) so Brain's restore_version can restore the title too.
            safe_args['edit_reason'] = edit_reason
            safe_args['archive_raw'] = True
            if expected_sha:
                safe_args['expected_sha256'] = expected_sha
            result = self.memory.call('trace', safe_args)
        except WriteConflict:
            return ('这段记忆在你编辑期间已被更新，请刷新核对后再保存（你的草稿仍保留）。',
                    '冲突', summary)
        except (AmbiguousMemoryPassage, ProjectionLocked) as exc:
            return str(exc), '被拒绝', summary
        except UnconfirmedWrite as exc:
            return str(exc), '出错', summary
        except Exception as exc:
            if getattr(exc, 'not_sent', False):
                return 'The memory update failed; nothing was written.', '出错', summary
            return 'The memory update was not confirmed. Check this memory before retrying.', '出错', summary
        self.memory.refresh_visibility(memory_id)
        try:
            if not by_lan and any(args.get(key) not in (None, '') for key in ('content', 'title', 'old_str', 'new_str')):
                self.sidecar.peter_changed(memory_id)
        except Exception as exc:
            logging.getLogger(__name__).warning('memory edit metadata failed (%s)', type(exc).__name__)
        version_note = (' Complete memory before the change (including metadata) has been saved.'
                        if isinstance(result, EditedMemoryBody) else '')
        feedback = (f'{result}{version_note}\nReason for this operation: {edit_reason.strip() or "not provided"}. '
                    'The content field and meaning_append/meaning_replace metadata are separate fields.')
        if (isinstance(result, EditedMemoryBody)
                and not any(safe_args.get(key) for key in ('merge_into', 'archive', 'restore'))):
            feedback = MemoryToolResult(bound_memory_result(feedback, self.max_result_bytes), memory_id, edited=True)
        else:
            feedback = bound_memory_result(feedback, self.max_result_bytes)
        return feedback, '成功', summary + ('（旧版本已留档）' if version_note else '')

    def _trace_event_story(self, memory_id, event_id, args, summary, why, patch, should_stop):
        # A projected body can be a shortened view, never a substitute for the full story.
        event = self.events._event(event_id) or {}
        story = event.get('story') or ''
        if is_retired(event) or not story:
            return 'There is no current experience story to revise.', '被拒绝', summary
        if any(name in args and args[name] is not None and (args[name] not in (False, '') or name == 'pinned')
               for name in ('pinned', 'importance', 'why_remembered', 'archive', 'restore', 'merge_into')):
            return 'Change story text and memory metadata separately; nothing was changed.', '被拒绝', summary
        seen_body = self.memory.content_for(memory_id)
        if patch and (seen_body or '').split() not in (story.split(), self.events.projection(story).split()):
            return (f'The current memory already differs from this story. Compare memory_read with '
                    f'memory_timeline {event_id} before revising; nothing was changed.', '被拒绝', summary)
        if patch:
            before, full = ' '.join(args['old_str'].split()), ' '.join(story.split())
            if (start := full.find(before)) < 0 or start != full.rfind(before):
                return (f'The passage must appear exactly once in the full story. Read memory_timeline '
                        f'with event_id {event_id}, then retry; nothing was changed.', '被拒绝', summary)
            text = full.replace(before, args['new_str'], 1)
        else:
            if story.split() != (seen_body or '').split():
                return (f'This memory is a view of a longer or different story. Read memory_timeline '
                        f'with event_id {event_id}, then use hold with target_id {memory_id} to rewrite '
                        'the whole story. Nothing was changed.', '被拒绝', summary)
            text = args['content']
            # memory_read returns raw Markdown; its storage header is not story prose.
            header, body = parse_frontmatter(text)
            if header.get('id') == memory_id:
                text = body
        if callable(should_stop) and should_stop():
            return 'Stopped before revision; nothing was changed.', '被拒绝', summary
        if self.events.revise(event_id, text, args.get('title'), seen=seen_body,
                              why=why or 'trace', seen_story=story, archive_raw=True) != 'revised':
            return 'The story could not be revised (changed, locked, or invalid); nothing was changed.', '被拒绝', summary
        reply = MemoryToolResult('Experience story and its memory view revised together; old version saved.',
                                 memory_id, edited=True)
        return reply, '成功', summary

    def _save_delete_request(self, row):
        from contextlib import closing

        from veil.brain.storage.brain_lock import write_lock
        from veil.brain.storage.brain_writer import connect_write, save_delete_request

        with write_lock(self.memory.store, self.memory.cfg.id):
            with closing(connect_write(self.memory.brain_authority.db_path)) as connection:
                save_delete_request(connection, row)

    def _queue_delete(self, memory_id, summary, reason):
        request_id = uuid.uuid4().hex
        request = {'request_id': request_id, 'memory_id': memory_id, 'title': summary,
                   'reason': reason.strip(), 'status': 'pending'}
        try:
            # P3-1: the pending marker is the request row itself; Brain no longer has free tags.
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
        rows = self.memory._brain_read(lambda reader: reader.pending_delete_requests(), default=[])
        notes = []
        for row in rows:
            if callable(should_stop) and should_stop():
                break
            if row.get('status') != 'pending':
                continue
            memory_id, title = row.get('memory_id'), row.get('title')
            if not isinstance(memory_id, str):
                self._save_delete_request({**row, 'status': 'rejected',
                                                'decision_reason': '请求记录无效'})
                continue
            if self.memory.deleted_for(memory_id):
                note = f'记忆 #{memory_id}「{title}」已在记忆面板处理；没有重复删除。'
                self._save_delete_request({**row, 'status': 'approved_external'})
                self.memory.messages.put(note)
                notes.append(f'Memory {memory_id} ({title}) was already handled in the memory panel; '
                             'no duplicate deletion was performed.')
                continue
            if self.memory.is_archived(memory_id):
                # Archived/tombstoned targets cannot be approved for deletion. A request's own
                # pending flag must not count as hidden here, or every autonomous request would
                # be silently rejected before Lan can approve it.
                self._save_delete_request({**row, 'status': 'rejected',
                                                'decision_reason': '目标记忆已归档'})
                continue
            prompt = f"{self.memory.cfg.name} 的自主删除申请：记忆 #{memory_id}「{title}」\n理由：{row.get('reason') or '未提供'}。同意删除吗？y/N "
            del_scope = {'op': 'memory_pending_delete', 'request_id': str(row.get('request_id') or ''), 'memory_id': str(memory_id)}
            grant = approvals.ask_now(approval, kind='action', summary=str(title or memory_id), scope=del_scope, prompt=prompt, should_stop=should_stop)
            if grant.reason in ('stopped', 'cancelled') or (callable(should_stop) and should_stop()):
                break
            accepted = grant.status == approvals.STATUS_APPROVED
            if accepted:
                try: approvals.consume(grant, expected_kind='action', expected_scope=del_scope, should_stop=should_stop)
                except approvals.ApprovalDenied: continue
                if callable(should_stop) and should_stop():
                    break
                failure = self._delete(memory_id)
                if failure:
                    self.memory.messages.put(f'Deletion request #{memory_id} was not completed; check its state before retrying.')
                    continue
                status = 'approved'
                note = (f'已同意并删除自主申请的记忆 #{memory_id}「{title}」。'
                        f' {self.memory.cfg.name} 的理由：{row.get("reason") or "未提供"}')
            else:
                status = 'rejected'
                note = (f'未同意删除记忆 #{memory_id}「{title}」；申请已关闭。'
                        f' {self.memory.cfg.name} 的理由：{row.get("reason") or "未提供"}')
            self._save_delete_request({**row, 'status': status,
                                       **({'reason': '', 'title': ''} if accepted else {})})
            self.memory.messages.put(note)
            outcome = 'was approved and deleted' if accepted else 'was not approved; its pending marker was removed'
            notes.append(f'The pending deletion request for memory {memory_id} ({title}) {outcome}. '
                         f'Request reason: {row.get("reason") or "not provided"}.')
        return notes

    def _delete(self, memory_id):
        try:
            self.memory.erase(memory_id)
        except Exception:
            return 'The deletion was not confirmed. Check its state before retrying with /delete.'
        return None

    SEARCH_RESULTS_LIMIT = 20

    def _editable(self, memory_id):
        """A memory may be extended only if Peter was shown it: his own search results, or an
        automatic recall (read fresh from disk now). Other IDs, archived or erased ones stay refused."""
        shown = memory_id in self.search_results or memory_id in getattr(self.memory, 'surfaced_ids', {})
        # Visibility is re-read from disk every time: a memory archived after it was shown stays refused.
        if not shown or not self.memory.refresh_visibility(memory_id):
            return False
        if memory_id in self.search_results:
            return True
        text = self.memory.content_for(memory_id)
        if text is None:
            return False
        self.search_results[memory_id] = text
        while len(self.search_results) > self.SEARCH_RESULTS_LIMIT:
            self.search_results.pop(next(iter(self.search_results)))
        return True

    def _related(self, title, content, exclude=()):
        """Visible memories the program finds for a new save, recorded as shown so Peter can pick one."""
        try:
            hits = self.memory.call('breath_search', {
                'query': f'{title}\n{content}'[:1000], 'max_results': 3 + SEARCH_SPARE_HITS}, search_rows=True)
            visible = self.memory.context_visible([(hit['id'], '') for hit in hits])[:3]
        except Exception:
            return []  # Not finding candidates must never block a save.
        found = []
        for key, _ in visible:
            body = self.memory.content_for(key)
            if key in exclude or body is None or not self.memory.refresh_visibility(key):
                continue
            self.search_results.pop(key, None)
            self.search_results[key] = body
            found.append((key, body))
        while len(self.search_results) > self.SEARCH_RESULTS_LIMIT:
            self.search_results.pop(next(iter(self.search_results)))
        self.memory.mark_surfaced([key for key, _ in found])
        return found

    def _locked_refusal(self, memory_ids):
        locked = [key for key in memory_ids if self.sidecar.locked(key)]
        if locked:
            return (identity_text('{user_name} locked ', self.memory.cfg) + ', '.join(locked) + ' on the memory page, so you cannot change, merge or '
                    'archive it. Save what is new as a separate memory with link_to instead.')
        return None

    @staticmethod
    def _event_note(saved):
        note = ' Story revision pending.' if saved.get('story_pending') else ''
        if saved.get('index_pending'):
            note += ' The text is saved, but its search index is pending and will be retried.'
        return note

    def _hold(self, args):
        summary = self.preview_summary('hold', args)
        content, title = args.get('content'), args.get('title')
        target_id, link_to = args.get('target_id'), args.get('link_to')
        why = args.get('why_remembered', '')
        if (not isinstance(content, str) or not content.strip() or not isinstance(why, str)
                or (target_id is None and (not isinstance(title, str) or not title.strip()))):
            return 'To create a memory, provide content and title. To update one, provide content.', '被拒绝', summary
        if target_id is None and args.get('merge_ids'):
            return 'Retrieved memories can be merged only when target_id is explicitly specified.', '被拒绝', summary
        if target_id is not None and link_to is not None:
            return 'Use target_id to rewrite the same event, or link_to for a new memory that continues one; not both.', '被拒绝', summary
        too_long = self._too_long(content.strip())
        if too_long:
            return (f'The memory is {too_long[0]} characters; the most this model can write in one answer is about '
                    f'{too_long[1]}. Save it as a shorter whole memory, or split it into stages with link_to. '
                    'Nothing was saved.'), '被拒绝', summary
        if len(why) > WHY_LIMIT or (isinstance(title, str) and len(title) > TITLE_LIMIT):
            return f'The title or why_remembered is too long. Shorten it and save again.', '被拒绝', summary
        importance, pinned = args.get('importance'), args.get('pinned')
        if (importance is not None or pinned is not None) and target_id is not None:
            return ('importance and pinned apply only to a new memory. Change an existing one with trace.',
                    '被拒绝', summary)
        if (importance is not None or pinned is not None) and target_id is None:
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
                    return (f'{PINNED_LIMIT} memories are already pinned. Unpin one with trace first, or save this '
                            'one without pinned.'), '被拒绝', summary
        if target_id is not None:
            return self._rewrite(args, summary)
        interpretation = ' '.join(str(args.get('interpretation') or '').split())[:300]
        if self.events is not None and link_to is not None:
            event_id = self.events.event_for_memory(link_to)
            if event_id:
                if not self._editable(link_to):
                    return ('link_to must be a memory you were shown and can still see; nothing was saved.'), '被拒绝', summary
                try:
                    saved = self.events.record(content.strip(), title.strip(), why=why, event_id=event_id,
                                               interpretation=interpretation)
                except Exception:
                    return 'The experience could not be updated; nothing was saved.', '出错', summary
                if saved.get('pending'):
                    return 'Stage journaled, awaiting recovery. Do not save again.', '出错', summary
                return f'Added to experience {event_id}.{self._event_note(saved)}', '成功', summary
        if self.events is not None and link_to is None:
            try:
                saved = self.events.record(content.strip(), title.strip(), why=why,
                                           importance=importance, pinned=pinned, interpretation=interpretation)
            except Exception:
                return ('The event save failed before anything was written; nothing was saved.',
                        '出错', summary)
            if saved:
                if saved.get('pending'):
                    return ('The stage is saved but not yet committed; the program will finish it. '
                            'Do not save it again.'), '出错', summary
                if saved.get('locked'):
                    return (identity_text('{user_name} locked this memory or it is archived, so its story was not rewritten; '
                            'the stage is saved.', self.memory.cfg)), '成功', summary
                if not saved.get('changed'):
                    return ('The stage is saved; the story projection will be retried later.'), '出错', summary
                head = ('Continued the same experience' if saved.get('updated') else 'New experience')
                note = self._event_note(saved)
                return (head + ': 《' + str(saved['title']) + '》 (event ' + str(saved['event_id'])
                        + '). Later parts of the same thing update this one; use memory_timeline to read it '
                          'from the start.' + note), '成功', f"故事：{summary}"
        if link_to is not None and (not isinstance(link_to, str) or not self._editable(link_to)):
            return ('link_to must be a memory you were shown: an automatic recall, a breath_search result or one the '
                    'program offered. Search again and use its ID.'), '被拒绝', summary
        related = self._related(title.strip(), content.strip()) if link_to is None else []
        hold_args = {key: value for key, value in dict(
            content=content.strip(), title=title.strip(), why_remembered=why.strip(), meaning=interpretation,
            pinned=pinned, importance=importance, link_to=link_to).items() if value}
        memory_id = self.memory.created_id(self.memory.call('hold', hold_args))
        linked = ''
        try:
            if memory_id:
                self.sidecar.source(memory_id, 'hold')
                if link_to is not None and link_to != memory_id:
                    linked = f'，接着「{self.memory.title_for(link_to) or link_to}」'
        except Exception as exc:
            logging.getLogger(__name__).warning('memory hold metadata failed (%s)', type(exc).__name__)
        related_hint = ((' Related visible memories: ' + ', '.join(key for key, _ in related) +
                         '; use target_id or link_to on a later save if they belong together.')
                        if related else '')
        return (f'Memory saved. memory_id: {memory_id}'
                + (f' It continues {link_to}.' if linked else '') + related_hint,
                '成功', f'新建：{summary}{linked}')

    def _rewrite(self, args, summary):
        """hold(target_id): Peter rewrites the whole memory; same-event copies in merge_ids are archived."""
        target_id, content, why = args.get('target_id'), args['content'].strip(), args.get('why_remembered', '')
        title = args.get('title')
        if not isinstance(target_id, str) or not self._editable(target_id):
            return 'target_id must be a memory you were shown: an automatic recall or a breath_search result from this conversation. Search again and use its ID.', '被拒绝', summary
        previous = self.search_results[target_id]
        if not self.memory.visible([(target_id, previous)]):
            return 'This memory is archived or unavailable; no update was made.', '被拒绝', summary
        merge_ids = args.get('merge_ids', [])
        if (not isinstance(merge_ids, list) or any(not isinstance(key, str) for key in merge_ids)
                or len(set(merge_ids)) != len(merge_ids)):
            return 'merge_ids must be a list of distinct IDs of memories you were shown. Search again and use only those IDs.', '被拒绝', summary
        source_ids = [key for key in merge_ids if key != target_id]
        sources = {}
        for key in source_ids:
            if not self._editable(key):
                return 'Every merge_id must be a memory you were shown (automatic recall or breath_search in this conversation). Search again before retrying.', '被拒绝', summary
            sources[key] = self.search_results[key]
        if sources and not self.memory.visible(list(sources.items())):
            return 'A memory selected for merging is archived or unavailable; no update was made.', '被拒绝', summary
        refusal = self._locked_refusal([target_id, *source_ids])
        if refusal:
            return refusal, '被拒绝', summary
        event_id = self.events.event_for_memory(target_id) if self.events is not None else None
        if event_id:
            return self._rewrite_event(event_id, args, summary, previous, sources)
        if (content == previous.strip() and not source_ids and not (isinstance(title, str) and title.strip())
                and self.memory.content_for(target_id) == previous):
            return 'This is already exactly what the memory says; nothing was written.', '成功', f'已存在：{summary}'
        trace_args = {'bucket_id': target_id, 'content': content,
                      'edit_reason': 'hold(target_id) 重写', 'archive_raw': True}
        if isinstance(title, str) and title.strip():
            trace_args['title'] = title.strip()[:TITLE_LIMIT]
        if why.strip():
            trace_args['why_remembered'] = why.strip()
        trace_args['_seen_bodies'] = {target_id: previous, **sources}
        try:
            receipt = self.memory.call('trace', trace_args)
        except WriteConflict as exc:
            self.search_results.clear()
            changed = 'The target' if exc.args == (target_id,) else 'A source memory'
            return f'{changed} changed after search. Nothing was updated; search again before retrying.', '出错', summary
        self.search_results[target_id] = content
        try:
            self.sidecar.source(target_id, 'rewrite')
            self.sidecar.peter_changed(target_id)
        except Exception as exc:
            logging.getLogger(__name__).warning('memory merge metadata failed (%s)', type(exc).__name__)
        for source_id in source_ids:
            self.search_results.pop(source_id, None)
        note = f'；归档 {len(source_ids)} 条重复' if source_ids else ''
        result = (identity_text('The memory was rewritten; its previous version was archived and {user_name} can restore it.', self.memory.cfg)
                  if isinstance(receipt, EditedMemoryBody) else 'The requested changes were saved.')
        if source_ids:
            result += f' Archived as copies of it: {", ".join(source_ids)}.'
        return result, '成功', f'重写：{summary}（{target_id}）{note}'

    def _rewrite_event(self, event_id, args, summary, seen, sources):
        target_id, title, content = args['target_id'], args.get('title'), args['content']
        for source_id in sources:
            src_event = self.events.event_row_for_memory(source_id)
            if (src_event and src_event['event_id'] != event_id
                    and (is_retired(src_event) or self.events._lan_edited(src_event))):
                return (identity_text('A memory selected for merging is closed, merged, or edited by {user_name}; '
                        'nothing was updated.', self.memory.cfg)), '被拒绝', summary
        new_title = title.strip() if isinstance(title, str) else ''
        reason = self.events.revise(event_id, content.strip(), new_title, seen=seen,
                                    why='hold(target_id)',
                                    merge_sources=sources or None)
        if reason != 'revised':
            if reason == 'closed':
                return 'This experience is closed or merged; nothing was rewritten.', '被拒绝', summary
            if reason == 'empty':
                return 'content must not be empty; nothing was rewritten.', '被拒绝', summary
            if reason == 'write_failed':
                return 'Saving this revision failed; nothing was rewritten.', '被拒绝', summary
            if reason == 'conflict':
                self.search_results = {}
                return ('The target changed after search, so it was not updated. '
                        'Run breath_search again before retrying.'), '被拒绝', summary
            return (identity_text('This experience was changed by {user_name} or is locked; nothing was rewritten.', self.memory.cfg),
                    '被拒绝', summary)
        for source_id in sources:
            self.search_results.pop(source_id, None)
        refreshed = self.memory.content_for(target_id)
        if refreshed is not None:
            self.search_results[target_id] = refreshed
        note = f' Archived duplicates: {", ".join(sources)}.' if sources else ''
        return f'Experience story rewritten (event {event_id}).{note}', '成功', summary

    def _search(self, args):
        query = args.get('query')
        if not isinstance(query, str) or not query.strip():
            return 'The search query must be non-empty text.', '被拒绝', 'breath_search'
        search_args = {'query': query.strip(), 'mode': 'automatic', 'with_ids': True, 'max_results': 3 + SEARCH_SPARE_HITS}
        try:
            start = date_bound(args.get('date_from'), upper=False)
            end = date_bound(args.get('date_to'), upper=True)
        except ValueError:
            return 'date_from and date_to must be dates written YYYY-MM-DD.', '被拒绝', 'breath_search'
        if start and end and start > end:
            return 'date_from cannot be later than date_to.', '被拒绝', 'breath_search'
        if start:
            search_args['date_from'] = args['date_from'].strip()
        if end:
            search_args['date_to'] = args['date_to'].strip()
        hits = self.memory.call('breath_search', search_args, search_rows=True)
        # Filter archived/deleted hits before capping at 3.
        found = self.memory.context_visible([(hit['id'], hit) for hit in hits])[:3]
        # Keep earlier results so a memory found a moment ago can still be extended (ticket 183).
        self.memory.mark_surfaced([key for key, _ in found])
        try:
            event_ids = self.events.event_map(key for key, _ in found) if self.events else {}
        except (OSError, SQLiteError, UserError) as exc:
            logging.getLogger(__name__).warning('memory search timeline links unavailable (%s)', type(exc).__name__)
            event_ids = {}
        rendered = []
        for key, body in found:
            title = self.memory.title_for(key) or '标题未登记'
            timeline = f' | memory_timeline event_id: {event_ids[key]}' if key in event_ids else ''
            exact_content = self.memory.content_for(key)
            if exact_content is not None:
                self.search_results.pop(key, None)
                self.search_results[key] = exact_content
                while len(self.search_results) > self.SEARCH_RESULTS_LIMIT:
                    self.search_results.pop(next(iter(self.search_results)))
                display = exact_content
                suffix = ''
            else:
                display = f"{body['title']}\n{body['body']}".strip()
                suffix = ' | exact local text unavailable; cannot update'
            rendered.append((f'[Memory ID: {key} | Title: {title}{timeline}{suffix}]', display))
        separator = '\n---\n'
        result = separator.join(f'{header}\n{display}' for header, display in rendered)
        if not rendered:
            result = 'No relevant memories were found.'
        elif len(result.encode('utf-8')) > self.max_result_bytes:
            # Keep complete lookup IDs visible even when several long stories match.
            marker = '\n[已截断]'
            remaining = self.max_result_bytes - len(marker.encode('utf-8'))
            picked = []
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


class ToolSet:
    """Files (006) and memory (007) behind the one interface Chat already uses."""
    def __init__(self, files, native):
        self.files, self.native = files, native

    @property
    def tools(self):
        return [*self.files.tools, *self.native.tools]

    @property
    def description(self):
        return self.files.description + self.native.description

    @property
    def host_execution_enabled(self):
        return getattr(self.files, 'host_execution_enabled', False) is True

    @property
    def capability_record(self):
        return getattr(self.files, 'capability_record', None)

    @property
    def startup_notice(self):
        return getattr(self.files, 'startup_notice', None)

    def set_autonomy(self, enabled):
        self.native.autonomy_mode = bool(enabled)

    def begin_request(self):
        begin = getattr(self.files, 'begin_request', None)
        if begin:
            begin()

    def invoke(self, name, args, approval=input, *, should_stop=None, owner_host_turn=False):
        if self.native.handles(name):
            return self.native.invoke(name, args, approval) if should_stop is None else self.native.invoke(name, args, approval, should_stop=should_stop)
        kwargs = {} if should_stop is None else {'should_stop': should_stop}
        if owner_host_turn and self.host_execution_enabled:
            kwargs['owner_host_turn'] = True
        return self.files.invoke(name, args, approval, **kwargs)

    def preview_summary(self, name, args):
        if self.native.handles(name):
            return self.native.preview_summary(name, args)
        return self.files.preview_summary(name, args)



