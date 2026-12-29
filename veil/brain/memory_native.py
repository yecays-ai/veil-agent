"""Native Brain memory tools exposed through the shared chat tool loop.

The model decides what is worth keeping; Brain SQLite stores memories, versions and events.
The role can request deletion. The user decides.
"""
from contextlib import closing
import logging
import re
import unicodedata
import uuid

from veil.brain.memory_agent import record_memory, revise_memory
from veil.brain.memory_lookup import MemoryLookup, bound_memory_result, date_bound
from veil.brain.memory_tool_protocol import (
    CONTENT_LIMIT, HOLD, MEMORY_CATALOG, MEMORY_HISTORY, MEMORY_READ, MEMORY_TIMELINE,
    MERGED_MEMORY_LIMIT_BYTES, NATIVE_TOOLS, PINNED_LIMIT, SEARCH, TITLE_LIMIT, TRACE, WHY_LIMIT, MemoryToolResult,
)
from veil.brain.recall.brain_retrieval import SEARCH_SPARE_HITS, match_terms
from veil.brain.recall.recall_budget import matched_excerpt
from veil.brain.storage.brain_authority import (
    AmbiguousMemoryPassage, EditedMemoryBody, ProjectionLocked, UnconfirmedWrite, trace_changes,
)
from veil.brain.storage.brain_lock import write_lock
from veil.brain.storage.brain_read import BrainRead, memory_story
from veil.brain.storage.brain_writer import WriteConflict, connect_write, save_delete_request
from veil.brain.storage.primitives import archived_card, card_revision, is_retired, parse_frontmatter, recall_visible
from veil.core.agent_types import identity_text
from veil.tools import approvals

DESCRIPTION = ('Memory tools are separate from file access. Use hold to save lasting experience and '
               'recall to find a known memory; use trace_mem for edits and the catalog/timeline tools '
               'for library status. Archived or deleted memories are withheld by the program. ')


RETIRED_DELETE_FIELDS = ('hard_delete', 'deletion_request_id', 'deletion_decision')


