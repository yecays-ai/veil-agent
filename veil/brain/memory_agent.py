"""Brain memory facade: storage, unified search, visibility and failure reporting."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import sqlite3
import traceback
import uuid
from contextlib import closing
from pathlib import Path

from veil.brain.experience_memory import chat_source_guard, erase_experience_drafts
from veil.brain.memory_tool_protocol import MemoryToolResult
from veil.brain.recall.recall_lifecycle import RecallLifecycle
from veil.brain.storage import brain_writer
from veil.brain.storage.brain_authority import ProjectionLocked, Sidecar, attach_authority, prepare_write_receipts
from veil.brain.storage.brain_lock import event_write_lock, write_lock
from veil.brain.storage.brain_migrate import migrate_role
from veil.brain.storage.brain_read import BrainRead, effective_memory_body
from veil.core.agent_types import RequestNotSent, UserError

ERASE_NOTE = '记忆文件和程序保存的旧版本都已从硬盘抹掉。'


def memory_dir(root, character):
    if not re.fullmatch(r'[a-z0-9][a-z0-9_-]*', character):
        raise ValueError('invalid character')
    root = Path(root).resolve()
    directory = root / character / 'memory'
    if directory.resolve() != directory or not directory.is_relative_to(root):
        raise ValueError('memory directory redirects outside its role')
    return directory


def record_memory(memory, fields, *, events, via, source=None, source_key=''):
    """Write a new experience or append new progress directly onto an existing memory."""
    link, settings = fields.get('link_to'), (memory.cfg.memory or {}).get('events')
    if not events or not isinstance(settings, dict) or not settings.get('enabled', True):
        return {'memory_id': memory.created_id(memory.call('hold', fields, via=via))}

    locked = False
    if link:
        with BrainRead(memory.brain_authority.db_path) as reader:
            locked = reader.state(link)['locked']
        if locked and not (fields.get('title') or '').strip():
            raise ProjectionLocked('This memory is locked; provide a title to save a separate linked memory.')
    return events.record(
        fields['content'], fields.get('title', ''), memory_id=None if locked else link,
        related_memory_id=link if locked else None,
        why=fields.get('why_remembered', ''), importance=fields.get('importance'),
        pinned=fields.get('pinned'), interpretation=fields.get('meaning', ''),
        at=(source or {}).get('to'), source=source, source_key=source_key,
    ) | {'separate_linked': locked}


def revise_memory(memory, memory_id, text, seen, *, events, via, reason, title='', why='',
                  sources=None, source=None, source_key='', archive_raw=False, expected_revisions=None):
    """Revise event or standalone memory body directly without a second story copy."""
    event_id = events.event_for_memory(memory_id) if events else None
    if event_id:
        status = events.revise(event_id, text, title, seen=seen, why=reason, why_remembered=why, merge_sources=sources,
                               source=source, source_key=source_key, archive_raw=archive_raw,
                               expected_revisions=expected_revisions)
        return status, event_id, None
    if not sources and seen.strip() == text:
        if title or why:
            text = None
        elif memory.content_for(memory_id) == seen:
            return 'unchanged', None, None
    fields = {'bucket_id': memory_id, 'content': text, 'edit_reason': reason,
              '_seen_bodies': {memory_id: seen, **(sources or {})}, 'archive_raw': archive_raw}
    if expected_revisions:
        fields['_seen_revisions'] = expected_revisions
    if isinstance(source, dict):
        if source.get('versions'):
            fields['_source_versions'] = source['versions']
        clean = {k: v for k, v in source.items() if k != 'versions'}
        if clean or source_key:
            fields['_revision'] = {**({'source_key': source_key} if source_key else {}), 'source': clean}
    fields.update((k, v) for k, v in (('title', title), ('why_remembered', why)) if v)
    return 'revised', None, memory.call('trace_mem', fields, via=via)


class Memory(RecallLifecycle):
    def __init__(self, cfg, store, budget, model, *, runtime_monitor=None):
        self.model = model
        try:
            authority = attach_authority(cfg, store)
        except Exception as exc:
            raise UserError('Brain 记忆启动失败：%s' % exc) from exc
        try:
            migrate_role(store, cfg.id)
        except Exception as exc:
            raise UserError('事件附账本迁移失败，已停止；原文件仍保留：%s' % exc) from exc
        self.sidecar = Sidecar(store, cfg.id)
        self.runtime_monitor = runtime_monitor
        memory_dir(store.root, cfg.id)
        self.delete_asked = None
        self.reverify_relationship_evidence = None
        self.recovered_chat_changes = False
        if budget is not None:
            budget.reconcile_unsettled({'ombre-model-estimate', 'embedding-estimate', 'memory-extraction'})
        super().__init__(cfg, store, budget, authority)
        self._fingerprint_key = prepare_write_receipts(self)
        self._retire_legacy_shadow()

    def event_memory(self, model=None):
        config = self.cfg.memory or {}
        settings = config.get('events')
        explicit = isinstance(settings, dict)
        if not explicit and config.get('experience') is None:
            return None
        with self.mutex:
            if not hasattr(self, '_event_memory'):
                from veil.brain.event_memory import EventMemory
                self._event_memory = EventMemory(self, settings)
                if (self.store.root / self.cfg.id / 'chat.jsonl').is_file():
                    self.recovered_chat_changes = self._event_memory.retire_chat_drafts(None)
                    if self.recovered_chat_changes and self.reverify_relationship_evidence:
                        self.reverify_relationship_evidence()
            return self._event_memory

    def __enter__(self):
        return self

    def __exit__(self, *_):
        if (embedder := getattr(self, '_embedder', None)) is not None and hasattr(embedder, 'close'):
            embedder.close()

    # ---------- Storage read / write & unified active search ----------

    def write_fingerprint(self, args):
        payload = json.dumps(args, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        return hmac.new(self._fingerprint_key, payload.encode('utf-8'), hashlib.sha256).hexdigest()

    def search(self, query, *, limit=8, date_from='', date_to='', use_vectors=True, offset=0):
        try:
            results, _ = self._search(query or '', limit or 8, offset=offset,
                                      vector=None if use_vectors else (), date_from=str(date_from or ''),
                                      date_to=str(date_to or ''))
            return results
        except Exception as exc:
            self.tool_failure('recall', exc, None)
            raise

    def call(self, name, args, *, via=None):
        authority, op_id = self.brain_authority, uuid.uuid4().hex if name in ('hold', 'trace_mem') else None
        try:
            embedder = self.embedder() if name in {'hold', 'trace_mem'} else None
        except (AttributeError, RequestNotSent):
            embedder = None
        try:
            if not op_id:
                return authority.call(name, args, embedder=embedder)
            fingerprint_args = ({k: v for k, v in args.items() if k != 'expected_sha256'}
                                if name == 'trace_mem' and args.get('_panel_edit') is False else args)
            legacy = (self.write_fingerprint({k: v for k, v in args.items() if k not in ('link_to', 'meaning')})
                      if name == 'hold' and ('link_to' in args or 'meaning' in args)
                      else self.write_fingerprint({k: v for k, v in fingerprint_args.items() if k != '_panel_edit'})
                      if name == 'trace_mem' and args.get('_panel_edit') is False else None)
            receipt = authority.call(name, args, embedder=embedder, via=via,
                                     if_current=chat_source_guard(self, args.get('_source_versions')),
                                     claim=(op_id, self.write_fingerprint(fingerprint_args), legacy))
            op_id = receipt.operation_id
            authority.acknowledge(receipt.seq, op_id)
        except Exception as exc:
            tool = 'hold' if via == 'rewrite' else name
            kind = self.tool_failure(tool, exc, getattr(exc, 'operation_id', op_id))
            if via == 'rewrite':
                exc.memory_failure_type = kind
            raise
        if self.runtime_monitor is not None:
            self.runtime_monitor.observe_memory({'code': 'memory_operation_verified', 'operation_id': op_id})
        return MemoryToolResult(receipt.reply, receipt.memory_id) if name == 'hold' else receipt.reply

    def title_for(self, memory_id):
        return self._brain_read(lambda r: r.title(memory_id))

    def content_for(self, memory_id):
        def read(reader):
            row = reader.connection.execute('SELECT body, bucket FROM memories WHERE id=?', (memory_id,)).fetchone()
            return effective_memory_body(reader.connection, memory_id, row[0], archived=row[1] == 'archive') if row else None
        return self._brain_read(read)

    def deleted_for(self, memory_id):
        def deleted(reader):
            row = reader.memories([memory_id], visibility_only=True).get(memory_id)
            return reader.tombstoned(memory_id) or bool(row and (row['is_deleted'] or row['is_tombstone']))

        return self._brain_read(deleted, default=False)

    def is_archived(self, memory_id):
        row = self._brain_read(lambda r: r.memories([memory_id], visibility_only=True).get(memory_id))
        return bool(row and (row['type'] == 'archived' or row['bucket'] == 'archive'))

    def is_hidden(self, memory_id):
        return not self.refresh_visibility(memory_id)

    # ---------- Visibility & diagnostics ----------

    def refresh_visibility(self, memory_id):
        return memory_id in self.visible_records((memory_id,), visibility_only=True)

    def tool_failure(self, tool, exc, operation_id=None):
        fields = {}
        if tool == 'hold':
            for frame, line in traceback.walk_tb(exc.__traceback__):
                module = frame.f_globals.get('__name__', '')
                if module.startswith('veil.'):
                    fields['location'] = f'{module}:{line}'
        error_type, error_code = self._log_failure('memory_tool_failed', exc, tool=tool, **fields)
        if self.runtime_monitor and tool in {'hold', 'trace_mem', 'recall'}:
            try:
                self.runtime_monitor.observe_memory({
                    'code': 'memory_operation_not_sent' if getattr(exc, 'not_sent', False) is True else 'memory_operation_failed',
                    'tool': tool, 'error_code': error_code or 'unknown', 'operation_id': operation_id,
                })
            except Exception:
                pass
        return error_type

    @staticmethod
    def created_id(reply):
        return reply.memory_receipt[0]

    # ---------- Erasure & slash commands ----------

    def erase(self, memory_id, *, expected_sha256=''):
        with (
            event_write_lock(self.cfg.id),
            write_lock(self.store, self.cfg.id),
            closing(brain_writer.connect_write(self.brain_authority.db_path)) as conn,
        ):
            if expected_sha256:
                row = conn.execute('SELECT body, bucket FROM memories WHERE id=?', (memory_id,)).fetchone()
                eff = effective_memory_body(conn, memory_id, row[0], archived=row[1] == 'archive') if row else None
                brain_writer._check_expected_sha(conn, memory_id, expected_sha256,
                                                 story=eff if row and eff != row[0] else None)
            if not brain_writer.confirm_delete_pending(conn, memory_id):
                return False
            erase_experience_drafts(self.store, self.cfg.id, memory_id)
            brain_writer.hard_delete(conn, memory_id, 'erase after confirmed delete')
        if self.reverify_relationship_evidence:
            try:
                self.reverify_relationship_evidence()
            except (OSError, UserError) as exc:
                self.messages.put(f'记忆已删除，关系依据暂时无法复核（{type(exc).__name__}）。')
        return True

    def _retire_legacy_shadow(self):
        relative = f'{self.cfg.id}/memory/_agent/state.jsonl'
        path = self.store.root / relative
        if not path.is_file():
            return
        rows = self.store.read(relative)
        entries = rows[-1].get('state', {}).get('entries', {}) if rows else {}
        if not isinstance(entries, dict):
            raise UserError('无法核对旧记忆删除记录，已保留原文件。')
        erased = 0
        for key, row in entries.items():
            if not isinstance(row, dict) or not row.get('deleted') or row.get('erased'):
                continue
            if row.get('delete_pending'):
                self._mark_delete_retry(key)
            else:
                erased += self.erase(key)
        path.unlink()
        if erased:
            self.messages.put(f'已彻底抹掉 {erased} 条之前删除的记忆。')

    def _mark_delete_retry(self, memory_id):
        with write_lock(self.store, self.cfg.id), closing(brain_writer.connect_write(self.brain_authority.db_path)) as db:
            brain_writer.confirm_delete_pending(db, memory_id)

    def command(self, text):
        command, _, key = text.partition(' ')
        if command in ('/forget', '/restore'):
            return '隐藏功能已取消；不想要的记忆请用 /delete 编号 删除。'
        if text != '/memory' and command != '/delete':
            return '没有这个记忆编号；输入 /memory 查看。'
        key, confirmed = key.strip(), False
        if key.endswith(' 确认'):
            key = key[:-3].strip()
            confirmed = key == self.delete_asked
        try:
            with BrainRead(self.brain_authority.db_path) as reader:
                if text == '/memory':
                    rows = reader.panel_entries(limit=20, active_only=True)
                    lines = [f"{it['memory_id']} | {it['time']} | {it['title']}" for it in rows] or ['还没有保存任何记忆。']
                    return '\n'.join([*lines, '删除：/delete 编号，再按提示确认。'])
                entry = reader.memory(key)
                if not entry or entry.get('is_deleted') or entry.get('is_tombstone'):
                    return '没有这个记忆编号；输入 /memory 查看。'
                retry = reader.confirmed_delete_pending(key)
        except (sqlite3.Error, OSError, RuntimeError):
            return '暂时无法读取记忆库，请稍后再试。'
        title = entry.get('title') or entry.get('name') or key
        if not (confirmed or retry):
            self.delete_asked = key
            return f'要删除这条记忆吗：{key} | {title}\n确认请输入：/delete {key} 确认。删除以后不能恢复。'
        self.delete_asked = None
        try:
            self.erase(key)
        except Exception:
            return f'这次没能确认记忆库的删除。请稍后再输入 /delete {key} 查看并重试。'
        self.messages.put(f'🗑 {self.cfg.name} 的记忆已删除：{title[:40]}')
        return f'已删除：{title}。不能恢复。{ERASE_NOTE}'
