"""Brain memory facade: storage, unified search, visibility and failure reporting."""
from __future__ import annotations

import hashlib
import hmac
import json
import queue
import re
import sqlite3
import threading
import uuid
from contextlib import closing, contextmanager
from pathlib import Path

from veil.brain.consolidation_state import experience_cap, load_experience_settings
from veil.brain.recall import brain_retrieval
from veil.brain.recall.recall_lifecycle import RecallLifecycle, search_brain
from veil.brain.recent_experiences import chat_source_guard
from veil.brain.storage import brain_events, brain_writer
from veil.brain.storage.brain_authority import Sidecar, attach_authority, prepare_write_receipts
from veil.brain.storage.brain_lock import event_write_lock, write_lock
from veil.brain.storage.brain_migrate import migrate_role
from veil.brain.storage.brain_read import BrainRead, memory_story
from veil.brain.storage.primitives import is_retired, json_load, recall_visible, story_edited_after_save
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
    """Choose one write path. An explicit link to a standalone note is not an event."""
    link, settings = fields.get('link_to'), (memory.cfg.memory or {}).get('events')
    target = events.event_for_memory(link) if events and link else None
    from_experience = via == 'experience'
    if from_experience:
        if not events:
            raise UserError('经历整理需要事件写入；这批消息尚未保存。')
    elif not events or not isinstance(settings, dict) or (link and not (target and settings.get('enabled', True))):
        return {'memory_id': memory.created_id(memory.call('hold', fields, via=via))}

    return events.record(fields['content'], fields['title'], event_id=target,
                         why='经历整理' if from_experience else fields.get('why_remembered', ''),
                         importance=fields.get('importance'), pinned=fields.get('pinned'),
                         interpretation=fields.get('meaning', ''), at=(source or {}).get('to'),
                         source=source, source_key=source_key, from_experience=from_experience,
                         related_memory_id=link if not target else None)


def revise_memory(memory, memory_id, text, seen, *, events, via, reason, title='', why='',
                  sources=None, source=None, source_key='', archive_raw=False, expected_sha=''):
    """Revise event or standalone text without writing a second copy of the current body."""
    event_id = None
    if events and via != 'experience-rewrite':
        event_id = events.event_for_memory(memory_id)
    elif events and (event := events.event_row_for_memory(memory_id)) and event.get('status') != 'merged':
        event_id = event['event_id']
    if event_id:
        status = events.revise(event_id, text, title, seen=seen, why=reason, why_remembered=why, merge_sources=sources,
                               source=source, source_key=source_key)
        return status, event_id, None
    if not sources and seen.strip() == text:
        if title or why:
            text = None  # Metadata-only; the transaction still checks the seen body.
        elif memory.content_for(memory_id) == seen:
            return 'unchanged', None, None
    fields = {'bucket_id': memory_id, 'content': text, 'edit_reason': reason,
              '_seen_bodies': {memory_id: seen, **(sources or {})}, 'archive_raw': archive_raw}
    if expected_sha:
        fields['expected_sha256'] = expected_sha
    if source and source.get('versions'):
        fields['_source_versions'] = source['versions']
        if source_key:
            fields['_revision'] = {'source_key': source_key, 'source': {k: v for k, v in source.items() if k != 'versions'}}
    fields.update((k, v) for k, v in (('title', title), ('why_remembered', why)) if v)
    return 'revised', None, memory.call('trace_mem', fields, via=via)


