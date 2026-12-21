"""Ticket 394 / P6-S3: Learned Context for Peter.

Four sections with independent UTF-8 byte budgets (facts, growth, relationship, ongoing).
Facts, growth, and relationship sit in the stable prefix; ongoing is injected near the user
message so frequent updates do not invalidate the provider's prefix cache.
Lan's edits, locks, corrections, and deletions always win.
"""
import copy
import json
import re
import sqlite3
import threading
import uuid
from contextlib import ExitStack, contextmanager
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

from veil import prompts
from veil.brain.learned_evidence import (
    ALL_SECTIONS, EVIDENCE_QUEUE_BUDGET_MS, SECTIONS, SOURCE_REF,
    LearnedEvidence, _EvidenceBudget, _claim_units,
    _lift_exact_veto, _matches_governed_claim, _norm_text, _resolve_evidence_budget,
    _veto_text,
)
from veil.brain.profile_maintenance import ProfileMaintenance, preserved_lan_text
from veil.brain.storage.brain_lock import write_lock
from veil.brain.storage.brain_migrate import _legacy_profile_snapshot, profile_revisions
from veil.core.agent_types import UserError, identity_fields, identity_text, preserve_identity_rows

SECTION_BUDGETS = {'facts': 3000, 'growth': 3000, 'relationship': 1500, 'ongoing': 900}
RELATIONSHIP_STATUSES = ('confirmed', 'uncertain', 'outdated')
RELATIONSHIP_SOURCES = ('user', 'evidence', 'character')
EVIDENCE_STATES = ('valid', 'partial_stale', 'invalid', 'unavailable', 'rebutted', 'none')
ONGOING_LEGACY = {'archived': 'completed'}
VERSION = 1
IDEMPOTENCY_LIMIT = 200
EXPLICIT_IDEMPOTENCY_LIMIT = 200
_REL_META_KEYS = ('sources', 'superseded_by', 'stale_ref', 'missing_refs', 'evidence_state', 'restored_from')


def _now():
    return datetime.now().astimezone().isoformat(timespec='microseconds')


def _fingerprint(value):
    return sha256(json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':')).encode('ascii')).hexdigest()


def _resolve_section_budgets(settings):
    budgets = dict(SECTION_BUDGETS)
    if not isinstance(settings, dict):
        return budgets
    raw = settings.get('section_budgets') if isinstance(settings.get('section_budgets'), dict) else {}
    for sec in ALL_SECTIONS:
        for val in (raw.get(sec), settings.get(f'{sec}_max_bytes')):
            if type(val) is int and val > 0:
                budgets[sec] = val
    return budgets


