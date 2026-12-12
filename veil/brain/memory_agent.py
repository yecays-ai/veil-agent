"""Brain memory facade: recall, pages, events and write reconciliation."""
from decimal import Decimal
import hashlib
import hmac
import json
import os
from pathlib import Path
import queue
import random
import re
import threading
import time
import uuid

from veil import prompts

from veil.brain.recall.recall_delivery import RecallDelivery
from veil.core.agent_types import UserError
from veil.brain.recall.brain_retrieval import load_settings as retrieval_settings, search_text as brain_retrieval_search
from veil.brain.recall.recall_judge import JudgeFailed
from veil.brain.storage.brain_authority import (plan_vector_billing, reconcile_write_ledger,
                                                settle_vector_billing, settle_vector_failure)

RECALL_DIAGNOSTICS_KEEP = 200


def memory_dir(root, character):
    if not re.fullmatch(r'[a-z0-9][a-z0-9_-]*', character):
        raise ValueError('invalid character')
    root = Path(root).resolve()
    directory = root / character / 'memory'
    if directory.resolve() != directory or not directory.is_relative_to(root):
        raise ValueError('memory directory redirects outside its role')
    return directory


class MemoryToolError(RuntimeError):
    """Safe diagnostic codes, never server text, credentials or memory contents."""
    def __init__(self, code):
        self.code = code
        messages = {
            'connection': 'The memory connection is unavailable; the safe read still failed after reconnect, so try again later.',
            'tool': 'The memory service rejected this tool call; it was not retried.',
            'unknown': 'The memory operation outcome is unconfirmed; it was not retried, so verify its state before repeating changes.',
            'timeout': 'The memory call timed out with an unconfirmed result; check its state before retrying.',
            'closed': 'The memory connection is closed; this operation was not submitted.',
        }
        super().__init__(messages[code])


class _QueryVectorCapture:
    """Proxy that keeps ``embedder.embed()`` and records the query vector.

    Brain retrieval calls ``.embed()`` on a provider object. A bare function wrapper is not
    an embedder: retrieval raises TypeError before the real embedding runs, so leisure
    association never sees the vector and the keyword fallback records the wrong error.
    """

    def __init__(self, inner, remember):
        self._inner = inner
        self._remember = remember

    def embed(self, text):
        method = getattr(self._inner, 'embed', None)
        vector = method(text) if callable(method) else self._inner(text)
        if vector is not None:
            self._remember(vector)
        return vector

    def __getattr__(self, name):
        return getattr(self._inner, name)


_RESULT_IDS_MARKER = '=== brain:result-ids ==='


def _split_result_ids(text):
    """Split rendered search text into (clean_body, explicit_bucket_ids_or_None)."""
    if not text:
        return '', None
    head, marker, tail = text.rpartition(_RESULT_IDS_MARKER)
    if not marker:
        return text, None
    match = re.match(r'\s*```json\s*(\{.*?\})\s*```\s*$', tail, re.S)
    if not match:
        return text, None
    try:
        ids = json.loads(match.group(1)).get('bucket_ids')
    except (ValueError, AttributeError):
        return text, None
    if not isinstance(ids, list) or not all(isinstance(item, str) for item in ids):
        return text, None
    return (head[:-2] if head.endswith('\n\n') else head), ids


def blocks(text):
    clean, _ = _split_result_ids(text)
    matches = list(re.finditer(r'\[bucket_id:([\w-]+)\]', clean))
    return [(m.group(1), clean[m.start():matches[i + 1].start() if i + 1 < len(matches) else len(clean)])
            for i, m in enumerate(matches)]


def ordinary_hits(text, limit=3):
    clean, allowed = _split_result_ids(text)
    if allowed is not None:
        allowed_set = set(allowed)
        matches = [m for m in re.finditer(r'(?:^|\n\n)\[bucket_id:([\w-]+)\]', clean)
                   if m.group(1) in allowed_set]
        found = {}
        for i, m in enumerate(matches):
            start = m.start() + (2 if clean[m.start():m.start() + 2] == '\n\n' else 0)
            end = matches[i + 1].start() if i + 1 < len(matches) else len(clean)
            found.setdefault(m.group(1), clean[start:end])
        return [(key, found[key]) for key in allowed[:limit] if key in found]
    return blocks(clean)[:limit]


# Extra search hits asked for beyond the three slots, so archived or hidden ones can be dropped without emptying a slot.
SEARCH_SPARE_HITS = 5
ERASE_NOTE = '记忆文件和程序保存的旧版本都已从硬盘抹掉。'


