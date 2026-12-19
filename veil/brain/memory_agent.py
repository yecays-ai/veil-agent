"""Brain memory facade: recall, pages, events and write reconciliation."""
import hashlib
import hmac
import json
import os
from pathlib import Path
import queue
import random
import re
import threading
import uuid

from veil.brain.memory_lookup import MemoryCandidateMixin
from veil.brain.recall.recall_delivery import RecallDelivery
from veil.core.agent_types import UserError
from veil.brain.recall.brain_retrieval import load_settings as retrieval_settings
from veil.brain.storage.brain_authority import (plan_vector_billing, reconcile_write_ledger,
                                                settle_vector_billing)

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


ERASE_NOTE = '记忆文件和程序保存的旧版本都已从硬盘抹掉。'


class Memory(RecallDelivery, MemoryCandidateMixin):
    # Ticket 419: the request builder may defer the memory budget to finish_recall. Explicit marker
    # so test doubles (SimpleNamespace/Mock) keep the old one-call path instead of being treated as
    # a real budgeter just because getattr creates an attribute.
    budgets_recall = True

    def __init__(self, cfg, store, budget, model, *, runtime_monitor=None):
        self.cfg, self.store, self.budget, self.model = cfg, store, budget, model
        from veil.brain.storage.brain_authority import attach_authority
        from veil.brain.storage.brain_migrate import migrate_role
        try:
            self.brain_authority = attach_authority(cfg, store)
        except Exception as exc:
            raise UserError('Brain 记忆启动失败：%s' % exc) from exc
        try:
            migrate_role(store, cfg.id)
        except Exception as exc:
            raise UserError('事件附账本迁移失败，已停止；原文件仍保留：%s' % exc) from exc
        self.runtime_monitor = runtime_monitor
        role_dir = memory_dir(store.root, cfg.id)
        self.diagnostics = f'{cfg.id}/memory/_agent/diagnostics.jsonl'
        self.write_reconciliation = f'{cfg.id}/memory/_agent/write-reconciliation.jsonl'
        self.write_fingerprint_key = role_dir / '_agent' / 'write-reconciliation.key'
        self._fingerprint_key = self._load_fingerprint_key()
        self.delete_asked = None  # number shown by /delete, waiting for its 确认
        if budget is not None:
            budget.reconcile_unsettled({'ombre-model-estimate', 'embedding-estimate',
                                        'memory-extraction'})
        self.mutex = threading.RLock()
        self.pending_writes = []
        self._reconcile_pending_writes()
        self.messages = queue.Queue()
        self._turn_notice_local = threading.local()
        self._pending_deliveries = {}
        self._pending_recall_request_id = ''
        self.last_context_refs = []
        # Ticket 183: IDs Peter was shown (automatic recall or his own search), newest last.
        self.surfaced_ids = {}
        # Ticket 353: automatic-recall cooldown and rotation, by memory ID only; survives restarts.
        from veil.brain.recall.recall_rotation import Cooldown, settings as recall_settings
        self.recall_settings = recall_settings(cfg.memory)
        self.retrieval_settings = retrieval_settings(cfg.memory.get('retrieval'))
        self.rotation_path = f'{cfg.id}/memory/_agent/recall-rotation.jsonl'
        try:
            saved = store.read(self.rotation_path)
        except Exception:
            saved = []  # a damaged cooldown file only means memories may return sooner
        self.rotation = Cooldown(saved[-1] if saved else None)
        self.rng = random.Random()
        self.last_context_kinds = {}
        self.last_recall_marks = None
        self._last_newly_surfaced = []
        # Ticket 419: the memories the previous turn actually injected (for an immediate follow-up)
        # and the budget report of the last finished recall.
        self.last_memory_budget = None
        self._pending_recall = None
        self.bucket_details_cache = {}
        self.native_hidden = self._brain_read(lambda reader: reader.hidden_lifecycle_ids(), default=set())
        self.judge = None   # ticket 382: attached by the running app only (attach_recall_judge)
        try:
            self.opening = self.brain_authority.opening_rows()
        except Exception as exc:
            raise UserError('开场记忆读取失败，请保留记忆库后重开。') from exc
        self._retire_legacy_shadow()

    def event_memory(self, model=None):
        """One event service, model and expense cap for this role."""
        config = self.cfg.memory or {}
        settings = config.get('events')
        if not isinstance(settings, dict) or not settings.get('enabled'):
            return None
        with self.mutex:
            if not hasattr(self, '_event_memory'):
                from veil.brain.event_memory import EventMemory
                from veil.brain.experience_memory import experience_cap, load_settings
                from veil.brain.memory_sidecar import Sidecar

                sidecar = Sidecar(self.store, self.cfg.id, self.budget.clock)
                def daily_cap():
                    experience = (self.cfg.memory or {}).get('experience')
                    fallback = (load_settings(experience)['daily_budget_cny']
                                if experience is not None else None)
                    return experience_cap(self.store, f'{self.cfg.id}/experience-memory.json', fallback)

                self._event_memory = EventMemory(
                    self, settings, model=model if model is not None else self.model, sidecar=sidecar,
                    budget=self.budget, cost_category='experience_memory',
                    daily_cap=daily_cap)
                self._event_memory.locked = sidecar.locked
            return self._event_memory

    def __enter__(self):
        return self

    def __exit__(self, *_):
        if getattr(self, 'judge', None) is not None:
            self.judge.close()
        embedder = getattr(self, '_embedder', None)
        if embedder is not None and hasattr(embedder, 'close'):
            embedder.close()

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

    def call(self, name, args, *, write_operation=None, search_rows=False):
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
            result = authority.call(name, args, embedder=call_embedder, operation_id=write_operation,
                                    **({'search_rows': True} if search_rows else {}))
        except Exception as exc:
            if hasattr(self, 'tool_failure'):
                self.tool_failure(name, exc, write_operation)
            if writes_memory and write_operation is not None and hasattr(self, 'write_failure'):
                self.write_failure(write_operation, exc)
            raise
        finally:
            settle_vector_billing(budget, reservation, meter, rate)
        if name in {'hold', 'trace'} and write_operation is not None and hasattr(self, 'finish_write'):
            try:
                memory_id = args.get('bucket_id') if name == 'trace' else self.created_id(result)
            except ValueError:
                self.finish_write(write_operation, 'unconfirmed')
                error = MemoryToolError('unknown')
                self.tool_failure(name, error, write_operation)
                raise error
            self.finish_write(write_operation, 'confirmed', memory_id=memory_id)
        return result

    def visible(self, candidates):
        with self.mutex:
            return [(key, text) for key, text in candidates if key not in self.native_hidden]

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
        return self.bucket_details(memory_id)[0]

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
            return reader.tombstoned(memory_id) or bool(row and (row.get('is_deleted') or row.get('is_tombstone')))
        return self._brain_read(_read, default=False)

    def _event_ledger(self, rows):
        """Ticket 407/424: ownership read from the event ledger, rebuilt whenever the file changes.

        `unique` maps a memory to the single event that owns it, and an event's own `memory_id` always
        belongs to itself. A memory claimed by two events is deliberately absent from `unique`: without
        evidence of which story covers it, a shared old fragment keeps its own text instead of borrowing
        one arbitrary event's story. `owners` keeps every claim, for the duplicate check only.

        The ledger is a long-lived data boundary: `source_memory_ids` is accepted only as a list of
        non-empty strings, other shapes are ignored row-locally so one bad row cannot disable recall.
        A failed read is never cached as an empty ledger — it fails closed for this turn and is retried."""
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
        return ledger

    def _event_stories(self, rows):
        stories = {}
        imported = 'final-import'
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
        return stories

    def hidden_ids(self):
        return set(self.native_hidden)

    def _notice_once(self, key, text):
        seen = getattr(self._turn_notice_local, 'seen', None)
        if seen is None:
            seen = self._turn_notice_local.seen = set()
        if key not in seen:
            seen.add(key)
            self.messages.put(text)

    def refresh_visibility(self, memory_id):
        """Check current Brain lifecycle metadata, never the cached body/details."""
        return memory_id in self._visible_memory_ids((memory_id,))

    def _visible_memory_ids(self, ids, *, failure_stage=None):
        def error(exc):
            if failure_stage:
                self.retrieval_failure(failure_stage, exc)

        ids = set(ids)
        if not ids:
            return set()
        rows = self._brain_read(lambda reader: reader.memories(ids, visibility_only=True), on_error=error)
        return self._visible_rows(ids, rows)

    def _visible_rows(self, ids, rows):
        if not ids:
            return set()
        from veil.brain.storage.brain_read import recall_visible

        visible = {key for key, row in (rows or {}).items() if recall_visible(row)}
        with self.mutex:
            self.native_hidden.difference_update(visible)
            for key in ids - visible:
                self.native_hidden.add(key)
                self.bucket_details_cache.pop(key, None)
        if rows is None:
            self._notice_once('visibility', 'Memory visibility could not be confirmed; affected memories were withheld this turn.')
        return visible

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
        visible = self._visible_memory_ids((key for key, _ in candidates), failure_stage=failure_stage)
        return self.visible([(key, body) for key, body in candidates if key in visible])

    @staticmethod
    def _visibility_reason(row):
        if row is None:
            return 'missing'
        if row.get('type') == 'archived':
            return 'archived'
        if row.get('is_tombstone'):
            return 'tombstone'
        if row.get('is_deleted') or row.get('delete_pending'):
            return 'deleted'
        return 'unavailable'

    def note_budget_dropped(self, keys, reason='final_trim'):
        """Ticket 391: memories removed only because this request was too long.

        Ticket 419: also marks that the final assembled request had to cut an already-budgeted
        memory and updates the request labels and budget diagnostics."""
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
            old_key = self._pending_recall_request_id
            self._pending_recall_request_id = req_id
            if old_key != req_id:
                pending = self._pending_deliveries.pop(old_key, None)
                if pending is not None:
                    self._pending_deliveries[req_id] = pending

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
        self.bucket_details_cache.pop(memory_id, None)

    def embedder(self):
        if getattr(self, '_embedder', None) is None:
            from veil.brain.recall.brain_retrieval import QueryEmbedder
            self._embedder = QueryEmbedder.configured(self.cfg)
        return self._embedder

    def context(self, query, *, include_opening=True, recent=None, rotate=False, wake=False,
                defer=False):
        """This turn's automatic memories. `wake` selects related context for an autonomous activity.

        Ticket 419: retrieval, dedup and cooldown run here; how many memories are sent and how much
        of each is decided by ``finish_recall`` against the request's whole-round budget. With
        ``defer=True`` the request builder calls ``finish_recall`` later, once it knows how much
        space the required blocks leave. Without it this call finishes at once with no budget,
        which is what tests and the readiness probe want.
        """
        from veil.brain.recall.recall_rotation import select_blocks
        self._turn_notice_local.seen = set()
        self.last_context_refs = []
        self.last_context_sources = {}
        self.last_context_kinds = {}
        self.last_recall_marks = None
        self.last_memory_budget = None
        self._pending_recall = None
        self._pending_recall_request_id = ''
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
        widen = (rotate or wake) and recall_cfg['rotation_candidates'] > 3
        with self.mutex:
            self.rotation.turn += 1
        normal, breath_blocks, pool, judged = self._find_recall_candidates(
            query, recent, recall_cfg, rotate=rotate, widen=widen, wake=wake)
        opening_candidates = breath_blocks if include_opening else []
        eligible, metas, vectors, chains, ledger, stories, unjudged_pool = self._recall_snapshot(
            normal, opening_candidates, recall_cfg, unjudged=not judged)
        if unjudged_pool is not None:
            pool = normal = unjudged_pool
        debug = self.last_recall_debug
        debug['association'] = {
            'mode': 'judge', 'candidates': len(pool), 'picked': [key for key, _ in normal],
            'reason': 'judge_selected' if normal else 'judge_selected_none',
        }
        blocks_out, dropped = select_blocks(
            self.visible([(key, body) for key, body in normal if key in eligible]),
            self.visible([(key, body) for key, body in opening_candidates if key in eligible]),
            metas, vectors, ledger, stories, recall_cfg, rotation=self.rotation.last,
            judge_status=debug['judge'].get('status'), widen=widen, wake=wake,
            make_directories=lambda kept: self._experience_directories(
                kept, metas, chains, recall_cfg['directory_members']))
        debug['dropped'].extend(dropped)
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
        if read_tools is None:
            read_tools = {'memory_read': 'memory_read', 'memory_timeline': 'memory_timeline'}
        debug['read_tools'] = list(read_tools.values())
        messages, opening_items, recall_items, dropped, plan, emit_empty = recall_budget.assemble(
            blocks_out, include_opening, space=space, history_tokens=history_tokens,
            protected_tokens=protected_tokens, auxiliary_tokens=auxiliary_tokens,
            calibration=calibration, read_tools=read_tools)
        pending['selected'] = opening_items + recall_items
        self.last_context_sources, self.last_context_refs, self.last_context_kinds = recall_budget.label_context(
            messages, opening_items, recall_items, include_opening, emit_empty)
        self._prepare_recall_delivery(request_id)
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
        debug['budget'] = plan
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
        self.opening = []
        try:
            self.opening = self.brain_authority.opening_rows()
        except Exception as exc:
            self.retrieval_failure('opening', exc)

    def notices(self):
        result = []
        while not self.messages.empty():
            result.append(self.messages.get_nowait())
        return result

    def record_native(self, args, text):
        memory_id = self.created_id(text)
        kind = re.search(r'(新建|feel|合并|钉选)→', text).group(1)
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
        from veil.brain.storage import brain_writer
        with write_lock(self.store, self.cfg.id):
            connection = brain_writer.connect_write(self.brain_authority.db_path)
            try:
                brain_writer.hard_delete(connection, memory_id, 'erase after confirmed delete')
            finally:
                connection.close()
        # The experience ledger keeps complete drafts of the story; erase them too.
        self._purge_experience_text(memory_id)
        with self.mutex:
            self.native_hidden.add(memory_id)
            self.bucket_details_cache.pop(memory_id, None)
            self.rotation.forget(memory_id)
        self._save_rotation()
        return True

    def _retire_legacy_shadow(self):
        """Old confirmed erasures are replayed once; ordinary shadow rows are ignored."""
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
        from contextlib import closing
        from veil.brain.storage.brain_lock import write_lock
        from veil.brain.storage.brain_writer import connect_write, save_delete_request

        self.native_hidden.add(memory_id)
        with write_lock(self.store, self.cfg.id), closing(connect_write(self.brain_authority.db_path)) as db:
            save_delete_request(db, {'request_id': 'confirmed:' + memory_id,
                                     'memory_id': memory_id, 'status': 'pending'})

    def command(self, text):
        if text == '/memory':
            rows = self._brain_read(lambda reader: reader.panel_entries(
                limit=20, active_only=True), default=[])
            lines = [f"{item['memory_id']} | {item['time']} | {item['title']}" for item in rows]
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
        if command != '/delete':
            return '没有这个记忆编号；输入 /memory 查看。'
        entry = self._brain_read(lambda reader: reader.memory(key))
        if not entry or entry.get('is_deleted') or entry.get('is_tombstone'):
            return '没有这个记忆编号；输入 /memory 查看。'
        title = entry.get('title') or entry.get('name') or key
        retry = self._brain_read(lambda reader: reader.confirmed_delete_pending(key), default=False)
        if not (confirmed or retry):
            self.delete_asked = key
            return (f'要删除这条记忆吗：{key} | {title}\n'
                    f'确认请输入：/delete {key} 确认。删除以后不能恢复。')
        self.delete_asked = None
        try:
            self.erase(key)
        except Exception:
            try:
                self._mark_delete_retry(key)
            except Exception:
                pass
            return f'这次没能确认记忆库的删除。请稍后再输入 /delete {key} 查看并重试。'
        self.messages.put(f'🗑 {self.cfg.name} 的记忆已删除：{title[:40]}')
        return f'已删除：{title}。不能恢复。{ERASE_NOTE}'