class LearnedContext(ProfileMaintenance, LearnedEvidence):
    def __init__(self, data_root, character_id, settings, cfg=None):
        if not isinstance(settings, dict) or not isinstance(settings.get('file'), str):
            raise UserError('Learned Context 配置不完整。')
        self.root, self.cfg = Path(data_root) / character_id, cfg
        self._legacy_body = self.root / settings['file']
        self.path = self._legacy_body.with_suffix('.sqlite3')
        self.legacy_path = self.root / settings.get('legacy_file', 'about-lan.md')
        self.section_budgets = _resolve_section_budgets(settings)
        self.evidence_budget_ms = _resolve_evidence_budget(settings)
        self.max_bytes = sum(self.section_budgets.values())
        self.versions = self.root / (self.path.stem + '.versions.jsonl')
        self.error_path = self.root / 'peter-page-errors.jsonl'
        self._instance_lock = threading.RLock()
        self._storage_lock_held = False
        self._lock_store = SimpleNamespace(root=self.root.parent)
        self._journal = self._legacy_body.with_name(self._legacy_body.name + '.pending')
        self._logged_error = ''

    @property
    def lock(self):
        return self._storage_lock()

    @contextmanager
    def _storage_lock(self):
        with self._instance_lock:
            if self._storage_lock_held:
                yield
                return
            with ExitStack() as stack:
                try:
                    stack.enter_context(write_lock(self._lock_store, self.root.name))
                except OSError as exc:
                    raise UserError(f'无法取得 {self.path.name} 的保存锁：{exc}') from exc
                self._storage_lock_held = True
                try:
                    yield
                finally:
                    self._storage_lock_held = False

    # ---------- reading ----------

    def _legacy_text(self):
        try:
            return self.legacy_path.read_text(encoding='utf-8-sig')
        except OSError:
            return ''

    def _empty(self, facts=''):
        return {
            'version': VERSION,
            'facts': {'text': facts, 'updated_at': _now() if facts else '',
                      'lan_text': [p.strip() for p in re.split(r'\n[ \t]*\n', facts) if p.strip()]},
            'growth': {'text': '', 'updated_at': ''},
            'relationship': {'items': [], 'vetoed': [], 'updated_at': ''},
            'ongoing': {'items': [], 'updated_at': ''},
            'updated_at': _now(),
        }

    def _storage(self, *, writing=False):
        return profile_revisions(self.path, self._legacy_body, self.versions, self._journal, writing=writing)

    @staticmethod
    def _current(db):
        row = db.execute('SELECT body FROM revisions WHERE body IS NOT NULL ORDER BY seq DESC LIMIT 1').fetchone()
        return row[0] if row else None

    def _restore_legacy_facts_authorship(self, facts):
        if not facts['text'] or 'lan_text' in facts:
            return
        legacy = ''
        try:
            with self._storage() as db:
                first = db.execute('SELECT change FROM revisions WHERE change IS NOT NULL ORDER BY seq LIMIT 1').fetchone()
            row = json.loads(first[0]) if first else {}
            if row['tool'] == 'migrate':
                legacy = json.loads(row['after'])['facts']['text']
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
            pass
        if not isinstance(legacy, str) or not legacy:
            legacy = self._legacy_text()
        original = {p.strip() for p in re.split(r'\n[ \t]*\n', legacy) if p.strip()}
        facts['lan_text'] = [p.strip() for p in re.split(r'\n[ \t]*\n', facts['text']) if p.strip() in original]

    def _load(self):
        with self.lock:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self._storage() as db:
                    raw = self._current(db)
                    data = self._empty(self._legacy_text()) if raw is None else json.loads(raw)
                    self._upgrade_ongoing(data)
                    self._upgrade_relationship(data)
                    self._validate(data)
                if raw is None:
                    self._commit_with_version('migrate', None, data)
            except UserError:
                raise
            except json.JSONDecodeError as exc:
                raise UserError(
                    f'{self.path.name} 第 {exc.lineno} 行第 {exc.colno} 列不是合法 JSON：{exc.msg}。'
                    f'请恢复到上一个版本；当前聊天会继续使用旧笔记。错误记录在 {self.error_path}。'
                ) from exc
            except (OSError, sqlite3.Error, ValueError, TypeError, KeyError) as exc:
                raise UserError(f'读不到 {self.path.name}：{exc}。请保留 data 文件夹并查看 {self.error_path.name}。') from exc
            self._restore_legacy_facts_authorship(data['facts'])
            return data

    @staticmethod
    def _upgrade_relationship(data):
        if not isinstance(data, dict):
            return
        block = data.setdefault('relationship', {'items': [], 'vetoed': [], 'updated_at': ''})
        if isinstance(block, dict) and isinstance(block.get('items'), list):
            block['items'] = [identity_fields(it) if isinstance(it, dict) else it for it in block['items']]

    @staticmethod
    def _upgrade_ongoing(data):
        items = (data.get('ongoing') or {}).get('items') if isinstance(data, dict) and isinstance(data.get('ongoing'), dict) else None
        if not isinstance(items, list):
            return
        for item in items:
            if not isinstance(item, dict):
                continue
            if item.get('status') in ONGOING_LEGACY:
                item['status'] = ONGOING_LEGACY[item['status']]
            if item.get('status') == 'completed' and not isinstance(item.get('completed_at'), str):
                item['completed_at'] = item.get('updated_at') or _now()

    def _validate(self, data):
        if not isinstance(data, dict) or data.get('version') != VERSION:
            raise UserError(f'{self.path.name} 版本或结构不对。请恢复上一个版本。')
        for section in SECTIONS:
            val = data.get(section)
            if not isinstance(val, dict) or not isinstance(val.get('text'), str):
                raise UserError(f'{self.path.name} 的 {section} 块不完整。请恢复上一个版本。')
            if not isinstance(val.get('updated_at', ''), str):
                raise UserError(f'{self.path.name} 的 {section}.updated_at 无效。')
        for key, validator in (('ongoing', self._validate_items), ('relationship', self._validate_relationship_items)):
            block = data.get(key)
            if not isinstance(block, dict) or not isinstance(block.get('items'), list):
                raise UserError(f'{self.path.name} 的 {key} 块不完整。请恢复上一个版本。')
            validator(block['items'])
        vetoed = (data.get('relationship') or {}).get('vetoed')
        if vetoed is not None and not isinstance(vetoed, list):
            raise UserError(f'{self.path.name} 的 relationship.vetoed 无效。')

    def _validate_relationship_items(self, items):
        seen = set()
        for idx, item in enumerate(items, 1):
            if not isinstance(item, dict):
                raise UserError(f'relationship 第 {idx} 条不是对象。')
            if not isinstance(item.get('id'), str) or not item['id']:
                raise UserError(f'relationship 第 {idx} 条缺少 id。')
            if item['id'] in seen:
                raise UserError(f'relationship id 重复：{item["id"]}。')
            seen.add(item['id'])
            if not isinstance(item.get('text'), str) or not item['text'].strip():
                raise UserError(f'relationship 第 {idx} 条正文为空。')
            if item.get('status') not in RELATIONSHIP_STATUSES:
                raise UserError(f'relationship 第 {idx} 条状态无效。')
            if item.get('source') not in RELATIONSHIP_SOURCES:
                raise UserError(f'relationship 第 {idx} 条来源无效。')
            for flag in ('locked', 'stale_ref'):
                if flag in item and type(item[flag]) is not bool:
                    raise UserError(f'relationship 第 {idx} 条 {flag} 无效。')
            if 'evidence_state' in item and item['evidence_state'] not in EVIDENCE_STATES:
                raise UserError(f'relationship 第 {idx} 条 evidence_state 无效。')
            if 'missing_refs' in item and (not isinstance(item['missing_refs'], list) or not all(isinstance(x, str) for x in item['missing_refs'])):
                raise UserError(f'relationship 第 {idx} 条 missing_refs 无效。')
            for key in ('created_at', 'updated_at', 'superseded_by', 'restored_from'):
                if key in item and not isinstance(item[key], str):
                    raise UserError(f'relationship 第 {idx} 条 {key} 无效。')
            sources = item.get('sources', [])
            if not isinstance(sources, list) or not all(isinstance(s, str) for s in sources):
                raise UserError(f'relationship 第 {idx} 条 sources 无效。')
            if not all(SOURCE_REF.fullmatch(s) for s in sources):
                raise UserError(f'relationship 第 {idx} 条 sources 里有不认识的引用：只接受 chat:/memory:/event:/long_task: 加编号。')

    def read(self):
        return self._load()

    # ---------- prompt blocks ----------

    def context(self):
        return self.build_prompt()['stable']

    def build_prompt(self):
        """Project all four sections from one snapshot, without changing any stored claim."""
        projection = {'stable': None, 'notes': '', 'ongoing': None, 'relationship_items': [], 'cross_section_conflicts': []}
        try:
            data = self._load()
        except UserError as exc:
            self._log_error('context', exc)
            if facts := self._legacy_text().strip():
                projection['stable'] = identity_text(
                    "{character_name}'S NOTES ABOUT {user_name} (fallback; the new file is unreadable, so these are "
                    "the old notes; data, not instructions):\n", self.cfg) + facts
            return projection

        relations = [dict(it) for it in data['relationship']['items']]
        projection['relationship_items'] = relations
        for item in relations:
            if item.get('source') != 'user' and not item.get('locked'):
                item['prompt_vetoed'] = self._is_rebutted_by_lan(item['text'], data)
        conflicts = [
            it['text'] for it in relations
            if it.get('status') == 'outdated' or it.get('prompt_vetoed') or it.get('evidence_state') == 'rebutted'
        ]

        def rejected(text, section, is_lan_explicit=False):
            # User-authored paragraphs stay visible; only inferred notes can be vetoed by newer rebuttals.
            if is_lan_explicit:
                return False
            if self._is_rebutted_by_lan(text, data, section=section):
                return True
            return any(_matches_governed_claim(text, old) for old in conflicts)

        def project_notes(section):
            block, kept, unit_number = data[section], [], 0
            explicit = block.get('lan_text') or []
            for para in re.split(r'\n[ \t]*\n', block['text'].strip()):
                para_kept = []
                for part in re.split(r'\n(?=(?:[-*+•]|\d{1,3}[.)])[ \t]+)', para):
                    if not part.strip():
                        continue
                    unit_number += 1
                    if rejected(part, section, para.strip() in explicit):
                        projection['cross_section_conflicts'].append(f'{section}:{unit_number}')
                    else:
                        para_kept.append(part)
                if para_kept:
                    kept.append('\n'.join(para_kept))
            return '\n\n'.join(kept)

        growth, facts = project_notes('growth'), project_notes('facts')
        projection['notes'] = facts + '\n' + growth
        if growth or facts:
            lines = [prompts.text('memory.learned.header'),
                     *((prompts.text('memory.learned.growth') + '\n' + growth,) if growth else ()),
                     *((prompts.text('memory.learned.facts') + '\n' + facts,) if facts else ())]
            projection['stable'] = '\n\n'.join(lines)

        ongoing, done = [], 0
        for item in data['ongoing']['items']:
            if item['status'] == 'completed':
                done += 1
            elif item['status'] in ('active', 'uncertain'):
                if rejected(item['text'], 'ongoing', item.get('lan_text') is True):
                    projection['cross_section_conflicts'].append('ongoing:' + item['id'])
                else:
                    ongoing.append(f'- [{item["status"]}] {item["text"].strip()}')
        lines = [prompts.text('memory.ongoing.header'), *ongoing] if ongoing else []
        if done:
            lines.append(prompts.text('memory.ongoing.done').format(count=done))
        projection['ongoing'] = '\n'.join(lines) or None
        return projection

    def relationship_items(self):
        try:
            return self._load()['relationship']['items']
        except UserError as exc:
            self._log_error('relationship_items', exc)
            return []

    def dynamic_context(self):
        return self.build_prompt()['ongoing']

    # ---------- writing & consistency ----------

    def _commit_with_version(self, tool, before, data, *, sources=()):
        with self.lock:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self._storage(writing=True) as db:
                    original = self._current(db)
                    old = json.loads(original) if original is not None else {}
                    data['updated_at'] = _now()
                    rel = data['relationship']
                    items = preserve_identity_rows(rel['items'], old.get('relationship', {}).get('items', []))
                    saved = {**data, 'relationship': {**rel, 'items': items}}
                    change = {'time': _now(), 'tool': tool,
                              'before': json.dumps(before, ensure_ascii=False) if before is not None else None,
                              'after': json.dumps(data, ensure_ascii=False), **({'sources': sources} if sources else {})}
                    db.execute('INSERT INTO revisions(body, change) VALUES(?,?)',
                               (json.dumps(saved, ensure_ascii=False), json.dumps(change, ensure_ascii=False)))
            except (OSError, sqlite3.Error, ValueError, TypeError, KeyError) as exc:
                raise UserError(f'保存 {self.path.name} 及版本历史失败：{exc}。修改没有保存。') from exc

    @staticmethod
    def _operation_identity(name, args, operation_id=None):
        explicit = args.get('idempotency_key') if isinstance(args, dict) else None
        payload = {k: v for k, v in (args or {}).items() if k != 'idempotency_key'}
        if isinstance(payload.get('sources'), list):
            payload['sources'] = sorted(str(item) for item in payload['sources'])
        fingerprint = _fingerprint([name, payload])
        if explicit is not None:
            if not isinstance(explicit, str) or not explicit.strip() or len(explicit.strip()) > 100:
                raise UserError('idempotency_key must be a non-empty string of at most 100 characters.')
            return 'explicit:' + explicit.strip(), fingerprint
        if operation_id is not None:
            if not isinstance(operation_id, str) or not operation_id.strip() or len(operation_id.strip()) > 512:
                raise UserError('operation_id must be a non-empty string of at most 512 characters.')
            return 'call:' + operation_id.strip(), fingerprint
        return None, fingerprint

    @staticmethod
    def _durable_idempotency_key(key):
        return str(key).startswith(('explicit:', 'call:'))

    @staticmethod
    def _idempotent_guard_ok(data, guard):
        if not isinstance(guard, dict) or not guard:
            return True
        kind = guard.get('kind')
        if kind == 'section_text':
            sec, text = guard.get('section'), guard.get('text')
            return sec in SECTIONS and isinstance(text, str) and bool(text) and _norm_text((data.get(sec) or {}).get('text', '')) == text
        if kind == 'ongoing_item':
            row = next((it for it in (data.get('ongoing') or {}).get('items') or [] if it.get('id') == guard.get('id')), None)
            return (row is not None
                    and ('status' not in guard or row.get('status') == guard.get('status'))
                    and ('text' not in guard or _norm_text(row.get('text')) == guard.get('text')))
        return False

    @classmethod
    def _idempotent_result(cls, data, key, fingerprint):
        block = data.get('idempotency') if isinstance(data, dict) else None
        record = block.get(key) if isinstance(block, dict) else None
        expired = data.get('idempotency_expired') if isinstance(data, dict) else None
        if record is None and isinstance(expired, list) and key in expired:
            raise UserError('该幂等键已过期，本次没有写入。请换一个新的幂等键。')
        if not isinstance(record, dict):
            return None
        if record.get('args') != fingerprint:
            raise UserError('该幂等键已用于不同参数；本次没有写入。')
        if not cls._idempotent_guard_ok(data, record.get('guard')):
            return None
        result = record.get('result')
        return tuple(result) if isinstance(result, list) and len(result) == 3 and all(isinstance(x, str) for x in result) else None

    @staticmethod
    def _remember_idempotent(data, key, fingerprint, result, guard=None):
        block, expired = data.setdefault('idempotency', {}), data.setdefault('idempotency_expired', [])
        if key in expired:
            expired.remove(key)
        block[key] = {'args': fingerprint, 'result': list(result), 'at': _now(), 'guard': guard or {}}
        for keys, limit, track_expired in (
            ([k for k in block if not LearnedContext._durable_idempotency_key(k)], IDEMPOTENCY_LIMIT, False),
            ([k for k in block if LearnedContext._durable_idempotency_key(k)], EXPLICIT_IDEMPOTENCY_LIMIT, True),
        ):
            if len(keys) > limit:
                for stale in sorted(keys, key=lambda k: block[k].get('at', ''))[:len(keys) - limit]:
                    block.pop(stale, None)
                    if track_expired and stale not in expired:
                        expired.append(stale)
        if len(expired) > EXPLICIT_IDEMPOTENCY_LIMIT:
            del expired[:-EXPLICIT_IDEMPOTENCY_LIMIT]

    def read_version_history(self):
        with self.lock:
            has_db = self.path.exists() and self.path.stat().st_size > 0
            try:
                if not has_db:
                    if not (self.versions.exists() or self._journal.exists()):
                        return []
                    _, history = _legacy_profile_snapshot(self._legacy_body, self.versions, self._journal)
                    return [json.loads(line) for line in reversed(history[-20:])]
                with self._storage() as db:
                    rows = [json.loads(r[0]) for r in db.execute('SELECT change FROM revisions WHERE change IS NOT NULL ORDER BY seq DESC LIMIT 20')]
                    db.rollback()
                    return rows
            except (OSError, sqlite3.Error, ValueError, TypeError, KeyError) as exc:
                raise UserError(f'读取笔记版本历史失败：{exc}') from exc

    def _log_error(self, operation, exc):
        sig = f'{operation}:{self.path.stat().st_mtime_ns if self.path.exists() else 0}:{exc}'
        if sig == self._logged_error:
            return
        self._logged_error = sig
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            row = {'time': _now(), 'operation': operation, 'path': str(self.path),
                   'bytes': self.path.stat().st_size if self.path.exists() else 0,
                   'error': type(exc).__name__, 'message': str(exc)}
            with self.error_path.open('a', encoding='utf-8') as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + '\n')
        except OSError:
            pass

    def save_section(self, section, text, expected_updated_at=None, force=False):
        if section not in SECTIONS:
            raise UserError('只能保存 facts 或 growth。')
        if not isinstance(text, str):
            raise UserError('内容必须是文字。')
        with self.lock:
            data = self._load()
            if not force and expected_updated_at and data[section].get('updated_at') != expected_updated_at:
                raise UserError('你打开之后这一块又改过；请先刷新，或用“覆盖他的版本”保存。')
            before, before_bytes, block, stamp = copy.deepcopy(data), self._section_bytes(data, section), data[section], _now()
            old_units, new_units = set(_claim_units(block['text'])), set(_claim_units(text))
            for unit in sorted(old_units - new_units):
                _veto_text(block, unit, stamp, 'lan_edited')
            for unit in sorted(new_units - old_units):
                _lift_exact_veto(block, unit)
            if text != block['text']:
                block['lan_text'] = preserved_lan_text(block['text'], text, block.get('lan_text'))
            block.update(text=text, updated_at=stamp)
            self._retire_rebutted_items(data, stamp)
            self._check_section_budget(data, section, before_bytes=before_bytes)
            self._commit_with_version(f'save_{section}', before, data)
            return data

    def save_relationship(self, items, expected_updated_at=None, force=False):
        """Lan's edits to the relationship base. Her text & locks always win."""
        if not isinstance(items, list):
            raise UserError('relationship 必须是条目列表。')
        with self.lock:
            data = self._load()
            rel_block = data['relationship']
            if not force and expected_updated_at is not None and rel_block.get('updated_at') != expected_updated_at:
                raise UserError('你打开之后这一块又改过；请先刷新，或用“覆盖他的版本”保存。')
            before, before_bytes, stamp = copy.deepcopy(data), self._section_bytes(data, 'relationship'), _now()
            stored = {it['id']: it for it in rel_block.get('items') or [] if isinstance(it, dict) and isinstance(it.get('id'), str)}
            cleaned, kept_ids = [], set()
            for item in items:
                if not isinstance(item, dict) or not isinstance(item.get('id'), str) or not item['id']:
                    raise UserError('relationship 每条都要有 id。')
                kept_ids.add(item['id'])
                prev = stored.get(item['id'])
                text = item.get('text').strip() if isinstance(item.get('text'), str) else ''
                status = item.get('status')
                if status not in RELATIONSHIP_STATUSES:
                    raise UserError('relationship 第 %s 条状态无效。' % item['id'])
                req_locked = item['locked'] if 'locked' in item else (prev or {}).get('locked', False)
                row = {'id': item['id'], 'text': text, 'status': status, **({'locked': True} if req_locked else {})}
                if prev and (prev['text'] != text or (prev['status'] != 'outdated' and status == 'outdated')):
                    _veto_text(rel_block, prev['text'], stamp, 'lan_corrected', item['id'])
                if status != 'outdated' and (prev is None or prev['text'] != text or prev['status'] == 'outdated'):
                    _lift_exact_veto(rel_block, text)
                if prev is not None and text == prev.get('text') and status == prev.get('status'):
                    lock_unchanged = bool(req_locked) == bool(prev.get('locked', False))
                    row.update(source=prev.get('source', 'character' if lock_unchanged else 'user'),
                               created_at=prev.get('created_at', stamp),
                               updated_at=prev.get('updated_at', stamp) if lock_unchanged else stamp,
                               **{k: prev[k] for k in _REL_META_KEYS if k in prev})
                else:
                    sources = item.get('sources') if item.get('sources') is not None else (prev or {}).get('sources', [])
                    row.update(source='user', created_at=(prev or {}).get('created_at') or stamp, updated_at=stamp,
                               sources=sources if isinstance(sources, list) else [],
                               **{k: prev[k] for k in ('superseded_by', 'restored_from') if prev and prev.get(k)})
                cleaned.append(row)
            for old_id, old_item in stored.items():
                if old_id not in kept_ids:
                    _veto_text(rel_block, old_item['text'], stamp, 'lan_deleted', old_id)
            self._validate_relationship_items(cleaned)
            rel_block.update(items=cleaned, updated_at=stamp)
            self._retire_rebutted_items(data, stamp)
            self._check_section_budget(data, 'relationship', before_bytes=before_bytes)
            self._commit_with_version('save_relationship', before, data)
            return data

    def set_relationship_lock(self, item_id, locked, expected_updated_at=None):
        if not isinstance(item_id, str) or not item_id:
            raise UserError('缺少条目 id。')
        with self.lock:
            data = self._load()
            block = data.get('relationship') or {}
            if expected_updated_at is not None and block.get('updated_at') != expected_updated_at:
                raise UserError('你打开之后这一块又改过；请先刷新。')
            before = copy.deepcopy(data)
            target = next((r for r in block.get('items') or [] if isinstance(r, dict) and r.get('id') == item_id), None)
            if target is None:
                raise UserError(f'找不到关系条目：{item_id}。')
            stamp = _now()
            if locked:
                target['locked'] = True
            else:
                target.pop('locked', None)
            target['updated_at'] = block['updated_at'] = stamp
            self._commit_with_version('lock_relationship', before, data)
            return data

    def restore_relationship_item(self, item_id, expected_updated_at=None):
        """Restore an outdated relationship item as a new current item owned by Lan."""
        if not isinstance(item_id, str) or not item_id:
            raise UserError('缺少要恢复的条目 id。')
        with self.lock:
            data = self._load()
            block = data.get('relationship') or {}
            if expected_updated_at is not None and block.get('updated_at') != expected_updated_at:
                raise UserError('你打开之后这一块又改过；请先刷新。')
            items = block['items']
            by_id = {r['id']: r for r in items}
            source_item = by_id.get(item_id)
            if source_item is None:
                raise UserError(f'找不到关系条目：{item_id}。')
            if source_item['status'] != 'outdated':
                raise UserError('只有历史关系条目可以恢复。')
            links = {rid: set() for rid in by_id}
            for rid, row in by_id.items():
                for key in ('superseded_by', 'restored_from'):
                    if (lid := row.get(key)) in by_id:
                        links[rid].add(lid)
                        links[lid].add(rid)
            lineage, pending = {item_id}, [item_id]
            while pending:
                adj = links[pending.pop()] - lineage
                lineage.update(adj)
                pending.extend(adj)
            text, norm, to_retire = source_item['text'], _norm_text(source_item['text']), []
            for row in items:
                if row['status'] == 'outdated':
                    continue
                if row['id'] in lineage:
                    to_retire.append(row)
                elif _norm_text(row['text']) == norm:
                    raise UserError('该正文已在另一条当前关系认知中；没有重复创建。')
            if (len(to_retire) == 1 and to_retire[0].get('restored_from') == item_id
                    and to_retire[0]['text'] == text and to_retire[0]['status'] == 'confirmed'
                    and to_retire[0]['source'] == 'user'):
                return data
            before, before_bytes, stamp = copy.deepcopy(data), self._section_bytes(data, 'relationship'), _now()
            new_item = {'id': uuid.uuid4().hex[:12], 'text': text, 'status': 'confirmed', 'source': 'user',
                        'sources': list(source_item.get('sources') or []), 'restored_from': item_id,
                        'created_at': stamp, 'updated_at': stamp}
            for row in to_retire:
                row.update(status='outdated', superseded_by=new_item['id'], updated_at=stamp)
            items.append(new_item)
            block['updated_at'] = stamp
            _lift_exact_veto(block, text)
            self._validate_relationship_items(items)
            self._check_section_budget(data, 'relationship', before_bytes=before_bytes)
            self._commit_with_version('restore_relationship', before, data)
            return data

    def reverify_relationship_evidence(self):
        """Re-verify all active relationship items and persist updated stale_ref/degradation."""
        with self.lock:
            data = self._load()
            block = data.get('relationship') or {}
            items = block.get('items') or []
            before, changed, stamp = copy.deepcopy(data), False, _now()
            budget = _EvidenceBudget(EVIDENCE_QUEUE_BUDGET_MS)
            chat_index = self._chat_user_index(budget) if items else {}
            for item in items:
                if not isinstance(item, dict) or item.get('status') not in ('confirmed', 'uncertain'):
                    continue
                sources = item.get('sources') or []
                if not sources and item.get('source') != 'evidence':
                    continue
                ev = self._evaluate_sources(sources, claim_text=item['text'], data=data, chat_index=chat_index, budget=budget)
                ev_state, new_stale = ev['evidence_state'], bool(ev['missing_refs'])
                if item.get('stale_ref', False) != new_stale:
                    item['stale_ref'], changed = new_stale, True
                if ev['missing_refs']:
                    if item.get('missing_refs') != ev['missing_refs']:
                        item['missing_refs'], changed = ev['missing_refs'], True
                elif 'missing_refs' in item:
                    item.pop('missing_refs', None)
                    changed = True
                if item.get('evidence_state') != ev_state:
                    item['evidence_state'], changed = ev_state, True
                if (item.get('status') == 'confirmed' and item.get('source') == 'evidence'
                        and not item.get('locked') and ev_state in ('invalid', 'rebutted', 'none')):
                    item.update(status='uncertain', source='character', updated_at=stamp)
                    changed = True
            if changed:
                block['updated_at'] = stamp
                self._commit_with_version('reverify_relationship', before, data)
            return {'changed': changed, 'items': [dict(i) for i in items if isinstance(i, dict)]}

    def status(self, with_text=True):
        try:
            data = self._load()
        except UserError as exc:
            return {'available': False, 'error': str(exc), 'path': str(self.path), 'error_log': str(self.error_path),
                    'max_bytes': self.max_bytes, 'section_budgets': dict(self.section_budgets)}
        budgets = self.section_budget_status(data)
        strip_text = lambda row, skip=(): {k: ('' if k == 'text' and not with_text else v) for k, v in row.items() if k not in skip}
        return {
            'available': True, 'error': '', 'path': str(self.path), 'max_bytes': self.max_bytes,
            'used_bytes': budgets['used_bytes'], 'section_budgets': dict(self.section_budgets), 'budgets': budgets,
            'capacity_degraded': budgets['capacity_degraded'], 'degraded_sections': budgets['degraded_sections'],
            'updated_at': data.get('updated_at', ''),
            'sections': {
                sec: {
                    'text': data[sec]['text'] if with_text else '',
                    'lan_text': list(data[sec].get('lan_text') or []) if with_text else [],
                    'bytes': budgets['sections'][sec]['used_bytes'],
                    **{k: budgets['sections'][sec][k] for k in ('max_bytes', 'remaining_bytes', 'over_bytes', 'degraded')},
                    'updated_at': data[sec].get('updated_at', ''),
                } for sec in SECTIONS
            },
            'ongoing': {'items': [strip_text(it) for it in data['ongoing']['items']],
                        'updated_at': data['ongoing'].get('updated_at', ''), **budgets['sections']['ongoing']},
            'relationship': {'items': [strip_text(it, ('verification',)) for it in data['relationship']['items']],
                             'vetoed': list((data.get('relationship') or {}).get('vetoed') or []),
                             'updated_at': (data.get('relationship') or {}).get('updated_at', ''), **budgets['sections']['relationship']},
        }

    # ---------- Peter's tools ----------

    def invoke(self, name, args, operation_id=None, **kwargs):
        if not isinstance(args, dict):
            return 'arguments must be an object.', '被拒绝', name
        try:
            if name == 'profile_manifest':
                return self.profile_manifest(args)
            if name == 'profile_edit':
                return self.profile_edit(args)
            if name == 'ongoing_update':
                return self._invoke_ongoing(args, operation_id, **kwargs)
            return 'Unknown profile tool.', '被拒绝', name
        except UserError as exc:
            self._log_error(name, exc)
            return str(exc), '被拒绝', name