class Memory(RecallDelivery):
    # Ticket 419: the request builder may defer the memory budget to finish_recall. Explicit marker
    # so test doubles (SimpleNamespace/Mock) keep the old one-call path instead of being treated as
    # a real budgeter just because getattr creates an attribute.
    budgets_recall = True

    def __init__(self, cfg, store, budget, model, *, runtime_monitor=None):
        self.cfg, self.store, self.budget, self.model = cfg, store, budget, model
        from veil.brain.storage.brain_authority import attach_authority
        from veil.brain.storage.brain_store import BrainStore
        from veil.brain.storage.brain_migrate import migrate_role, unhide_legacy_rows
        try:
            self.brain_authority = attach_authority(cfg, store)
        except Exception as exc:
            raise UserError('Brain 记忆启动失败：%s' % exc) from exc
        self.store = BrainStore(store, cfg.id, self.brain_authority.db_path)
        try:
            migrate_role(store, cfg.id)
        except Exception as exc:
            raise UserError('事件附账本迁移失败，已停止；原文件仍保留：%s' % exc) from exc
        try:
            unhide_legacy_rows(store, cfg.id)
        except Exception as exc:
            raise UserError('P3-3 可见性迁移失败，已停止：%s' % exc) from exc
        self.runtime_monitor = runtime_monitor
        role_dir = memory_dir(store.root, cfg.id)
        self.path = f'{cfg.id}/memory/_agent/state.jsonl'
        self.diagnostics = f'{cfg.id}/memory/_agent/diagnostics.jsonl'
        self.write_reconciliation = f'{cfg.id}/memory/_agent/write-reconciliation.jsonl'
        self.write_fingerprint_key = role_dir / '_agent' / 'write-reconciliation.key'
        self._fingerprint_key = self._load_fingerprint_key()
        self.delete_asked = None  # number shown by /delete, waiting for its 确认
        states = store.read(self.path)
        if budget is not None:
            budget.reconcile_unsettled({'ombre-model-estimate', 'embedding-estimate',
                                        'memory-extraction'})
        try:
            self.state = states[-1]['state'] if states else {'entries': {}, 'sources': {}}
            if not isinstance(self.state, dict):
                raise ValueError('invalid memory state')
            self.state.pop('cursor', None)
            self.state.pop('pending', None)
            if (not isinstance(self.state['entries'], dict)
                    or not isinstance(self.state['sources'], dict)):
                raise ValueError('invalid memory state')
        except (ValueError, TypeError, KeyError) as exc:
            raise UserError('记忆调度记录损坏，已停止；请保留记忆库，不要删记录。') from exc
        self.mutex = threading.RLock()
        self.pending_writes = []
        self._reconcile_pending_writes()
        self.messages = queue.Queue()
        self._turn_notice_local = threading.local()
        self.last_context_refs = []
        # Ticket 183: IDs Peter was shown (automatic recall or his own search), newest last.
        self.surfaced_ids = {}
        # Ticket 353: automatic-recall cooldown and rotation, by memory ID only; survives restarts.
        from veil.brain.recall.recall_rotation import Cooldown, settings as recall_settings
        self.recall_settings = recall_settings(cfg.memory)
        retrieval_raw = dict(cfg.memory.get('retrieval') or {})
        retrieval_raw['backend'] = 'brain'
        self.retrieval_settings = retrieval_settings(retrieval_raw)
        self.rotation_path = f'{cfg.id}/memory/_agent/recall-rotation.jsonl'
        try:
            saved = store.read(self.rotation_path)
        except Exception:
            saved = []  # a damaged cooldown file only means memories may return sooner
        self.rotation = Cooldown(saved[-1] if saved else None)
        self.rng = random.Random()
        self.last_context_kinds = {}
        self.last_recall_skipped = {'cooldown': 0, 'same_event': 0, 'stage_cap': 0, 'budget': 0}
        self.last_recall_marks = None
        # Ticket 419: the memories the previous turn actually injected (for an immediate follow-up)
        # and the budget report of the last finished recall.
        self.last_injected_refs = []
        self._previous_injected_refs = []
        self.last_memory_budget = None
        self._pending_recall = None
        self.bucket_details_cache = {}
        self.native_hidden = set()
        self.judge = None   # ticket 382: attached by the running app only (attach_recall_judge)
        try:
            self.opening = self.call('breath', {})
        except Exception as exc:
            raise UserError('开场记忆读取失败，请保留记忆库后重开。') from exc
        self.persist()
        erased = self.erase_deleted()
        if erased:
            self.messages.put(f'已彻底抹掉 {len(erased)} 条之前删除的记忆。')


    def __enter__(self):
        return self

    def __exit__(self, *_):
        if getattr(self, 'judge', None) is not None:
            self.judge.close()
        embedder = getattr(self, '_embedder', None)
        if embedder is not None and hasattr(embedder, 'close'):
            embedder.close()

    def persist(self):
        # Only the newest snapshot is kept (ticket 092); older ones held copies of erased memories.
        self.store.replace(self.path, {'state': self.state})

    def _load_fingerprint_key(self):
        """Keep the dedupe secret out of the readable operation ledger."""
        self.write_fingerprint_key.parent.mkdir(parents=True, exist_ok=True)
        try:
            key = self.write_fingerprint_key.read_bytes()
        except FileNotFoundError:
            key = os.urandom(32)
            try:
                with self.write_fingerprint_key.open('xb') as handle:
                    handle.write(key)
                try:
                    os.chmod(self.write_fingerprint_key, 0o600)
                except OSError:
                    pass
            except FileExistsError:
                key = self.write_fingerprint_key.read_bytes()
        if len(key) != 32:
            raise ValueError('invalid write reconciliation key')
        return key

    def write_fingerprint(self, args):
        """Local duplicate guard only."""
        payload = json.dumps(args, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        return hmac.new(self._fingerprint_key, payload.encode('utf-8'), hashlib.sha256).hexdigest()

    def _reconcile_pending_writes(self):
        reconcile_write_ledger(self)

    def begin_write(self, args):
        """Durably claim one local write before it reaches the store."""
        fingerprint = self.write_fingerprint(args)
        with self.mutex:
            prior = next((row for row in self.pending_writes
                          if row['fingerprint'] == fingerprint), None)
            if prior:
                return None, prior['operation_id']
            operation_id = uuid.uuid4().hex
            self.pending_writes.append({'operation_id': operation_id,
                                        'fingerprint': fingerprint, 'submitted': False})
            # Record this durable claim before writing to Brain.
            self.store.append(self.write_reconciliation, {
                'operation_id': operation_id, 'fingerprint': fingerprint, 'status': 'submitted'})
            self.pending_writes[-1]['submitted'] = True
        return operation_id, None

    def finish_write(self, operation_id, status, *, memory_id=None, error=None):
        """Close only proven outcomes; unknown results intentionally stay pending."""
        if status not in {'confirmed', 'not_submitted', 'unconfirmed'}:
            raise ValueError('invalid write status')
        row = {'operation_id': operation_id, 'status': status}
        if memory_id is not None:
            row['memory_id'] = memory_id
        if error is not None:
            row['error_type'] = self.safe_error_type(error)
            if error_code := self.safe_error_code(error):
                row['error_code'] = error_code
        # The terminal ledger event comes first.  A crash before the local
        # guard is removed is repaired from that event at next startup; doing
        # it in the opposite order could replay a committed write.
        self.store.append(self.write_reconciliation, row)
        if status in {'confirmed', 'not_submitted'}:
            with self.mutex:
                self.pending_writes = [row for row in self.pending_writes
                                       if row['operation_id'] != operation_id]

    def write_failure(self, operation_id, exc):
        # A proven local rollback or preflight rejection never committed anything; these two MCP
        # codes mean a request did not enter its operation queue.  Every other transport/service
        # failure can be after the store committed the write.
        proven_local = getattr(exc, 'not_sent', False) is True
        status = ('not_submitted' if proven_local or getattr(exc, 'code', None) in {'closed', 'connection'}
                  else 'unconfirmed')
        self.finish_write(operation_id, status, error=exc)
        return status

    def call(self, name, args, *, write_operation=None):
        authority = getattr(self, 'brain_authority', None)
        budget = getattr(self, 'budget', None)
        cfg = getattr(self, 'cfg', None)
        writes_memory = name in {'hold', 'trace'}
        try:
            reservation, meter, rate, call_embedder = plan_vector_billing(
                self, name, args, budget=budget, cfg=cfg, writes_memory=writes_memory)
        except Exception:
            if writes_memory and write_operation is not None and hasattr(self, 'finish_write'):
                self.finish_write(write_operation, 'not_submitted')
            raise
        try:
            if authority is None:
                raise MemoryToolError('closed')
            result = authority.call(name, args, embedder=call_embedder,
                                    operation_id=write_operation)
        except Exception as exc:
            settle_vector_failure(budget, reservation, meter, rate)
            if hasattr(self, 'tool_failure'):
                self.tool_failure(name, exc, write_operation)
            if writes_memory and write_operation is not None and hasattr(self, 'write_failure'):
                self.write_failure(write_operation, exc)
            raise
        if name in {'hold', 'trace'} and write_operation is not None and hasattr(self, 'finish_write'):
            try:
                memory_id = args.get('bucket_id') if name == 'trace' else self.created_id(result)
            except ValueError:
                self.finish_write(write_operation, 'unconfirmed')
                error = MemoryToolError('unknown')
                self.tool_failure(name, error, write_operation)
                raise error
            self.finish_write(write_operation, 'confirmed', memory_id=memory_id)
        settle_vector_billing(budget, reservation, meter, rate)
        return result

    def visible(self, candidates):
        with self.mutex:
            # Ticket P3-3: old state-side hidden marks no longer withhold a memory. Deletion
            # lifecycle marks still do, so a memory awaiting erase cannot leak back into recall.
            hidden = set(self.native_hidden)
            hidden |= {key for key, row in self.state['entries'].items()
                       if row.get('deleted') or row.get('delete_pending') or row.get('erased')}
            parents = set(self.state['sources'].values())
            return [(k, text) for k, text in candidates if k not in hidden and k not in parents]

    def _brain_read(self, fn, default=None, *, on_error=None):
        authority = getattr(self, 'brain_authority', None)
        if authority is None:
            return default
        from veil.brain.storage.brain_read import BrainRead
        try:
            with BrainRead(authority.db_path) as reader:
                return fn(reader)
        except Exception as exc:
            if on_error is not None:
                on_error(exc)
            return default

    def bucket_details(self, memory_id, *, refresh=False):
        """Resolve a memory title and exact body from Brain."""
        if not refresh and memory_id in self.bucket_details_cache:
            return self.bucket_details_cache[memory_id]
        def _read(reader):
            row = reader.memory(memory_id)
            return ((row.get('title') or row.get('name'), row.get('body')) if row else (None, None))
        details = self._brain_read(_read, default=(None, None))
        self.bucket_details_cache[memory_id] = details
        return details

    def title_for(self, memory_id):
        """Resolve a result's display title from Brain or local state."""
        title, _ = self.bucket_details(memory_id)
        if title:
            return title
        entry = self.state['entries'].get(memory_id)
        return str(entry['title']) if entry and entry.get('title') else None

    def content_for(self, memory_id, *, refresh=False):
        """Return exact stored content, never a rendered search snippet."""
        _, content = self.bucket_details(memory_id, refresh=refresh)
        return content

    def raw_content_for(self, memory_id):
        """Return the complete role-local Markdown record for an exact memory ID."""
        if not isinstance(memory_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', memory_id):
            return None
        return self._brain_read(lambda reader: reader.raw(memory_id), default=None)

    def deleted_for(self, memory_id):
        def _read(reader):
            row = reader.memory(memory_id)
            return bool(row and (row.get('is_deleted') or row.get('is_tombstone')))
        return self._brain_read(_read, default=False)

    def _read_event_rows(self):
        rows = self.store.read(f'{self.cfg.id}/events.jsonl')
        if not rows and getattr(self, 'brain_authority', None) is not None and getattr(self.brain_authority, 'db_path', None):
            import sqlite3
            from veil.brain.storage.brain_events import read_rows
            conn = sqlite3.connect(str(self.brain_authority.db_path), timeout=30)
            try:
                rows = read_rows(conn, 'events')
            finally:
                conn.close()
        return rows

    def _event_ledger(self):
        """Ticket 407/424: ownership read from the event ledger, rebuilt whenever the file changes.

        `unique` maps a memory to the single event that owns it, and an event's own `memory_id` always
        belongs to itself. A memory claimed by two events is deliberately absent from `unique`: without
        evidence of which story covers it, a shared old fragment keeps its own text instead of borrowing
        one arbitrary event's story. `owners` keeps every claim, for the duplicate check only.

        The ledger is a long-lived data boundary: `source_memory_ids` is accepted only as a list of
        non-empty strings, other shapes are ignored row-locally so one bad row cannot disable recall.
        A failed read is never cached as an empty ledger — it fails closed for this turn and is retried."""
        try:
            rows = self._read_event_rows()
            signature = ('brain', hashlib.sha256(json.dumps([
                (row.get('event_id'), row.get('memory_id'), row.get('source_memory_ids'),
                 row.get('status'), row.get('closed_reason'))
                for row in rows if isinstance(row, dict)], ensure_ascii=False,
                sort_keys=True).encode('utf-8')).hexdigest())
        except Exception:
            self._event_ledger_cache = None
            self._event_ledger_signature = object()
            return {'unique': {}, 'owners': {}, 'own': frozenset(), 'cold': frozenset()}
        cached = getattr(self, '_event_ledger_cache', None)
        if cached is not None and getattr(self, '_event_ledger_signature', object()) == signature:
            return cached
        claims, own, latest = {}, {}, {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            event_id = row.get('event_id')
            if not isinstance(event_id, str) or not event_id:
                continue
            latest[event_id] = row
            memory_id = row.get('memory_id')
            if isinstance(memory_id, str) and memory_id:
                own[memory_id] = event_id
                event_ids = claims.setdefault(memory_id, [])
                if event_id not in event_ids:
                    event_ids.append(event_id)
            sources = row.get('source_memory_ids')
            if not isinstance(sources, list):
                continue
            for source in sources:
                if isinstance(source, str) and source:
                    event_ids = claims.setdefault(source, [])
                    if event_id not in event_ids:
                        event_ids.append(event_id)
        unique = {memory_id: event_ids[0] for memory_id, event_ids in claims.items()
                  if len(event_ids) == 1}
        unique.update(own)
        # Phase 4 M3: a matter Peter let rest (event status closed / closed_reason finished) is cold. It is not
        # archived: automatic recall and the opening skip it, breath_search and the memory page still find it.
        finished = {event_id for event_id, row in latest.items()
                    if row.get('status') == 'closed' and row.get('closed_reason') == 'finished'}
        active = {event_id for event_id, row in latest.items()
                  if row.get('status') not in ('closed', 'merged')}
        cold = frozenset(memory_id for memory_id, event_ids in claims.items()
                         if own.get(memory_id) in finished
                         or (finished.intersection(event_ids) and not active.intersection(event_ids)))
        ledger = {'unique': unique,
                  'owners': {memory_id: frozenset(event_ids)
                             for memory_id, event_ids in claims.items()},
                  'own': frozenset(own), 'cold': cold}
        self._event_ledger_cache = ledger
        self._event_ledger_signature = signature
        return ledger

    @staticmethod
    def _imported_story_source():
        """Ticket 424: a story written by the reviewed import is the whole of its sources. A later
        model-composed story may be shorter in qualitative detail, so it never replaces a fragment."""
        try:
            from event_import import STORY_SOURCE
            return STORY_SOURCE
        except Exception:
            return 'final-import'

    def _event_stories(self):
        """Ticket 419: event_id -> {story, title, first_at} from the event ledger.

        The complete reviewed story is what automatic recall should prefer over one old fragment;
        an absent or damaged ledger only means no upgrade, never a failed recall."""
        try:
            rows = self._read_event_rows()
            signature = ('brain', hashlib.sha256(json.dumps([
                (row.get('event_id'), row.get('story'), row.get('title'),
                 row.get('story_source'), row.get('first_at'))
                for row in rows if isinstance(row, dict)], ensure_ascii=False,
                sort_keys=True).encode('utf-8')).hexdigest())
        except Exception:
            return {}
        cached = getattr(self, '_event_stories_cache', None)
        if cached and cached[0] == signature:
            return cached[1]
        stories = {}
        imported = self._imported_story_source()
        try:
            for row in rows:
                if not isinstance(row, dict) or not isinstance(row.get('event_id'), str):
                    continue
                story = row.get('story')
                if isinstance(story, str) and story.strip():
                    stories[row['event_id']] = {'story': story.strip(),
                                                'title': row.get('title') or '',
                                                'first_at': row.get('first_at') or '',
                                                'source': row.get('story_source') or '',
                                                'authoritative': (row.get('story_source') or '') == imported}
        except Exception:
            return {}
        self._event_stories_cache = (signature, stories)
        return stories

    def hidden_ids(self):
        with self.mutex:
            deleted = {key for key, row in self.state['entries'].items()
                       if row.get('deleted') or row.get('delete_pending') or row.get('erased')}
            return deleted | set(self.native_hidden) | set(self.state['sources'].values())

    def _notice_once(self, key, text):
        seen = getattr(self._turn_notice_local, 'seen', None)
        if seen is None:
            seen = self._turn_notice_local.seen = set()
        if key not in seen:
            seen.add(key)
            self.messages.put(text)

    def refresh_visibility(self, memory_id):
        """Check current Brain lifecycle metadata, never the cached body/details."""
        def _read(reader):
            row = reader.memory(memory_id)
            return bool(row and not row.get('is_tombstone')
                        and not row.get('is_deleted') and not row.get('delete_pending')
                        and row.get('bucket') in ('dynamic', 'permanent')
                        and row.get('type') != 'archived')
        allowed = self._brain_read(_read, default=None)
        with self.mutex:
            if allowed is True:
                self.native_hidden.discard(memory_id)
            else:
                self.native_hidden.add(memory_id)
                self.bucket_details_cache.pop(memory_id, None)
        if allowed is None:
            self._notice_once('visibility', 'Memory visibility could not be confirmed; affected memories were withheld this turn.')
        return allowed is True

    @staticmethod
    def safe_error_type(exc):
        error_type = type(exc).__name__
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,79}', error_type):
            return 'UnknownError'
        return error_type

    @staticmethod
    def safe_error_code(exc):
        code = getattr(exc, 'code', None)
        return code if code in {'connection', 'tool', 'unknown', 'timeout', 'closed'} else None

    def tool_failure(self, tool, exc, operation_id=None):
        """Keep autonomous and interactive tool failures query- and body-free."""
        error_code = self.safe_error_code(exc)
        try:
            row = {
                'time': self.budget.clock(), 'code': 'memory_tool_failed',
                'tool': tool, 'error_type': self.safe_error_type(exc),
            }
            if error_code:
                row['error_code'] = error_code
            self.store.append(self.diagnostics, row)
        except Exception:
            pass  # A diagnostic write must never hide the original tool failure.
        if self.runtime_monitor and tool in {'hold', 'trace', 'breath_search'}:
            try:
                not_sent = getattr(exc, 'not_sent', False) is True
                self.runtime_monitor.observe_memory({
                    'code': 'memory_operation_not_sent' if not_sent else 'memory_operation_failed',
                    'tool': tool, 'error_code': error_code or 'unknown', 'operation_id': operation_id})
            except Exception:
                pass  # Monitoring must not change the tool's original result.

    def retrieval_failure(self, stage, exc):
        """Record only a stable stage and exception class for automatic recall."""
        error_type = self.safe_error_type(exc)
        error_code = self.safe_error_code(exc)
        try:
            row = {
                'time': self.budget.clock(), 'code': 'retrieval_failed',
                'stage': stage, 'error_type': error_type,
            }
            if error_code:
                row['error_code'] = error_code
            self.store.append(self.diagnostics, row)
        except Exception:
            pass  # A diagnostic write must never make automatic recall unsafe.
        self._notice_once(
            'retrieval-failed',
            f'Memory retrieval partly failed at {stage} ({error_type}'
            + (f'/{error_code}' if error_code else '') + '); '
            + 'unavailable content was not treated as memory. '
            'See memory/_agent/diagnostics.jsonl; it contains no chat content or keys.')

    def context_visible(self, candidates, *, failure_stage=None):
        # Recheck even a previously hidden ID, so a panel unhide can take effect.
        # A failed check withholds only that candidate; it cannot authorize cached text.
        checked = []
        for key, body in candidates:
            try:
                if self.refresh_visibility(key):
                    checked.append((key, body))
            except Exception as exc:
                if failure_stage:
                    self.retrieval_failure(failure_stage, exc)
        return self.visible(checked)

    def visibility_reason(self, memory_id):
        """Why a candidate may not be shown (ticket 391); returns a code, never content."""
        def _read(reader):
            row = reader.memory(memory_id)
            if row is None:
                return 'missing'
            if row.get('type') == 'archived':
                return 'archived'
            if row.get('is_tombstone'):
                return 'tombstone'
            if row.get('is_deleted') or row.get('delete_pending'):
                return 'deleted'
            return None
        reason = self._brain_read(_read, default=None)
        if reason is not None:
            return reason
        with self.mutex:
            if memory_id in set(self.state['sources'].values()):
                return 'source'
        return 'unavailable'

    def note_budget_dropped(self, keys, reason='final_trim'):
        """Ticket 391: memories removed only because this request was too long.

        Ticket 419: also marks that the final assembled request had to cut an already-budgeted
        memory (``final_trim``), removes it from the injected refs so the next turn cannot carry a
        memory that was never sent, and keeps ``budget_dropped`` in step with ``dropped``."""
        gone = [key for key in keys if isinstance(key, str)]
        debug = getattr(self, 'last_recall_debug', None)
        if isinstance(debug, dict):
            debug['budget_dropped'] = list(dict.fromkeys(
                list(debug.get('budget_dropped') or []) + gone))
            debug['final_trim'] = reason
        dropped = set(gone)
        self.last_context_refs = [key for key in self.last_context_refs if key not in dropped]
        self.last_context_kinds = {key: value for key, value in self.last_context_kinds.items()
                                   if key not in dropped}
        self.last_injected_refs = [key for key in self.last_injected_refs if key not in dropped]
        # P6-S6-1: the final assembled request no longer contains these blocks, so the confirmed
        # delivery payload must not count them as delivered either. Only this turn's pending entry
        # is edited; a future turn builds a new one.
        with self.mutex:
            pending = getattr(self, '_pending_delivery', None)
            if isinstance(pending, dict):
                for key in ('injected_ids', 'opening_ids', 'association_ids', 'carried_ids'):
                    pending[key] = [mid for mid in (pending.get(key) or []) if mid not in dropped]

    def _association_switch_path(self):
        return f'{self.cfg.id}/recall-association.json'

    def _load_association_switches(self):
        """Read the persisted candidate-expansion switch."""
        store = getattr(self, 'store', None)
        cfg = getattr(self, 'cfg', None)
        if store is None or cfg is None:
            return {}
        try:
            raw = (Path(store.root) / self._association_switch_path()).read_text(encoding='utf-8')
            data = json.loads(raw)
            if not isinstance(data, dict):
                return {}
            out = {}
            if type(data.get('association_enabled')) is bool:
                out['association_enabled'] = data['association_enabled']
            return out
        except (OSError, ValueError):
            return {}

    def effective_recall_settings(self):
        """Current recall settings with persisted association switches applied (next-turn effective)."""
        base = dict(getattr(self, 'recall_settings', None) or {})
        overrides = self._load_association_switches()
        if overrides:
            base.update(overrides)
        return base

    def association_status(self):
        eff = self.effective_recall_settings()
        mem_cfg = getattr(getattr(self, 'cfg', None), 'memory', None) or {}
        raw_recall = mem_cfg.get('recall') if isinstance(mem_cfg.get('recall'), dict) else {}
        recall_enabled = bool(mem_cfg.get('enabled', True)) and raw_recall.get('enabled') is not False and eff.get('enabled') is not False
        enabled = bool(recall_enabled and eff.get('association_enabled', True))
        return {
            'available': True,
            'recall_enabled': recall_enabled,
            'enabled': bool(eff.get('association_enabled', True)),
            'effective_mode': 'judge' if enabled else 'disabled',
            'persistence_path': self._association_switch_path(),
        }

    def _save_association_switches(self, **updates):
        with self.mutex:
            current = self._load_association_switches()
            for key, value in updates.items():
                if key == 'association_enabled' and type(value) is bool:
                    current[key] = value
            self.store.replace(self._association_switch_path(), current)
            if isinstance(getattr(self, 'recall_settings', None), dict):
                self.recall_settings.update(current)
        return self.association_status()

    def set_association_enabled(self, enabled):
        return self._save_association_switches(association_enabled=bool(enabled))

    def bind_recall_request(self, request_id):
        """P6-S5: bind the active turn's pending delivery/rollback state to an explicit request_id."""
        req_id = str(request_id or '').strip()
        if not req_id:
            return
        with self.mutex:
            self._pending_recall_request_id = req_id
            pending = getattr(self, '_pending_delivery', None)
            if isinstance(pending, dict):
                old_key = str(pending.get('request_id') or '').strip()
                pending['request_id'] = req_id
                pending_map = getattr(self, '_pending_deliveries', None)
                if isinstance(pending_map, dict):
                    if old_key != req_id and pending_map.get(old_key) is pending:
                        pending_map.pop(old_key, None)
                    pending_map[req_id] = pending

    def save_recall_debug(self, request_id):
        """Append one read-only diagnostics row for this turn; IDs and reasons only, never text."""
        debug = getattr(self, 'last_recall_debug', None)
        if not isinstance(debug, dict):
            return
        row = {'time': self.budget.clock(), 'request_id': request_id, **debug}
        name = f'{self.cfg.id}/recall-diagnostics.jsonl'
        try:
            self.store.append(name, row)
            path = self.store.root / name
            with self.store.mutex:
                lines = path.read_bytes().splitlines(keepends=True)
                if len(lines) > RECALL_DIAGNOSTICS_KEEP + RECALL_DIAGNOSTICS_KEEP // 5:
                    temporary = path.with_suffix('.tmp')
                    temporary.write_bytes(b''.join(lines[-RECALL_DIAGNOSTICS_KEEP:]))
                    os.replace(temporary, path)
        except (OSError, UserError):
            pass

    def is_archived(self, memory_id):
        def _read(reader):
            row = reader.memory(memory_id)
            return bool(row and (row.get('type') == 'archived' or row.get('bucket') == 'archive'))
        return self._brain_read(_read, default=False)

    def is_hidden(self, memory_id):
        def _read(reader):
            row = reader.memory(memory_id)
            return bool(not row or row.get('is_tombstone') or row.get('is_deleted')
                        or row.get('delete_pending') or row.get('type') == 'archived')
        return self._brain_read(_read, default=True)

    def record_native_update(self, memory_id, content):
        """Keep the local command index in step with a lossless native update."""
        with self.mutex:
            previous = self.state['entries'].get(memory_id, {})
            entry = {'title': previous.get('title') or self.title_for(memory_id) or memory_id,
                     'time': previous.get('time') or self.budget.clock(),
                     'signature': previous.get('signature'), 'hidden': bool(previous.get('hidden')),
                     'text': content[:600], 'native': True, 'updated': self.budget.clock()}
            for flag in ('deleted', 'delete_pending'):
                if previous.get(flag):
                    entry[flag] = True
            self.state['entries'][memory_id] = entry
            self.persist()
            self.bucket_details_cache[memory_id] = (entry['title'], content)

    def embedder(self):
        if getattr(self, '_embedder', None) is None:
            from dotenv import dotenv_values
            from veil.brain.recall.recall_relevance import QueryEmbedder
            from veil.core.runtime_env import env_file
            # P2-B: read this instance's config root, never the production .env beside the code.
            key = dotenv_values(env_file(getattr(self, 'cfg', None)), interpolate=False,
                                encoding='utf-8-sig').get('EMBED_API_KEY')
            if not key or not key.strip():
                raise UserError('missing EMBED_API_KEY')
            self._embedder = QueryEmbedder(self.cfg.memory['base_url'], self.cfg.memory['model'], key.strip())
        return self._embedder

    def search_candidates(self, query, asked, *, mode='automatic', prefetched=None,
                          prefetched_timeout=None):
        """Hybrid vector + BM25 search over Brain SQLite, with local BM25 fallback.

        When the judge already started the embedding for this exact query, this method reuses
        that vector so one turn pays for one embedding call and one budget settlement.
        """
        if getattr(self, 'last_recall_debug', None) is None:
            self.last_recall_debug = {}
        settings = dict(getattr(self, 'retrieval_settings', None) or {'backend': 'brain'})
        brain_db = self.store.root / self.cfg.id / 'brain.db'
        cfg = getattr(self, 'cfg', None)
        model = str(((getattr(cfg, 'memory', None) or {}).get('model')) or '').strip()
        if not brain_db.is_file():
            self.last_recall_debug['retrieval'] = {'backend': 'brain',
                                                   'failed': 'FileNotFoundError'}
            return ''
        reservation = None
        settled_amount = Decimal(0)
        usage_tokens = None
        accounting = 'embedding-estimate'
        shared_error = ''
        embedding_wait_ms = None
        try:
            if prefetched is not None:
                wait = prefetched_timeout if prefetched_timeout and prefetched_timeout > 0 else 30.0
                wait_started = time.monotonic()
                try:
                    shared_vector = prefetched.result(timeout=wait)
                except Exception as exc:
                    shared_error = type(exc).__name__
                    raise RuntimeError('prefetched_embedding_failed') from exc
                finally:
                    embedding_wait_ms = round((time.monotonic() - wait_started) * 1000, 1)
                if shared_vector is not None:
                    # The judge already reserved and settled the embedding for this query.
                    self._turn_query_vector = shared_vector
                    text, meta = brain_retrieval_search(
                        brain_db, query, limit=asked, query_vector=shared_vector,
                        settings=settings, model=model)
                    self.last_recall_debug['retrieval'] = {
                        'backend': 'brain', 'embedding': 'shared',
                        'embedding_wait_ms': embedding_wait_ms, **meta}
                    return text
            embedder = self.embedder()
            if embedder is None:
                raise RuntimeError('embedder unavailable')
            # Keep the query vector for other consumers without a second embedding call.
            capturing = _QueryVectorCapture(
                embedder, lambda vector: setattr(self, '_turn_query_vector', vector))
            tokens = max(512, len(query.encode('utf-8')))
            rate = Decimal(str(self.cfg.memory['input_cny_per_million']))
            if getattr(self, 'budget', None) is not None:
                reservation = self.budget.estimate(
                    self.cfg.id, self.cfg.memory['model'], tokens, rate)
                settled_amount = Decimal(tokens) * rate / Decimal(1_000_000)
            try:
                text, meta = brain_retrieval_search(
                    brain_db, query, limit=asked, embedder=capturing,
                    settings=settings, model=model)
                reported = getattr(capturing, 'usage_tokens', None)
                if type(reported) is int and reported > 0:
                    amount = Decimal(reported) * rate / Decimal(1_000_000)
                    if reservation is not None and amount <= reservation[1]:
                        usage_tokens, settled_amount = reported, amount
                        accounting = 'embedding-usage'
            finally:
                # A real embedding call is charged even when
                # the retrieval behind it fails, and a missing key never reserves anything.
                if reservation is not None:
                    self.budget.settle_estimate(
                        reservation, accounting=accounting,
                        settled_amount=settled_amount, usage_tokens=usage_tokens)
            self.last_recall_debug['retrieval'] = {'backend': 'brain', **meta}
            return text
        except Exception as exc:
            self.last_recall_debug['retrieval'] = {'backend': 'brain',
                                                   'fallback': type(exc).__name__}
            if shared_error:
                self.last_recall_debug['retrieval']['embedding_wait_ms'] = embedding_wait_ms
                self.last_recall_debug['retrieval']['embedding_failure'] = shared_error
                self.last_recall_debug['retrieval']['shared_embedding'] = 'failed'
            try:
                self.store.append(self.diagnostics, {
                    'time': self.budget.clock() if getattr(self, 'budget', None) else '',
                    'code': 'brain_retrieval_fallback',
                    'error_type': type(exc).__name__})
            except Exception:
                pass
        # Vector side unavailable: fall back to the local BM25 channel and record diagnostics.
        try:
            text, meta = brain_retrieval_search(
                brain_db, query, limit=asked, embedder=None, settings=settings, model=model)
            previous = self.last_recall_debug.get('retrieval') or {}
            self.last_recall_debug['retrieval'] = {
                **previous, 'backend': 'brain', 'degraded': 'keyword_only', **meta}
            return text
        except Exception as exc:
            self.last_recall_debug['retrieval'] = {'backend': 'brain',
                                                   'failed': type(exc).__name__}
            try:
                self.store.append(self.diagnostics, {
                    'time': self.budget.clock() if getattr(self, 'budget', None) else '',
                    'code': 'brain_retrieval_unavailable',
                    'error_type': type(exc).__name__})
            except Exception:
                pass
            return ''

    def _merge_embedding_wait(self, debug, judge):
        """Record the shared embedding's real wait time in the turn diagnostics.

        judge.last_choice starts its own clock after search_candidates already consumed the same
        future, so its embedding_seconds is usually 0 on the shared path. The retrieval side measured
        the actual wait; copy it over for P4/P5 and keep the source explicit.
        """
        retrieval = debug.get('retrieval') or {}
        wait_ms = retrieval.get('embedding_wait_ms')
        if wait_ms is None:
            return
        debug['judge']['embedding_wait_ms'] = wait_ms
        try:
            judge.last_choice['embedding_wait_ms'] = wait_ms
        except Exception:
            pass

    def _recall_meta(self, keys):
        """Business metadata of the candidates from brain.db columns."""
        def _read(reader):
            metas = {}
            for key in dict.fromkeys(keys):
                row = reader.memory(key)
                if row is None:
                    metas[key] = {}
                    continue
                metas[key] = {
                    'id': row['id'], 'title': row['title'] or row['name'] or '',
                    'created': row['created'] or '', 'type': row['type'] or '',
                    'importance': row['importance'],
                    'pinned': 'true' if row['pinned'] else '',
                    'why_remembered': row.get('why_remembered') or '',
                    'last_active': row.get('last_active') or '',
                    'effective_importance': row.get('effective_importance'),
                    'dynamic_importance': row.get('dynamic_importance'),
                    'body': row['body'] or ''}
            return metas
        return self._brain_read(_read, default={})

    def _recall_vectors(self, keys):
        """Stored content vectors, read-only from Brain."""
        def _read(reader):
            all_vectors = reader.all_vectors()
            return {key: all_vectors[key] for key in keys if key in all_vectors}
        return self._brain_read(_read, default={})

    def _event_adjacency(self):
        """Ticket 365: {memory_id: ids it shares an experience with} from Peter's own link_to notes (sidecar), both
        directions. Merged-away memories are left out. A damaged sidecar only means no chains this turn."""
        from veil.brain.memory_sidecar import Sidecar
        try:
            notes = Sidecar(self.store, self.cfg.id, self.budget.clock).all()
        except Exception:
            return {}
        adjacency = {}
        for key, note in notes.items():
            if note.get('merged_into'):
                continue
            for target in note.get('links', []):
                if notes.get(target, {}).get('merged_into'):
                    continue
                adjacency.setdefault(key, set()).add(target)
                adjacency.setdefault(target, set()).add(key)
        return adjacency

    def recently_created(self, since, limit=8):
        """Ticket 368: ids of the memories created at or after `since` (a datetime), newest first."""
        from veil.brain.recall.recall_rotation import created_key
        floor = created_key(since.isoformat())
        def _read(reader):
            rows = []
            for memory_id, created in reader.connection.execute(
                    'SELECT id,created FROM memories WHERE is_deleted=0 AND is_tombstone=0'):
                key = created_key(created)
                if key[0] == 0 and key >= floor:
                    rows.append((key, memory_id))
            return [memory_id for _, memory_id in sorted(rows, reverse=True)[:limit]]
        return self._brain_read(
            _read, default=[],
            on_error=lambda exc: self.retrieval_failure('recently_created', exc),
        )

    def experience_stages(self, key):
        """Ticket 368: the other visible memories that are stages of the same experience as `key` (Peter's own
        link_to notes in both directions), nearest first. Any failure only means no stages are shown."""
        from veil.brain.recall.recall_rotation import experience_chain
        try:
            adjacency = self._event_adjacency()

            def neighbours(memory_id):
                return set(adjacency.get(memory_id, ()))

            return [member for member in experience_chain(key, neighbours)[1:]
                    if self.refresh_visibility(member) and self.visible([(member, '')])]
        except Exception as exc:
            self.retrieval_failure('experience_stages', exc)
            return []

    def _experience_directories(self, kept, metas, adjacency, size, event_of=None):
        """Ticket 365: {memory_id: one line} for each recalled memory that is one stage of a longer experience: the
        others' dates and titles, so Peter sees the whole thing instead of one slice. Hidden, archived or deleted
        stages are left out; any failure just means no line for that memory."""
        from veil.brain.recall.recall_rotation import directory_line, experience_chain
        cache = {}
        event_of = event_of or {}

        def meta_of(key):
            if key not in metas:
                metas[key] = self._recall_meta([key]).get(key, {})
            return metas[key]

        def neighbours(key):
            return set(adjacency.get(key, ()))

        lines = {}
        for key, _ in kept:
            try:
                members = experience_chain(key, neighbours)
                entries = []
                for member in members:
                    if member != key:
                        meta = meta_of(member)
                        if 'title' not in meta and 'name' not in meta:
                            continue  # no such memory record
                        if member not in cache:
                            # Brain lifecycle flags, then local state: same checks automatic recall applies.
                            cache[member] = bool(self.refresh_visibility(member)
                                                 and self.visible([(member, '')]))
                        if not cache[member]:
                            continue
                    meta = meta_of(key if member == key else member)
                    entries.append((member, meta.get('created') or '',
                                    meta.get('title') or meta.get('name') or ''))
                line = directory_line(key, entries, size, event_of.get(key, ''))
                if line:
                    lines[key] = line
            except Exception as exc:
                self.retrieval_failure('experience_directory', exc)
        return lines

    def context(self, query, *, include_opening=True, recent=None, rotate=False, wake=False,
                wake_context=None, defer=False):
        """This turn's automatic memories. `wake` selects related context for an autonomous activity.

        Ticket 419: retrieval, dedup and cooldown run here; how many memories are sent and how much
        of each is decided by ``finish_recall`` against the request's whole-round budget. With
        ``defer=True`` the request builder calls ``finish_recall`` later, once it knows how much
        space the required blocks leave. Without it this call finishes at once with no budget,
        which is what tests and the readiness probe want.
        """
        from veil.brain.recall.recall_relevance import cosine
        from veil.brain.recall.recall_rotation import excerpt, rotate as rotated, same_event
        self._turn_notice_local.seen = set()
        self.last_context_refs = []
        self.last_context_kinds = {}
        self.last_recall_skipped = {'cooldown': 0, 'same_event': 0, 'stage_cap': 0, 'budget': 0}
        self.last_recall_marks = None
        self.last_memory_budget = None
        self._pending_recall = None
        self._pending_delivery = None
        self._pending_recall_request_id = ''
        self._turn_query_vector = None
        # Ticket 391: one read-only record of where each candidate went. IDs and reasons only, never text.
        self.last_recall_debug = {'query_chars': len(query or ''), 'query_hash': hashlib.sha256(
            (query or '').encode('utf-8')).hexdigest()[:12], 'ombre': [], 'hidden': [], 'vector': [],
            'judge': {'status': 'skipped', 'candidates': 0, 'picked': []}, 'dropped': [],
            'injected': [], 'opening': [], 'budget_dropped': [], 'failure': '',
            'reused': [], 'items': [], 'budget': {},
            'relationship_base': {}, 'relevant_recall': [],
            'association': {}, 'carried': [], 'retrieval': {}, 'degraded': '',
            'lifecycle': {}}
        recall_cfg = self.effective_recall_settings()
        ret_cfg = getattr(self, 'retrieval_settings', None) or {}
        widen = (rotate or wake) and recall_cfg['rotation_candidates'] > 3
        with self.mutex:
            self.rotation.turn += 1
        self._turn_query_vector = None
        normal = []
        pool = []
        # Weak association uses the bounded importance/opening pool (already fetched and cached
        # for this conversation) so the judge sees search hits plus important memories.
        # The same query is embedded once per turn; starting it here overlaps with reading the event ledger.
        judge = (self.judge if self.judge is not None and (wake or not rotate and not widen)
                 and query.strip() else None)
        prefetched = None
        prefetched_timeout = None
        if judge is not None and judge.active():
            prefetched = judge.prefetch(query)
            prefetched_timeout = float(judge.settings['timeout_seconds']) + 1.0
        ledger = self._event_ledger()
        cold = ledger['cold']
        try:
            breath_blocks = [(key, body) for key, body in blocks(self.opening) if key not in cold]
        except Exception as exc:
            self.retrieval_failure('association_pool', exc)
            breath_blocks = []
        try:
            # Ask for spare hits so archived or hidden ones can be dropped before capping.
            # Explicit hybrid candidate_k controls hybrid search & judge's hybrid pool.
            candidate_k = int(ret_cfg.get('candidate_k', 8) or 8)
            asked = recall_cfg['rotation_candidates'] if widen else max(candidate_k, 3 + SEARCH_SPARE_HITS)
            raw = self.search_candidates(query, asked, prefetched=prefetched,
                                         prefetched_timeout=prefetched_timeout)
            normal = [(key, body) for key, body in ordinary_hits(raw, limit=asked) if key not in cold]
            self.last_recall_debug['ombre'] = [key for key, _ in normal]
            pool = self.context_visible(normal, failure_stage='recall_visibility')
            visible = {key for key, _ in pool}
            self.last_recall_debug['hidden'] = [{'id': key, 'reason': self.visibility_reason(key)}
                                                for key, _ in normal if key not in visible]
            # Ticket 419: the candidate pool stays finite (search cost), but its size is the
            # configured pool, not a hidden "at most three shown".
            normal = pool
        except Exception as exc:
            self.last_recall_debug['failure'] = 'breath_search'
            self.last_recall_debug['degraded'] = {'stage': 'retrieval',
                                                  'error': type(exc).__name__}
            self.retrieval_failure('breath_search', exc)
        # Association is candidate expansion, not a second semantic governor. The same judge sees
        # search hits and the bounded importance/opening pool and may choose any or none.
        association_added = 0
        if recall_cfg.get('association_enabled') and breath_blocks and prefetched is not None:
            seen = {key for key, _body in pool}
            association = [(key, body) for key, body in self.context_visible(
                breath_blocks, failure_stage='recall_visibility') if key not in seen]
            # Ticket 422 review: these come after the ordinary search hits, so a judge capped at
            # the plain candidate limit dropped them whenever search filled the pool first. Raise
            # the cap by their count; the model still decides whether any of them are shown.
            association_added = len(association)
            pool = pool + association
        if prefetched is not None:
            try:
                # "None fits" is an answer: nothing is filled back. Only a technical failure
                # (JudgeFailed) keeps the fallback pool for this turn.
                judge_limit = (max(3, recall_cfg['rotation_candidates']) if wake
                               else max(int(ret_cfg.get('candidate_k', 8) or 8),
                                        int(judge.settings.get('ombre_candidates', 8))))
                # Choose kwargs from the callable's signature. Catching TypeError and retrying
                # can run the judge twice after it has already spent the embedding or mutated state.
                import inspect
                legacy_limit = max(3, recall_cfg['rotation_candidates']) if wake else None
                try:
                    params = inspect.signature(judge.choose).parameters
                    var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
                except (TypeError, ValueError):
                    params, var_kw = {}, False
                choose_kwargs = {'wake': wake}
                if 'excluded' in params:
                    choose_kwargs['excluded'] = cold
                if 'embedding_wait_expired' in params:
                    choose_kwargs['embedding_wait_expired'] = (
                        self.last_recall_debug['retrieval'].get('embedding_failure') == 'TimeoutError')
                modern = var_kw or 'recent' in params
                if var_kw or 'candidate_limit' in params:
                    choose_kwargs['candidate_limit'] = ((judge_limit + association_added)
                                                        if modern else legacy_limit)
                if modern and (var_kw or 'recent' in params):
                    choose_kwargs['recent'] = recent
                if not var_kw and not params:
                    choose_kwargs['candidate_limit'] = legacy_limit
                normal = judge.choose(query, pool, prefetched, **choose_kwargs)
                self.last_recall_debug['judge'] = dict(getattr(judge, 'last_choice', {}) or {})
                self._merge_embedding_wait(self.last_recall_debug, judge)
                self.last_recall_debug['vector'] = list(self.last_recall_debug['judge'].get('vector') or [])
                # Review fix: "nothing relevant to her sentence" is an answer about related recall only.
                # It no longer vetoes a memory that surfaces on its own; the two paths are deduped below.
            except JudgeFailed as failure:
                # P6-S1 G-A12: keep the failing stage and both timings in the turn diagnostics so P4/P5
                # can tell normal-empty / embedding-timeout / model-timeout / degraded-recall apart.
                # Keep the real candidate count from last_choice: 0 would hide how many cards the
                # failed request actually carried.
                self.last_recall_debug['judge'] = dict(getattr(judge, 'last_choice', {}) or {})
                self.last_recall_debug['judge'].update({
                    'status': 'failed', 'reason': failure.reason, 'detail': failure.detail,
                    'picked': []})
                self._merge_embedding_wait(self.last_recall_debug, judge)
                self.last_recall_debug['degraded'] = {
                    'stage': 'judge', 'reason': failure.reason, 'detail': failure.detail,
                    'fallback': 'pool' if wake else 'today_pool'}
                if wake:
                    normal = list(pool)
            except Exception as exc:
                self.last_recall_debug['judge'] = dict(getattr(judge, 'last_choice', {}) or {})
                self.last_recall_debug['judge'].update({
                    'status': 'failed', 'picked': [],
                    'reason': 'unexpected', 'detail': type(exc).__name__})
                self._merge_embedding_wait(self.last_recall_debug, judge)
                self.last_recall_debug['degraded'] = {
                    'stage': 'judge', 'reason': 'unexpected', 'detail': type(exc).__name__,
                    'fallback': 'pool' if wake else 'today_pool'}
                self.retrieval_failure('recall_judge', exc)
                if wake:
                    normal = list(pool)
        kinds = {key: 'search' for key, _ in normal}
        combined = self.context_visible(normal, failure_stage='recall_visibility')
        opening_candidates = breath_blocks if include_opening else []
        opening_visible = self.context_visible(opening_candidates, failure_stage='opening_visibility')
        metas = self._recall_meta([key for key, _ in combined + opening_visible + breath_blocks])
        if wake:
            candidates = list(dict(combined).items())
        elif widen:
            candidates = rotated(list(dict(combined).items()), metas, self.rotation.last)
        else:
            candidates = list(dict(combined).items())
        vectors = (self._recall_vectors([key for key, _ in combined])
                   if recall_cfg['dedup'] else {})
        threshold = recall_cfg['dedup_similarity']

        adjacency = self._event_adjacency() if recall_cfg['directory'] else {}

        event_of, owners, own_ids = ledger['unique'], ledger['owners'], ledger['own']
        stories = self._event_stories()

        def duplicate(key, kept):
            # Ticket 407: one event is one recalled thing even if several of its stages are still separate memories.
            # Ticket 419: the stage count is no longer capped; a different stage of the same experience is a
            # different memory and the budget decides how many fit. Event-level folding only happens when the
            # event actually has a complete story to replace the stages; without one, every stage stays readable.
            # Ticket 424: an old source only folds into an event through a shared owner whose reviewed import
            # story covers it — one owner's story never hides another owner's stage, and a later model-composed
            # story never replaces a fragment (it could be shorter in qualitative detail).
            if not recall_cfg['dedup']:
                return None
            if key in own_ids:
                event_id = event_of.get(key) or ''
                if (stories.get(event_id) or {}).get('story') and any(
                        other in own_ids and event_of.get(other) == event_id for other, _ in kept):
                    return 'same_event'
            mine = owners.get(key) or frozenset()
            for other, _ in kept:
                shared = mine & (owners.get(other) or frozenset())
                if shared and any((stories.get(owner_id) or {}).get('authoritative')
                                  for owner_id in shared):
                    return 'same_event'
            if any(same_event(key, other, metas, vectors, threshold, cosine) for other, _ in kept):
                return 'same_event'
            return None

        kept = []
        sources = {}
        for key, body in candidates:
            reason = duplicate(key, kept)
            if reason:
                self.last_recall_skipped[reason] += 1
                self.last_recall_debug['dropped'].append({'id': key, 'reason': reason})
                continue
            kept.append((key, body))
            sources[key] = 'relevant' if wake else ('rotation' if widen else 'search')
            if wake:
                kinds[key] = 'relevant'
            elif widen:
                kinds[key] = 'rotation'
        self.last_recall_debug['association'] = {
            'mode': 'judge', 'candidates': len(pool),
            'picked': [key for key, _body in normal],
            'reason': 'judge_selected' if normal else 'judge_selected_none',
        }

        if not self.last_recall_debug.get('association'):
            self.last_recall_debug['association'] = {
                'candidates': 0, 'from_importance': len({key for key, _ in breath_blocks}),
                'from_drift': 0, 'picked': [], 'dropped': [],
                'reason': 'no_candidates' if not breath_blocks else 'not_applicable'}
        if opening_visible:
            pinned = [item for item in opening_visible if '核心准则' in item[1].split('\n', 1)[0]
                      or str(metas.get(item[0], {}).get('pinned', '')).lower() == 'true']
            # Ordinary opening memories already had their chance in the relevance pool.
            judged_chat = not wake and self.last_recall_debug['judge'].get('status') in ('chosen', 'empty')
            rest = [] if judged_chat else [item for item in opening_visible if item not in pinned]
            recalled_keys = {other for other, _ in kept}
            opening_shown = []
            for key, body in pinned + rotated(rest, metas, self.rotation.last):
                # A memory also recalled this turn is shown once, as the (fresher) recall.
                if key not in recalled_keys and not duplicate(key, kept + opening_shown):
                    opening_shown.append((key, body))
        else:
            pinned = []
            opening_shown = []
        pinned_keys = {key for key, _ in pinned}
        for key, _ in opening_shown:
            kinds[key] = 'opening'
        directories = (self._experience_directories(kept, metas, adjacency, recall_cfg['directory_members'],
                                                    event_of)
                       if recall_cfg['directory'] else {})
        limit = recall_cfg['excerpt_chars']

        def resolved(key, body):
            event_id = event_of.get(key) or ''
            text = body
            if event_id:
                story_row = stories.get(event_id) or {}
                story = story_row.get('story') or ''
                # Ticket 419 review: the event's current authoritative story wins whenever it exists.
                # Completeness is not a length comparison: a merged story can be shorter and still
                # contain a later correction the old fragment does not have.
                # Ticket 424: for an old source that is true only of the reviewed import story, and only
                # when exactly one event owns it — a shared fragment keeps its own text.
                if story and (key in own_ids or story_row.get('authoritative')):
                    text = f'[bucket_id:{key}]\n{story}'
            return text, event_id, text == body or (text.partition('\n')[2] == self.content_for(key))

        from veil.brain.recall.recall_budget import read_pointer
        tools = {'memory_read': 'memory_read', 'memory_timeline': 'memory_timeline'}

        blocks_out = []
        for group, entries in (('recall', kept), ('opening', opening_shown)):
            for index, (key, body) in enumerate(entries):
                text, event_id, covers_current = resolved(key, body)
                configured = excerpt(key, text, metas.get(key, {}), limit, event_id) if limit else text
                directory = directories.get(key, '')
                source = sources.get(key, 'search') if group == 'recall' else 'opening'
                priority = (0 if key in pinned_keys else 500 + index) if group == 'opening' else (
                    900 if source in ('random', 'association') else 10 + index)
                blocks_out.append({'id': key, 'group': group, 'text': configured,
                                   'priority': priority, 'source': source, 'event_id': event_id,
                                   'pointer': ' '.join(filter(None, (read_pointer(key, event_id, tools), directory))),
                                   'directory': directory, 'pinned': key in pinned_keys, 'covers_current': covers_current,
                                   'partial': configured != text, 'kind': kinds.get(key, group)})
        self.last_recall_debug['reused'] = []   # ticket 419 review: no prefix-only reuse claims
        self._pending_recall = {'blocks': blocks_out, 'include_opening': include_opening}
        if defer:
            return []
        return self.finish_recall()

    def finish_recall(self, *, space=None, history_tokens=0, protected_tokens=0, auxiliary_tokens=0,
                      calibration=0.4, request_id='', recent=(), read_tools=None):
        """Apply the whole-round budget and build this turn's memory messages.

        ``space`` is the tokens left after the required request blocks; it is split between the
        conversation, the memories and optional auxiliary context. When ``space`` is None the call
        is unbudgeted (tests, readiness probe). The recorded ``memory_used`` is measured on the
        messages that are actually returned, including the recall/opening headers, empty-group
        text, pointers and JSON escaping — not on the bare memory bodies. Returns the messages and
        records the budget and every drop, so the request builder can use ``history_allowance`` /
        ``auxiliary_allowance`` and the panel can show why a candidate was not injected.
        """
        from veil.brain.recall import recall_budget
        pending = self._pending_recall or {'blocks': [], 'include_opening': True}
        blocks_out = pending.get('blocks') or []
        include_opening = pending.get('include_opening', True)
        debug = self.last_recall_debug
        recall_head = prompts.text('memory.recall.head')
        opening_head = prompts.text('memory.opening.head')
        recall_empty = prompts.text('memory.recall.empty')
        opening_empty = prompts.text('memory.opening.empty')

        emit_empty = True

        def messages_for(recall, opening):
            if not emit_empty and not recall and not opening:
                return []
            recalled = ([{'role': 'system', 'content':
                         recall_head + '\n' + ('\n'.join(recall) or recall_empty)}]
                        if recall or emit_empty else [])
            if not include_opening:
                return recalled
            opening_messages = ([{'role': 'system', 'content':
                                 opening_head + '\n' + ('\n'.join(opening) or opening_empty)}]
                                if opening or emit_empty else [])
            return [*opening_messages, *recalled]

        overhead = recall_budget.tokens_for_messages(messages_for([], []), calibration)
        if space is not None and space < protected_tokens + overhead:
            # An empty memory notice must not displace the latest conversation.
            emit_empty = False
            overhead = 0
        if read_tools is None:
            read_tools = {'memory_read': 'memory_read', 'memory_timeline': 'memory_timeline'}
        blocks_out = recall_budget.project_blocks(blocks_out, space, protected_tokens, overhead, recent, read_tools)
        if space is None:
            selected = [dict(block, tokens=recall_budget.tokens_for(block.get('text') or '', calibration),
                             complete=not block.get('partial')) for block in blocks_out]
            dropped = []
            plan = {'reason': 'unbudgeted'}
            memory_allowance = None
            history_allowance = None
            auxiliary_allowance = None
        else:
            full_messages = messages_for(
                [item['text'] for item in blocks_out if item.get('group') == 'recall'],
                [item['text'] for item in blocks_out if item.get('group') == 'opening'])
            full_need = recall_budget.tokens_for_messages(full_messages, calibration)
            # Reserve empty notices only when they fit alongside the protected exchange.
            # Nonempty messages are measured separately, since they can be cheaper than a notice.
            memory_need = max(0, full_need - overhead)
            plan = recall_budget.split(max(0, space - overhead), history_tokens, memory_need,
                                       protected_tokens, auxiliary_tokens)
            plan['space'] = space
            plan['memory_need'] = memory_need + overhead
            plan['memory'] += overhead
            plan['fixed_overhead'] = overhead
            floor = min(max(0, space - overhead - protected_tokens),
                        recall_budget.recall_preview_cost(blocks_out, calibration))
            increase = max(0, overhead + floor - plan['memory'])
            from_history = min(increase, max(0, plan['history'] - protected_tokens))
            plan['history'] -= from_history
            plan['auxiliary'] -= increase - from_history
            memory_allowance = plan['memory'] = plan['memory'] + increase
            fit_allowance = max(0, memory_allowance - overhead)
            if full_need <= memory_allowance:
                selected = [dict(block, tokens=recall_budget.tokens_for(block['text'], calibration),
                                 complete=not block.get('partial')) for block in blocks_out]
                dropped = []
            else:
                selected, dropped = recall_budget.fit(blocks_out, fit_allowance, calibration)
            # Measure the real messages and refit until the measured size fits the memory share.
            for _ in range(3):
                recall_items = [item for item in selected if item.get('group') == 'recall']
                opening_items = [item for item in selected if item.get('group') == 'opening']
                messages = messages_for([item['text'] for item in recall_items],
                                        [item['text'] for item in opening_items])
                actual = recall_budget.tokens_for_messages(messages, calibration)
                if actual <= memory_allowance:
                    break
                fit_allowance = max(0, fit_allowance - (actual - memory_allowance) - 1)
                selected, dropped = recall_budget.fit(blocks_out, fit_allowance, calibration)
            # Last resort: every optional block obeys the same final budget.
            while actual > memory_allowance and selected:
                dropped_item = max(selected, key=lambda item: item.get('priority', 0))
                selected = [item for item in selected if item is not dropped_item]
                dropped = list(dropped) + [{'id': dropped_item['id'], 'reason': 'budget',
                                            'tokens': dropped_item.get('tokens')}]
                messages = messages_for(
                    [item['text'] for item in selected if item.get('group') == 'recall'],
                    [item['text'] for item in selected if item.get('group') == 'opening'])
                actual = recall_budget.tokens_for_messages(messages, calibration)
            auxiliary_allowance = min(max(0, int(auxiliary_tokens)), plan['auxiliary'],
                                      max(0, space - actual - protected_tokens))
            history_allowance = max(0, int(space) - actual - auxiliary_allowance)
        recall_items = [item for item in selected if item.get('group') == 'recall']
        opening_items = [item for item in selected if item.get('group') == 'opening']
        for item in selected:
            if item.get('event_id'):
                item['story'] = True
        messages = messages_for([item['text'] for item in recall_items],
                                [item['text'] for item in opening_items])
        memory_used = recall_budget.tokens_for_messages(messages, calibration)
        refs = ([item['id'] for item in opening_items] + [item['id'] for item in recall_items])
        self._previous_injected_refs = list(self.last_injected_refs)
        self.last_context_refs = list(dict.fromkeys(refs))
        self.last_context_kinds = {item['id']: item.get('kind', 'search')
                                   for item in opening_items + recall_items}
        self.last_injected_refs = [item['id'] for item in recall_items]
        existing_surfaced = set(getattr(self, 'surfaced_ids', []) or [])
        newly_surfaced = [k for k in self.last_context_refs
                          if isinstance(k, str) and k and k not in existing_surfaced]
        self.mark_surfaced(self.last_context_refs)
        req_id = str(request_id or getattr(self, '_pending_recall_request_id', '') or '').strip()
        with self.mutex:
            # Ticket 379: remember what each mark replaced, so a turn that delivers nothing can take it back.
            recall_marks = {key: self.rotation.last.get(key) for key in self.last_context_refs}
            self.last_recall_marks = recall_marks
            self.rotation.mark(self.last_context_refs)
            self._last_newly_surfaced = list(newly_surfaced)
            self._pending_recall_request_id = req_id
            pending_entry = {
                'request_id': req_id,
                'turn': self.rotation.turn,
                'injected_ids': [item['id'] for item in recall_items],
                'opening_ids': [item['id'] for item in opening_items],
                'relevant_ids': [item['id'] for item in recall_items
                                 if item.get('kind') in ('search', 'context', 'relevant', 'rotation')],
                'association_ids': [],
                'carried_ids': [item['id'] for item in recall_items if item.get('source') == 'followup'],
                'recall_marks': recall_marks,
                'newly_surfaced': list(newly_surfaced),
                'previous_injected_refs': list(self._previous_injected_refs),
                'persisted': False,
            }
            self._pending_delivery = pending_entry
            pending_map = getattr(self, '_pending_deliveries', None)
            if not isinstance(pending_map, dict):
                pending_map = {}
                self._pending_deliveries = pending_map
            pending_map[req_id] = pending_entry
            while len(pending_map) > 32:
                pending_map.pop(next(iter(pending_map)))
        if dropped:
            self.last_recall_skipped['budget'] = len(dropped)
        debug['injected'] = [item['id'] for item in recall_items]
        debug['opening'] = [item['id'] for item in opening_items]
        debug['dropped'] = list(debug.get('dropped') or []) + dropped
        debug['budget_dropped'] = [item['id'] for item in dropped if item.get('reason') == 'budget']
        debug['items'] = [{'id': item['id'], 'source': item.get('source'),
                           'tokens': item.get('tokens'), 'complete': item.get('complete'),
                           'paragraphs': item.get('paragraphs'), 'not_shown': bool(item.get('not_shown')),
                           'read_id': item['id'], 'event': item.get('event_id') or '',
                           'covers_current': item.get('covers_current', True),
                           'story': bool(item.get('story'))}
                          for item in opening_items + recall_items]
        debug['relevant_recall'] = [item['id'] for item in recall_items
                                    if item.get('kind') in ('search', 'context', 'relevant', 'rotation')]
        debug['carried'] = [item['id'] for item in recall_items
                            if item.get('source') == 'followup']
        debug['lifecycle'] = {
            'retrieved': list(debug.get('ombre') or []),
            'judged': list((debug.get('judge') or {}).get('picked') or []),
            'injected': [item['id'] for item in recall_items],
            'delivered': False,
            'rolled_back': False,
        }
        debug['budget'] = {**plan, 'memory_allowance': memory_allowance,
                           'memory_used': memory_used, 'history_allowance': history_allowance,
                           'auxiliary_allowance': auxiliary_allowance}
        self.last_memory_budget = dict(debug['budget'])
        return messages

    SURFACED_LIMIT = 40

    def mark_surfaced(self, memory_ids):
        """Remember memories Peter was shown, so hold(target_id) may extend them later."""
        with self.mutex:
            for key in memory_ids:
                if isinstance(key, str) and key:
                    self.surfaced_ids.pop(key, None)
                    self.surfaced_ids[key] = True
            while len(self.surfaced_ids) > self.SURFACED_LIMIT:
                self.surfaced_ids.pop(next(iter(self.surfaced_ids)))

    def attach_recall_judge(self, cfg, model, settings=None, warm=False):
        """Ticket 382: the running app turns the relevance judge on. Tests and tools that build a Memory never call this."""
        from veil.brain.recall.recall_judge import RecallJudge, load_settings as judge_settings
        if self.judge is not None:
            self.judge.close()
        raw = (self.cfg.memory or {}).get('recall_judge')
        self.judge = RecallJudge(self, cfg, model, settings if settings is not None else judge_settings(raw))
        if warm:
            self.judge.warm()
        return self.judge

    def refresh_opening(self):
        """Fetch a fresh opening for a new conversation, without reusing the prior one on failure."""
        self.opening = ''
        try:
            self.opening = self.call('breath', {})
        except Exception as exc:
            self.retrieval_failure('opening', exc)

    def notices(self):
        result = []
        while not self.messages.empty():
            result.append(self.messages.get_nowait())
        return result

    def record_native(self, args, text):
        """Track a memory Peter saved through hold so /memory and /delete can reach it."""
        memory_id = self.created_id(text)
        kind = re.search(r'(新建|feel|合并|钉选)→', text).group(1)
        with self.mutex:
            previous = self.state['entries'].get(memory_id, {})
            entry = {'title': args['title'][:100], 'time': self.budget.clock(), 'signature': None,
                     'hidden': bool(previous.get('hidden')), 'text': args['content'][:600], 'native': True}
            for flag in ('deleted', 'delete_pending'):
                if previous.get(flag):
                    entry[flag] = True
            self.state['entries'][memory_id] = entry
            self.persist()
            self.bucket_details_cache.pop(memory_id, None)
        return '新建' if kind in ('feel', '钉选') else kind

    @staticmethod
    def created_id(text):
        match = re.search(r'(?:新建|feel|合并|钉选)→([\w-]+)', text)
        if not match:
            raise ValueError('memory save not confirmed')
        return match.group(1)

    def _purge_rows(self, name, memory_id, scrub):
        """Rewrite one local ledger without this memory's text (Lan's explicit erase decision)."""
        path = self.store.root / name
        with self.store.mutex:
            if not path.exists():
                return
            rows = self.store.read(name)
            kept = [row for row in (scrub(row) if row.get('memory_id') == memory_id else row
                                    for row in rows) if row is not None]
            if kept == rows:
                return
            temporary = path.with_suffix(path.suffix + '.tmp')
            with temporary.open('w', encoding='utf-8', newline='\n') as handle:
                for row in kept:
                    handle.write(json.dumps(row, ensure_ascii=False) + '\n')
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)

    def _purge_experience_text(self, memory_id):
        """Erase this memory's drafts from the experience ledger; the row stays as a tombstone."""
        def scrub(row):
            kept = dict(row)
            for key in ('text', 'title', 'draft', 'seen'):
                if key in kept:
                    kept[key] = ''
            if 'items' in kept:
                kept['items'] = []
            return kept
        self._purge_rows(f'{self.cfg.id}/experience-memory.jsonl', memory_id, scrub)

    def erase(self, memory_id):
        """Physically remove a deleted memory and VEIL's own copies of its text."""
        from veil.brain.storage.brain_lock import write_lock
        import sqlite3
        from veil.brain.storage import brain_writer
        with write_lock(self.store, self.cfg.id):
            connection = sqlite3.connect(str(self.brain_authority.db_path), timeout=30)
            try:
                brain_writer.hard_delete(connection, memory_id, 'erase after confirmed delete')
            finally:
                connection.close()
        # The experience ledger keeps complete drafts of the story; erase them too.
        self._purge_experience_text(memory_id)
        with self.mutex:
            previous = self.state['entries'].get(memory_id, {})
            self.state['entries'][memory_id] = {
                'time': previous.get('time') or self.budget.clock(), 'title': '',
                'hidden': True, 'deleted': True, 'erased': True}
            self.persist()
            self.bucket_details_cache.pop(memory_id, None)
            self.rotation.forget(memory_id)
        self._save_rotation()
        return True

    def erase_deleted(self):
        """Erase memories deleted before ticket 091, once each."""
        with self.mutex:
            pending = [key for key, row in self.state['entries'].items()
                       if row.get('deleted') and not row.get('delete_pending') and not row.get('erased')]
        return [key for key in pending if self.erase(key)]

    def command(self, text):
        with self.mutex:
            if text == '/memory':
                rows = sorted(((k, v) for k, v in self.state['entries'].items() if not v.get('deleted')),
                              key=lambda row: row[1]['time'], reverse=True)[:20]
                lines = [f'{k} | {v["time"]} | {v["title"]}' for k, v in rows]
                if not rows:
                    lines.append('还没有保存任何记忆。')
                lines.append('删除：/delete 编号，再按提示确认。')
                return '\n'.join(lines)
            command, _, key = text.partition(' ')
            if command in ('/forget', '/restore'):
                return '隐藏功能已取消；不想要的记忆请用 /delete 编号 删除。'
            key = key.strip()
            confirmed = False
            if command == '/delete' and key.endswith(' 确认'):
                key = key[:-3].strip()
                confirmed = key == self.delete_asked
            entry = self.state['entries'].get(key)
            retry = bool(entry and entry.get('deleted') and entry.get('delete_pending') and command == '/delete')
            if entry is None or (entry.get('deleted') and not retry):
                return '没有这个记忆编号；输入 /memory 查看。'
            return self.delete(key, entry, confirmed or retry)

    def delete(self, key, entry, confirmed):
        title = entry['title']
        if not confirmed:
            self.delete_asked = key
            return (f'要删除这条记忆吗：{key} | {title}\n'
                    f'确认请输入：/delete {key} 确认。删除后它不再出现在 /memory 里，也不再被想起，'
                    f'也不能恢复：记忆文件和程序保存的旧版本会从硬盘抹掉。')
        self.delete_asked = None
        entry['hidden'] = entry['deleted'] = entry['delete_pending'] = True
        self.persist()  # Fail closed: it is already out of recall even if the delete fails.
        try:
            self.call('trace', {'bucket_id': key, 'delete': True})
        except Exception:
            return (f'这次没能确认记忆库的删除；这条已经标记为删除，不会被想起，也不能恢复。'
                    f'可稍后再输入 /delete {key} 重试。')
        entry.pop('delete_pending', None)
        self.persist()
        self.erase(key)
        self.messages.put(f'🗑 {self.cfg.name} 的记忆已删除：{title[:40]}')
        return f'已删除：{title}。不能恢复。{ERASE_NOTE}'