class NativeMemoryTools:
    def __init__(self, memory, max_result_bytes=8192, model=None):
        self.memory, self.max_result_bytes = memory, max_result_bytes
        self.lookup, self.model = MemoryLookup(memory), model if callable(model) else None
        self.description, self.autonomy_mode = DESCRIPTION, False
        self.events = memory.event_memory(self.model)
        self.sidecar = memory.sidecar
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
        except ProjectionLocked as exc:
            return str(exc), '被拒绝', self.preview_summary(name, args)
        except UnconfirmedWrite as exc:
            return str(exc), '出错', self.preview_summary(name, args)
        except Exception:
            return 'The memory tool failed. Check the current memory state before retrying.', '出错', self.preview_summary(name, args)

    def _visible_id(self, memory_id, *, include_archive=False):
        if not isinstance(memory_id, str) or not memory_id or memory_id in self.memory.replacing_ids:
            return False
        row = self.memory._brain_read(lambda r: r.memories([memory_id], visibility_only=True).get(memory_id))
        return recall_visible(row) or (include_archive and archived_card(row))

    def panel_versions(self, memory_id, *, compare=False):
        def read(reader):
            reader.connection.execute('BEGIN')
            card = reader.memory(memory_id)
            if recall_visible(card) or archived_card(card):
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
        if not self._visible_id(memory_id):
            return False, '这条记忆已归档或不可用。'
        if not chosen['restorable']:
            return False, '这个旧版本只剩检索摘要，不能用它覆盖完整记忆。'
        if len(chosen['body'].encode('utf-8')) > MERGED_MEMORY_LIMIT_BYTES:
            return False, '这个旧版本超过记忆库能保存的长度，没有恢复。'
        args = {'bucket_id': memory_id, 'content': chosen['body'],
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
                or any(not isinstance(v, str) or not v.strip() for v in fields.values())):
            return False, '没有可保存的修改。'
        limits = {'title': TITLE_LIMIT, 'why_remembered': WHY_LIMIT}
        too_long = [k for k, limit in limits.items() if len(fields.get(k, '')) > limit]
        content = fields.get('content', '')
        if len(content) > CONTENT_LIMIT:
            with BrainRead(self.memory.brain_authority.db_path) as reader:
                story = memory_story(reader.connection, memory_id)
                previous = story[1] if story else reader.body(memory_id)
            if len(content.encode('utf-8')) > MERGED_MEMORY_LIMIT_BYTES or (not story and len(content) > len(previous or '')):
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

    def _trace(self, args, approval, *, should_stop=None):
        memory_id = args.get('bucket_id')
        card = self.memory._brain_read(lambda r: r.memory(memory_id)) if isinstance(memory_id, str) else None
        summary = card and (card['title'] or card['name'])
        if any(args.get(k) not in (None, False, '', [], {}) for k in RETIRED_DELETE_FIELDS):
            return 'This delete operation or argument combination is not available. Use the supported delete flow and its required confirmation.', '被拒绝', str(summary or 'trace_mem')
        restore_requested = args.get('restore') in (1, True)
        if (not summary or memory_id in self.memory.replacing_ids
                or not (recall_visible(card) or (restore_requested and archived_card(card)))):
            return 'The target memory does not exist, is archived, or is unavailable.', '被拒绝', str(memory_id or 'trace_mem')
        delete = args.get('delete', False)
        if type(delete) is not bool:
            return 'delete must be a Boolean.', '被拒绝', summary
        if card['locked']:
            return identity_text('{user_name} locked this memory on the memory page, so you cannot change or delete it. Save anything new as a separate memory with hold and link_to.', self.memory.cfg), '被拒绝', summary
        edit_reason = args.get('edit_reason', '')
        if not isinstance(edit_reason, str) or len(edit_reason) > WHY_LIMIT:
            return f'edit_reason must be text within the {WHY_LIMIT}-character limit.', '被拒绝', summary
        reason = args.get('delete_reason', '')
        if delete and (not isinstance(reason, str) or not reason.strip() or len(reason) > WHY_LIMIT):
            return f'A delete request must include a reason within the {WHY_LIMIT}-character limit.', '被拒绝', summary
        if delete:
            if self._is_autonomous():
                return self._queue_delete(memory_id, summary, reason)
            return self._approve_delete(memory_id, summary, reason, approval, should_stop)
        close_event = args.get('close_event', False)
        if type(close_event) is not bool:
            return 'close_event must be a Boolean.', '被拒绝', summary
        if close_event:
            return self._close_event(card, memory_id, args, summary, edit_reason)
        if (old := card['body']) is None:
            return 'The target memory could not be read, so it was not changed.', '被拒绝', summary
        old_str, new_str = args.get('old_str'), args.get('new_str')
        patch = isinstance(old_str, str) and bool(old_str) and isinstance(new_str, str)
        if (old_str or new_str) and (not patch or args.get('content')):
            return 'Use either content or one old_str/new_str pair, never both.', '被拒绝', summary
        replacement = old.replace(old_str, new_str, 1) if patch else args.get('content')
        if isinstance(replacement, str) and (too_long := self._too_long(replacement.strip())):
            return f'content would be {too_long[0]} characters; the most this model can write in one answer is about {too_long[1]}. Nothing was changed.', '被拒绝', summary
        pin = args.get('pinned')
        if type(pin) in (str, int):
            pin = {'1': True, 'true': True, 'yes': True, '0': False, 'false': False, 'no': False}.get(str(pin).strip().casefold(), pin)
            args = {**args, 'pinned': pin}
        if error := self._priority_error(pin, args.get('importance'), edit_reason, memory_id):
            return error, '被拒绝', summary
        body_edit = old_str != new_str if patch else isinstance(replacement, str) and replacement not in ('', old)
        editing = patch or bool(args.get('content')) or 'title' in args or 'why_remembered' in args
        revision = self.memory.surfaced_versions.get(memory_id) if editing else None
        if editing and revision != card_revision(card):
            return 'This memory changed or has not been read. Read it again before editing.', '被拒绝', summary
        if self.events is not None and body_edit and (event_id := self.events.event_for_memory(memory_id)):
            result = self._trace_event_story(card, event_id, args, summary, patch, should_stop, revision)
        else:
            result = self._apply_trace({**args, 'expected_sha256': revision} if revision else args, summary, by_lan=False)
            card.update(trace_changes(args))
            if patch:
                card['body'] = replacement
        if revision and result[1] == '成功':
            self.memory.mark_surfaced({memory_id: card_revision(card)})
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
        try:
            safe_args = {
                **{k: v for k, v in args.items() if not k.startswith('_') and k not in (*RETIRED_DELETE_FIELDS, 'edit_reason', 'delete', 'expected_sha256')},
                'delete': False, '_panel_edit': by_lan, 'edit_reason': edit_reason, 'archive_raw': True,
                **({'_panel_summary_chars': self.events.settings.get('summary_chars', 0)} if by_lan and self.events is not None else {}),
                **({'expected_sha256': expected_sha} if expected_sha else {}),
            }
            edited = not by_lan and any(args.get(k) not in (None, '') for k in ('content', 'title', 'old_str', 'new_str'))
            result = self.memory.call('trace_mem', safe_args, via='edit' if edited else None)
        except WriteConflict:
            return '这段记忆在你编辑期间已被更新，请刷新核对后再保存（你的草稿仍保留）。', '冲突', summary
        except (AmbiguousMemoryPassage, ProjectionLocked) as exc:
            return str(exc), '被拒绝', summary
        except UnconfirmedWrite as exc:
            return str(exc), '出错', summary
        except Exception as exc:
            return ('The memory update failed; nothing was written.' if getattr(exc, 'not_sent', False)
                    else 'The memory update was not confirmed. Check this memory before retrying.'), '出错', summary
        version_note = ' Complete memory before the change (including metadata) has been saved.' if isinstance(result, EditedMemoryBody) else ''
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

    def _trace_event_story(self, card, event_id, args, summary, patch, should_stop, revision):
        memory_id, seen_body = args['bucket_id'], card['body']
        event = self.events.story.event(event_id) or {}
        story = event.get('story') or ''
        if is_retired(event) or not story:
            return 'There is no current experience story to revise.', '被拒绝', summary
        if any(n in args and args[n] is not None and (args[n] not in (False, '') or n == 'pinned')
               for n in ('pinned', 'importance', 'why_remembered', 'archive', 'restore', 'merge_into')):
            return 'Change story text and memory metadata separately; nothing was changed.', '被拒绝', summary
        if patch and (seen_body or '').split() not in (story.split(), self.events.story.projection(story).split()):
            return f'The current memory already differs from this story. Compare read_memory with memory_timeline {event_id} before revising; nothing was changed.', '被拒绝', summary
        if patch:
            passage = re.compile(r'\s+'.join(map(re.escape, args['old_str'].split())))
            hit = passage.search(story)
            if not hit or not hit.group() or passage.search(story, hit.start() + 1):
                return f'The passage must appear exactly once in the full story. Read memory_timeline with event_id {event_id}, then retry; nothing was changed.', '被拒绝', summary
            text = story[:hit.start()] + args['new_str'] + story[hit.end():]
        else:
            if story.split() != (seen_body or '').split():
                return f'This memory is a view of a longer or different story. Read memory_timeline with event_id {event_id}, then use hold with target_id {memory_id} to rewrite the whole story. Nothing was changed.', '被拒绝', summary
            header, body = parse_frontmatter(args['content'])
            text = body if header.get('id') == memory_id else args['content']
        if callable(should_stop) and should_stop():
            return 'Stopped before revision; nothing was changed.', '被拒绝', summary
        title = args['title'].strip()[:TITLE_LIMIT] if isinstance(args.get('title'), str) else ''
        if self.events.revise(event_id, text, title, seen=seen_body,
                              why=args.get('edit_reason') or 'trace', seen_story=story, archive_raw=True,
                              expected_revisions={memory_id: revision}) != 'revised':
            return 'The story could not be revised (changed, locked, or invalid); nothing was changed.', '被拒绝', summary
        card.update(body=self.events.story.projection(text), title=title or card['title'])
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

    def _related(self, title, content, exclude=()):
        try:
            hits = self.memory.search(f'{title}\n{content}'[:1000], limit=3 + SEARCH_SPARE_HITS)
            rows = self.memory.visible_records(h['id'] for h in hits if h['id'] not in exclude)
        except Exception:
            return []
        found = list(rows)[:3]
        # An ID-only hint must not refresh an earlier read of the text.
        self.memory.mark_surfaced({k: card_revision(rows[k]) for k in found if k not in self.memory.surfaced_versions})
        return found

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
        if target_id is not None:
            if importance is not None or pinned is not None:
                return 'importance and pinned apply only to a new memory. Change an existing one with trace_mem.', '被拒绝', summary
            return self._rewrite(args, summary)
        if error := self._priority_error(pinned, importance, why):
            return error, '被拒绝', summary
        if link_to is not None and (not isinstance(link_to, str) or link_to not in self.memory.surfaced_versions
                                    or not self.memory.refresh_visibility(link_to)):
            return 'link_to must be a memory you were shown: an automatic recall, a recall result or one the program offered. Search again and use its ID.', '被拒绝', summary
        fields = {k: v for k, v in dict(content=content.strip(), title=title.strip(), why_remembered=why.strip(),
                                        meaning=' '.join(str(args.get('interpretation') or '').split())[:300],
                                        pinned=pinned, importance=importance, link_to=link_to).items() if v}
        saved = record_memory(self.memory, fields, events=self.events, via='hold')
        if event_id := saved.get('event_id'):
            if saved.get('pending'):
                return 'The stage is saved but not yet committed; the program will finish it. Do not save it again.', '出错', summary
            if saved.get('duplicate') and not saved.get('changed'):
                return f'This stage is already saved (event {event_id}). Nothing changed.', '成功', summary
            if link_to:
                return f'Added to experience {event_id}.{self._event_note(saved)}', '成功', summary
            if saved.get('locked'):
                return identity_text('{user_name} locked this memory or it is archived, so its story was not rewritten; the stage is saved.', self.memory.cfg), '成功', summary
            if not saved.get('changed'):
                return 'The stage is saved; the story projection will be retried later.', '出错', summary
            head = 'Continued the same experience' if saved.get('updated') else 'New experience'
            return f"{head}: 《{saved['title']}》 (event {event_id}). Later parts of the same thing update this one; use memory_timeline to read it from the start.{self._event_note(saved)}", '成功', f'故事：{summary}'
        memory_id = saved['memory_id']
        related = self._related(fields['title'], fields['content'], exclude=(memory_id,)) if link_to is None else []
        linked = f'，接着「{self.memory.title_for(link_to) or link_to}」' if link_to and link_to != memory_id else ''
        hint = f" Related visible memories: {', '.join(related)}; use target_id or link_to on a later save if they belong together." if related else ''
        return f'Memory saved. memory_id: {memory_id}' + (f' It continues {link_to}.' if linked else '') + hint, '成功', f'新建：{summary}{linked}'

    def _rewrite(self, args, summary):
        target_id, content, why, title = args.get('target_id'), args['content'].strip(), args.get('why_remembered', ''), args.get('title')
        merge_ids = args.get('merge_ids', [])
        if not isinstance(merge_ids, list) or any(not isinstance(k, str) for k in merge_ids) or len(set(merge_ids)) != len(merge_ids):
            return 'merge_ids must be a list of distinct IDs of memories you were shown. Search again and use only those IDs.', '被拒绝', summary
        seen = self.memory.surfaced_versions.copy()
        if not isinstance(target_id, str) or target_id not in seen:
            return 'target_id must be a memory you were shown. Search again and use its ID.', '被拒绝', summary
        source_ids = [k for k in merge_ids if k != target_id]
        ids = [target_id, *source_ids]
        cards = self.memory.visible_records(ids)
        if any(k not in seen for k in source_ids) or len(cards) != len(ids):
            return 'Use only memories you were shown and can still read. Search again before retrying.', '被拒绝', summary
        if locked := [key for key in ids if cards[key]['locked']]:
            refusal = (identity_text('{user_name} locked ', self.memory.cfg) + ', '.join(locked)
                       + ' on the memory page, so you cannot change, merge or archive it. Save what is new as a separate memory with link_to instead.')
            return refusal, '被拒绝', summary
        if any(card_revision(cards[key]) != seen[key] for key in ids):
            return 'A memory changed after you read it. Read it again before rewriting or merging.', '被拒绝', summary
        sources = {key: cards[key]['body'] for key in source_ids}
        try:
            reason, event_id, receipt = revise_memory(
                self.memory, target_id, content, cards[target_id]['body'], events=self.events, via='rewrite',
                reason='hold(target_id) 重写', title=title.strip()[:TITLE_LIMIT] if isinstance(title, str) else '',
                why=why.strip(), sources=sources, archive_raw=True,
                expected_revisions={key: seen[key] for key in ids})
        except WriteConflict as exc:
            return f"{'The target' if exc.args == (target_id,) else 'A source memory'} changed after search. Nothing was updated; search again before retrying.", '出错', summary
        if reason == 'unchanged':
            return 'This is already exactly what the memory says; nothing was written.', '成功', f'已存在：{summary}'
        if reason != 'revised':
            msgs = {
                'closed': 'This experience is closed or merged; nothing was rewritten.',
                'empty': 'content must not be empty; nothing was rewritten.',
                'write_failed': 'Saving this revision failed; nothing was rewritten.',
                'conflict': 'The target changed after search, so it was not updated. Run recall again before retrying.',
                'merge_blocked': 'A memory selected for merging is closed, merged, or edited by {user_name}; nothing was updated.',
            }
            return identity_text(msgs.get(reason, 'This experience was changed by {user_name} or is locked; nothing was rewritten.'), self.memory.cfg), '被拒绝', summary
        # The receipt confirms a write, not a read. The target is still valid for link_to.
        with self.memory.mutex:
            for key in source_ids:
                self.memory.surfaced_versions.pop(key, None)
        if event_id:
            return f'Experience story rewritten (event {event_id}).' + (f' Archived duplicates: {", ".join(sources)}.' if sources else ''), '成功', summary
        result = (identity_text('The memory was rewritten; its previous version was archived and {user_name} can restore it.', self.memory.cfg)
                  if isinstance(receipt, EditedMemoryBody) else 'The requested changes were saved.')
        if source_ids:
            result += f' Archived as copies of it: {", ".join(source_ids)}.'
        return result, '成功', f'重写：{summary}（{target_id}）' + (f'；归档 {len(source_ids)} 条重复' if source_ids else '')

    def _search(self, args):
        query = args.get('query')
        if not isinstance(query, str) or not query.strip():
            return 'The search query must be non-empty text.', '被拒绝', 'recall'
        try:
            start, end = date_bound(args.get('date_from'), upper=False), date_bound(args.get('date_to'), upper=True)
        except ValueError:
            return 'date_from and date_to must be dates written YYYY-MM-DD.', '被拒绝', 'recall'
        if start and end and start > end:
            return 'date_from cannot be later than date_to.', '被拒绝', 'recall'
        hits = self.memory.search(query.strip(), limit=3 + SEARCH_SPARE_HITS,
                                  date_from=args['date_from'].strip() if start else '',
                                  date_to=args['date_to'].strip() if end else '')
        rows = self.memory.visible_records((h['id'] for h in hits), with_story=True)
        found = list(rows)[:3]
        rendered = []
        for key in found:
            body = rows[key].get('story') or rows[key]['body']
            title = rows[key]['title'] or rows[key]['name'] or '标题未登记'
            event_id = rows[key].get('event_id') if self.events else None
            timeline = f' | memory_timeline event_id: {event_id}' if event_id else ''
            rendered.append((f'[Memory ID: {key} | Title: {title}{timeline}]', body))
        separator = '\n---\n'
        result = separator.join(f'{h}\n{d}' for h, d in rendered) if rendered else 'No relevant memories were found.'
        if rendered and len(result.encode('utf-8')) > self.max_result_bytes:
            marker = '\n[已截断]'
            remaining, picked = self.max_result_bytes - len(marker.encode('utf-8')), []
            terms = match_terms(query)
            for key, (header, display) in zip(found, rendered):
                cost = len(header.encode('utf-8')) + 1 + (len(separator) if picked else 0)
                if cost <= remaining:
                    remaining -= cost
                    picked.append((key, header, display))
            chunks, shown = [], []
            for i, (key, header, display) in enumerate(picked):
                space = remaining // (len(picked) - i)
                excerpt = display.encode('utf-8')[:space].decode('utf-8', errors='ignore')
                excerpt = matched_excerpt(display, terms, excerpt, lambda s, n=space: len(s.encode('utf-8')) <= n) or excerpt
                if excerpt.strip():
                    shown.append(key)
                remaining -= len(excerpt.encode('utf-8'))
                chunks.append(f'{header}\n{excerpt}')
            result = separator.join(chunks) + marker
            found = shown
        self.memory.mark_surfaced({key: card_revision(rows[key]) for key in found})
        return result, '成功', query.strip()[:40]