class Memory(RecallLifecycle):
    def __init__(self, cfg, store, budget, model, *, runtime_monitor=None):
        self.cfg, self.store, self.budget, self.model = cfg, store, budget, model
        try:
            self.brain_authority = attach_authority(cfg, store)
        except Exception as exc:
            raise UserError('Brain 记忆启动失败：%s' % exc) from exc
        try:
            migrate_role(store, cfg.id)
        except Exception as exc:
            raise UserError('事件附账本迁移失败，已停止；原文件仍保留：%s' % exc) from exc
        self.runtime_monitor = runtime_monitor
        memory_dir(store.root, cfg.id)
        self.diagnostics = f'{cfg.id}/memory/_agent/diagnostics.jsonl'
        self.delete_asked = None
        self.reverify_relationship_evidence = None
        self.recovered_chat_changes = False
        if budget is not None:
            budget.reconcile_unsettled({'ombre-model-estimate', 'embedding-estimate', 'memory-extraction'})
        self.mutex = threading.RLock()
        self._fingerprint_key = prepare_write_receipts(self)
        self.messages, self._turn_local = queue.Queue(), threading.local()
        self._init_recall(cfg, store)
        try:
            self.opening = self._read_opening_rows()
        except Exception as exc:
            raise UserError('开场记忆读取失败，请保留记忆库后重开。') from exc
        self._retire_legacy_shadow()

    def _read_opening_rows(self):
        with BrainRead(self.brain_authority.db_path) as reader:
            return reader.opening_rows()

    def event_memory(self, model=None):
        config = self.cfg.memory or {}
        settings = config.get('events')
        explicit = isinstance(settings, dict)
        if not explicit and config.get('experience') is None:
            return None
        with self.mutex:
            if not hasattr(self, '_event_memory'):
                from veil.brain.event_memory import EventMemory

                sidecar = Sidecar(self.store, self.cfg.id, self.budget.clock)

                def daily_cap():
                    exp = (self.cfg.memory or {}).get('experience')
                    fallback = load_experience_settings(exp)['daily_budget_cny'] if exp is not None else None
                    return experience_cap(self.store, f'{self.cfg.id}/experience-memory.json', fallback)
                self._event_memory = EventMemory(
                    self, settings, model=(model if model is not None else self.model)
                    if explicit and settings.get('enabled', True) else None, sidecar=sidecar,
                    budget=self.budget, cost_category='experience_memory', daily_cap=daily_cap)
                self._event_memory.locked = sidecar.locked
                if (self.store.root / self.cfg.id / 'chat.jsonl').is_file():
                    self.recovered_chat_changes = self._event_memory.retire_chat_drafts(None)
                    if self.recovered_chat_changes and self.reverify_relationship_evidence:
                        self.reverify_relationship_evidence()
            return self._event_memory

    def __enter__(self):
        return self

    def __exit__(self, *_):
        if getattr(self, 'judge', None) is not None:
            self.judge.close()
        if (embedder := getattr(self, '_embedder', None)) is not None and hasattr(embedder, 'close'):
            embedder.close()

    # ---------- Storage read / write & unified active search ----------

    def write_fingerprint(self, args):
        payload = json.dumps(args, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        return hmac.new(self._fingerprint_key, payload.encode('utf-8'), hashlib.sha256).hexdigest()

    def search(self, query, *, limit=8, date_from='', date_to='', use_vectors=True):
        try:
            results, _ = search_brain(self, self.brain_authority.db_path, query or '', limit or 8,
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
            legacy = (self.write_fingerprint({k: v for k, v in args.items() if k not in ('link_to', 'meaning')})
                      if name == 'hold' and ('link_to' in args or 'meaning' in args)
                      else self.write_fingerprint({k: v for k, v in args.items() if k != '_panel_edit'})
                      if name == 'trace_mem' and args.get('_panel_edit') is False else None)
            reply, seq, op_id = authority.call(name, args, embedder=embedder, via=via,
                                               if_current=chat_source_guard(self, args.get('_source_versions')),
                                               claim=(op_id, self.write_fingerprint(args), legacy))
            authority.acknowledge(seq, op_id)
        except Exception as exc:
            self.tool_failure(name, exc, getattr(exc, 'operation_id', op_id))
            raise
        if self.runtime_monitor is not None:
            self.runtime_monitor.observe_memory({'code': 'memory_operation_verified', 'operation_id': op_id})
        return reply

    def _brain_read(self, fn, default=None, *, on_error=None):
        if (authority := getattr(self, 'brain_authority', None)) is None:
            return default
        try:
            with BrainRead(authority.db_path) as reader:
                return fn(reader)
        except Exception as exc:
            if on_error is not None:
                on_error(exc)
            return default

    def title_for(self, memory_id):
        return self._brain_read(lambda r: r.title(memory_id))

    def content_for(self, memory_id):
        return self._brain_read(lambda r: r.body(memory_id))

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

    @property
    def replacing_ids(self):
        return getattr(self._turn_local, 'omitted', frozenset())

    def _notice_once(self, key, text):
        if (seen := getattr(self._turn_local, 'seen', None)) is None:
            seen = self._turn_local.seen = set()
        if key not in seen:
            seen.add(key)
            self.messages.put(text)

    def refresh_visibility(self, memory_id):
        return memory_id in self.visible_records((memory_id,), visibility_only=True)

    def chat_draft_ids(self, message_ids):
        try:
            with BrainRead(self.brain_authority.db_path) as reader:
                return {mid for _, _, mid, _, _ in brain_events.chat_drafts(reader.connection, message_ids) if mid}
        except (OSError, sqlite3.Error) as exc:
            raise UserError('无法核对旧回复关联的经历，已保留原回复。') from exc

    @contextmanager
    def without_chat_drafts(self, message_ids):
        previous = self.replacing_ids
        self._turn_local.omitted = previous | self.chat_draft_ids(message_ids)
        try:
            yield
        finally:
            self._turn_local.omitted = previous

    def _visible_rows(self, ids, rows):
        if not ids:
            return set()
        visible = {k for k, row in (rows or {}).items() if recall_visible(row)}
        if rows is None:
            self._notice_once('visibility', 'Memory visibility could not be confirmed; affected memories were withheld this turn.')
        return visible - self.replacing_ids

    def experience_candidates(self, keys, *, events):
        if not keys:
            return {}

        def read(reader):
            reader.connection.execute('BEGIN')
            if not (candidates := reader.experience_candidates(keys, events=events)):
                return {}
            chains = reader.experience_links(candidates, chains=True)
            neighbours = reader.memories((k for ch in chains.values() for k in ch[1:]), visibility_only=True)
            offers = {}
            for key, row in candidates.items():
                if not recall_visible(row) or row['locked'] or not (body := row['body']):
                    continue
                event = None
                if row['event_id']:
                    event = json_load(row['event_json'] or '{}', None)
                    if not isinstance(event, dict):
                        continue
                    event.update(event_id=row['event_id'], status=row['event_status'], story=row['event_story'])
                    if is_retired(event) or story_edited_after_save(row['lan_edited'], event):
                        continue
                stages = [{'id': o, 'title': neighbours[o]['title'] or neighbours[o]['name'] or ''}
                          for o in chains[key][1:] if recall_visible(neighbours.get(o))]
                item = {'id': key, 'title': row['title'] or row['name'] or '', 'written': '', 'text': body,
                        'whole': True, 'rewritten_times': row['versions'], 'full_chars': len(body), 'stages': stages[:4]}
                if event:
                    item.update(event_id=event['event_id'], written=event.get('last_saved_at') or '',
                                stage_count=event.get('stage_count'), story_pending=bool(event.get('story_pending')),
                                whole=not (bool(event.get('story_pending')) or body.split() != (event.get('story') or '').split()))
                offers[key] = item
            return offers

        return self._brain_read(read, default={}, on_error=lambda exc: self.retrieval_failure('experience_candidates', exc))

    def visible_records(self, ids, *, visibility_only=False):
        ids = tuple(dict.fromkeys(ids))
        if not ids:
            return {}
        rows = self._brain_read(lambda r: r.memories(ids, visibility_only=visibility_only))
        visible = self._visible_rows(ids, rows)
        return {k: rows[k] for k in ids if k in visible and (visibility_only or rows[k]['body'] is not None)}

    @staticmethod
    def _visibility_reason(row):
        if row is None:
            return 'missing'
        if row.get('type') == 'archived' or row.get('bucket') == 'archive':
            return 'archived'
        if row.get('is_tombstone'):
            return 'tombstone'
        return 'deleted' if (row.get('is_deleted') or row.get('delete_pending')) else 'unavailable'

    def _log_failure(self, code, exc, **fields):
        name = type(exc).__name__
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,79}', name):
            name = 'UnknownError'
        error = getattr(exc, 'code', None)
        if error in ('connection', 'tool', 'unknown', 'timeout', 'closed'):
            fields['error_code'] = error
        try:
            self.store.append(self.diagnostics, {'time': self.budget.clock(), 'code': code, 'error_type': name, **fields})
        except Exception:
            pass
        return name, fields.get('error_code')

    def tool_failure(self, tool, exc, operation_id=None):
        _, error_code = self._log_failure('memory_tool_failed', exc, tool=tool)
        if self.runtime_monitor and tool in {'hold', 'trace_mem', 'recall'}:
            try:
                self.runtime_monitor.observe_memory({
                    'code': 'memory_operation_not_sent' if getattr(exc, 'not_sent', False) is True else 'memory_operation_failed',
                    'tool': tool, 'error_code': error_code or 'unknown', 'operation_id': operation_id,
                })
            except Exception:
                pass

    def retrieval_failure(self, stage, exc):
        error_type, error_code = self._log_failure('retrieval_failed', exc, stage=stage)
        self._notice_once(
            'retrieval-failed',
            f'Memory retrieval partly failed at {stage} ({error_type}' + (f'/{error_code}' if error_code else '') + '); '
            + 'unavailable content was not treated as memory. '
            'See memory/_agent/diagnostics.jsonl; it contains no chat content or keys.')

    def embedder(self):
        if getattr(self, '_embedder', None) is None:
            self._embedder = brain_retrieval.QueryEmbedder(self.cfg, self.budget)
        return self._embedder

    def refresh_opening(self):
        self.opening = []
        try:
            self.opening = self._read_opening_rows()
        except Exception as exc:
            self.retrieval_failure('opening', exc)

    def notices(self):
        result = []
        while not self.messages.empty():
            result.append(self.messages.get_nowait())
        return result

    @staticmethod
    def created_id(text):
        if not (match := re.search(r'(?:新建|feel|合并|钉选)→([\w-]+)', text)):
            raise ValueError('memory save not confirmed')
        return match.group(1)

    # ---------- Erasure & slash commands ----------

    def erase(self, memory_id, *, expected_sha256=''):
        from veil.brain.recent_experiences import erase_experience_drafts
        with (
            event_write_lock(self.cfg.id),
            write_lock(self.store, self.cfg.id),
            closing(brain_writer.connect_write(self.brain_authority.db_path)) as conn,
        ):
            if expected_sha256:
                event = memory_story(conn, memory_id)
                brain_writer._check_expected_sha(conn, memory_id, expected_sha256, story=event[1] if event else None)
            if not brain_writer.confirm_delete_pending(conn, memory_id):
                return False
            erase_experience_drafts(self.store, self.cfg.id, memory_id, conn)
            brain_writer.hard_delete(conn, memory_id, 'erase after confirmed delete')
        self.release_recall((memory_id,))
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
        if text == '/memory':
            rows = self._brain_read(lambda r: r.panel_entries(limit=20, active_only=True), default=[])
            lines = [f"{it['memory_id']} | {it['time']} | {it['title']}" for it in rows] or ['还没有保存任何记忆。']
            return '\n'.join([*lines, '删除：/delete 编号，再按提示确认。'])
        command, _, key = text.partition(' ')
        if command in ('/forget', '/restore'):
            return '隐藏功能已取消；不想要的记忆请用 /delete 编号 删除。'
        key, confirmed = key.strip(), False
        if command == '/delete' and key.endswith(' 确认'):
            key = key[:-3].strip()
            confirmed = key == self.delete_asked
        if command != '/delete':
            return '没有这个记忆编号；输入 /memory 查看。'
        entry = self._brain_read(lambda r: r.memory(key))
        if not entry or entry.get('is_deleted') or entry.get('is_tombstone'):
            return '没有这个记忆编号；输入 /memory 查看。'
        title = entry.get('title') or entry.get('name') or key
        retry = self._brain_read(lambda r: r.confirmed_delete_pending(key), default=False)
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
