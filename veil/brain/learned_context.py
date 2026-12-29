"""Keep ongoing work outside the stable facts, growth and relationship prefix."""
import copy
import json
import re
import sqlite3
import threading
import uuid
from contextlib import ExitStack, contextmanager
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from veil import prompts
from veil.brain.learned_evidence import (
    ALL_SECTIONS, EVIDENCE_QUEUE_BUDGET_MS, SECTIONS, SOURCE_REF,
    LearnedEvidence, _EvidenceBudget, _claim_units, current_chat_evidence,
    _lift_exact_veto, _matches_governed_claim, _norm_text, _resolve_evidence_budget,
    _veto_text,
)
from veil.brain.profile_maintenance import ProfileMaintenance, _paragraphs, preserved_lan_text, set_paragraphs, text_entries
from veil.brain.storage.brain_lock import write_lock
from veil.brain.storage.brain_migrate import _legacy_profile_snapshot, append_profile_revision, profile_revisions
from veil.brain.storage.primitives import json_fingerprint
from veil.core.agent_types import UserError, identity_fields, identity_text, preserve_identity_rows

SECTION_BUDGETS = {'facts': 3000, 'growth': 3000, 'relationship': 1500, 'ongoing': 900}
RELATIONSHIP_STATUSES = ('confirmed', 'uncertain', 'outdated')
RELATIONSHIP_SOURCES = ('user', 'evidence', 'character')
EVIDENCE_STATES = ('valid', 'partial_stale', 'invalid', 'unavailable', 'rebutted', 'none')
VERSION = 1
IDEMPOTENCY_LIMIT = 200
EXPLICIT_IDEMPOTENCY_LIMIT = 200
_REL_META_KEYS = ('sources', 'superseded_by', 'stale_ref', 'missing_refs', 'evidence_state', 'restored_from')


def _now():
    return datetime.now().astimezone().isoformat(timespec='microseconds')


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
        if not settings.get('learned') and settings['file'].endswith('.md'):
            settings = dict(settings, file=Path(settings['file']).with_suffix('.json').name,
                            legacy_file=settings.get('legacy_file', settings['file']),
                            facts_max_bytes=settings.get('facts_max_bytes') or settings.get('max_bytes', 3000))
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
                      'lan_text': _paragraphs(facts)},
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

    def _restore_legacy_facts_authorship(self, db, facts):
        if not facts['text'] or 'lan_text' in facts:
            return
        legacy = ''
        try:
            first = db.execute('SELECT change FROM revisions WHERE change IS NOT NULL ORDER BY seq LIMIT 1').fetchone()
            row = json.loads(first[0]) if first else {}
            if row['tool'] == 'migrate':
                legacy = json.loads(row['after'])['facts']['text']
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
            pass
        if not isinstance(legacy, str) or not legacy:
            legacy = self._legacy_text()
        original = set(_paragraphs(legacy))
        facts['lan_text'] = [p for p in _paragraphs(facts['text']) if p in original]

    def read(self):
        with self.lock:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self._storage() as db:
                    raw = self._current(db)
                    data = self._empty(self._legacy_text()) if raw is None else json.loads(raw)
                    self._upgrade_and_validate(data)
                    self._restore_legacy_facts_authorship(db, data['facts'])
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
            return data

    def _upgrade_and_validate(self, data):
        if not isinstance(data, dict) or data.get('version') != VERSION:
            raise UserError(f'{self.path.name} 版本或结构不对。请恢复上一个版本。')
        for section in SECTIONS:
            val = data.get(section)
            if not isinstance(val, dict) or not isinstance(val.get('text'), str):
                raise UserError(f'{self.path.name} 的 {section} 块不完整。请恢复上一个版本。')
            if not isinstance(val.get('updated_at', ''), str):
                raise UserError(f'{self.path.name} 的 {section}.updated_at 无效。')
        data.setdefault('relationship', {'items': [], 'vetoed': [], 'updated_at': ''})
        for key in ('ongoing', 'relationship'):
            block = data.get(key)
            if not isinstance(block, dict) or not isinstance(block.get('items'), list):
                raise UserError(f'{self.path.name} 的 {key} 块不完整。请恢复上一个版本。')
            for i, item in enumerate(block['items']):
                if not isinstance(item, dict):
                    continue  # The validator below reports the exact item number.
                if key == 'relationship':
                    block['items'][i] = identity_fields(item)
                else:
                    if item.get('status') == 'archived':
                        item['status'] = 'completed'
                    if item.get('status') == 'completed' and not isinstance(item.get('completed_at'), str):
                        item['completed_at'] = item.get('updated_at') or _now()
            self._validate_items(key, block['items'])
        vetoed = (data.get('relationship') or {}).get('vetoed')
        if vetoed is not None and not isinstance(vetoed, list):
            raise UserError(f'{self.path.name} 的 relationship.vetoed 无效。')

    @staticmethod
    def _validate_items(section, items):
        ongoing = section == 'ongoing'
        statuses = ('active', 'uncertain', 'completed') if ongoing else RELATIONSHIP_STATUSES
        extra = ('last_verified_at', 'completed_at') if ongoing else ('superseded_by', 'restored_from')
        seen = set()
        for idx, item in enumerate(items, 1):
            label = f'{section} 第 {idx} 条'
            if not isinstance(item, dict):
                raise UserError(f'{label}不是对象。')
            if not isinstance(item.get('id'), str) or not item['id']:
                raise UserError(f'{label}缺少 id。')
            if item['id'] in seen:
                raise UserError(f'{section} id 重复：{item["id"]}。')
            seen.add(item['id'])
            if not isinstance(item.get('text'), str) or not item['text'].strip():
                raise UserError(f'{label}正文为空。')
            if item.get('status') not in statuses:
                raise UserError(f'{label}状态无效。')
            sources = item.get('sources', [])
            if not isinstance(sources, list) or not all(isinstance(s, str) for s in sources):
                raise UserError(f'{label}来源无效。')
            for key in ('created_at', 'updated_at', *extra):
                if key in item and not isinstance(item[key], str):
                    raise UserError(f'{label} {key} 无效。')
            if ongoing:
                continue
            if item.get('source') not in RELATIONSHIP_SOURCES:
                raise UserError(f'relationship 第 {idx} 条来源无效。')
            for flag in ('locked', 'stale_ref'):
                if flag in item and type(item[flag]) is not bool:
                    raise UserError(f'relationship 第 {idx} 条 {flag} 无效。')
            if 'evidence_state' in item and item['evidence_state'] not in EVIDENCE_STATES:
                raise UserError(f'relationship 第 {idx} 条 evidence_state 无效。')
            if 'missing_refs' in item and (not isinstance(item['missing_refs'], list) or not all(isinstance(x, str) for x in item['missing_refs'])):
                raise UserError(f'relationship 第 {idx} 条 missing_refs 无效。')
            if not all(SOURCE_REF.fullmatch(s) for s in sources):
                raise UserError(f'relationship 第 {idx} 条 sources 里有不认识的引用：只接受 chat:/memory:/event:/long_task: 加编号。')

    # ---------- prompt blocks ----------

    def build_prompt(self):
        """Project all four sections from one snapshot, without changing any stored claim."""
        projection = {'stable': None, 'notes': '', 'ongoing': None, 'relationship_items': [], 'cross_section_conflicts': []}
        try:
            data = self.read()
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

        def rejected(text, explicit):
            return not explicit and (self._is_rebutted_by_lan(text, data)
                                     or any(_matches_governed_claim(text, old) for old in conflicts))

        def project_notes(section):
            block, kept, unit_number = data[section], [], 0
            explicit = block.get('lan_text') or []
            for para in re.split(r'\n[ \t]*\n', block['text'].strip()):
                para_kept = []
                for part in re.split(r'\n(?=(?:[-*+•]|\d{1,3}[.)])[ \t]+)', para):
                    if not part.strip():
                        continue
                    unit_number += 1
                    if rejected(part, para.strip() in explicit):
                        projection['cross_section_conflicts'].append(f'{section}:{unit_number}')
                    else:
                        para_kept.append(part)
                if para_kept:
                    kept.append('\n'.join(para_kept))
            return '\n\n'.join(kept)

        growth, facts = project_notes('growth'), project_notes('facts')
        projection['notes'] = facts + '\n' + growth
        if growth or facts:
            projection['stable'] = '\n\n'.join(
                prompts.text('memory.learned.' + key) + '\n' + value
                for key, value in (('growth', growth), ('facts', facts)) if value)

        ongoing, done = [], 0
        for item in data['ongoing']['items']:
            if item['status'] == 'completed':
                done += 1
            elif item['status'] in ('active', 'uncertain'):
                if rejected(item['text'], item.get('lan_text') is True):
                    projection['cross_section_conflicts'].append('ongoing:' + item['id'])
                else:
                    ongoing.append(f'- [{item["status"]} {item["id"]}] {item["text"].strip()}')
        lines = [prompts.text('memory.ongoing.header'), *ongoing] if ongoing else []
        if done:
            lines.append(prompts.text('memory.ongoing.done').format(count=done))
        projection['ongoing'] = '\n'.join(lines) or None
        return projection

    def relationship_items(self):
        try:
            return self.read()['relationship']['items']
        except UserError as exc:
            self._log_error('relationship_items', exc)
            return []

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
                    append_profile_revision(db, json.dumps(saved, ensure_ascii=False), json.dumps(change, ensure_ascii=False))
            except (OSError, sqlite3.Error, ValueError, TypeError, KeyError) as exc:
                raise UserError(f'保存 {self.path.name} 及版本历史失败：{exc}。修改没有保存。') from exc

    @staticmethod
    def _operation_identity(name, args, operation_id=None):
        explicit = args.get('idempotency_key') if isinstance(args, dict) else None
        payload = {k: v for k, v in (args or {}).items() if k != 'idempotency_key'}
        if isinstance(payload.get('sources'), list):
            payload['sources'] = sorted(str(item) for item in payload['sources'])
        fingerprint = json_fingerprint([name, payload])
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
                    snapshots = [(row, side, json.loads(row[side])) for row in rows for side in ('before', 'after')
                                 if row.get(side) and 'citations' in row[side]]
                    if snapshots:
                        budget = _EvidenceBudget(EVIDENCE_QUEUE_BUDGET_MS)
                        self._recheck_notes([data for _, _, data in snapshots], self._chat_user_index(budget), budget, _now())
                        for row, side, data in snapshots:
                            row[side] = json.dumps(data, ensure_ascii=False)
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

    @contextmanager
    def _manual_save(self, section, expected, force=False, *, operation=None):
        with self.lock:
            data = self.read()
            block = data[section]
            if not force and expected is not None and block.get('updated_at', '') != expected:
                raise UserError('你打开之后这一块又改过；请先刷新，或用“覆盖他的版本”保存。')
            before, stamp = copy.deepcopy(data), _now()
            yield data, block, stamp
            if operation and block == before[section]:
                return
            block['updated_at'] = stamp
            if not operation:
                self._retire_rebutted_items(data, stamp)
                for name in SECTIONS:
                    old, new = before[name], data[name]
                    if old.get('citations') and old['text'] != new['text']:
                        by_text = {}
                        for row in text_entries(name, old):
                            by_text.setdefault(row['text'], []).append(old['citations'].get(row['id']))
                        new['citations'] = {r['id']: refs for r in text_entries(name, new)
                                            if (pool := by_text.get(r['text'])) and (refs := pool.pop(0))}
            self._check_section_budget(data, section, before_bytes=self._section_bytes(before, section))
            self._commit_with_version(operation or f'save_{section}', before, data)

    def save_section(self, section, text, expected_updated_at=None, force=False):
        if section not in SECTIONS:
            raise UserError('只能保存 facts 或 growth。')
        if not isinstance(text, str):
            raise UserError('内容必须是文字。')
        with self._manual_save(section, expected_updated_at, force) as (data, block, stamp):
            old_units, new_units = set(_claim_units(block['text'])), set(_claim_units(text))
            for unit in sorted(old_units - new_units):
                _veto_text(block, unit, stamp, 'lan_edited')
            for unit in sorted(new_units - old_units):
                _lift_exact_veto(block, unit)
            if text != block['text']:
                block['lan_text'] = preserved_lan_text(block['text'], text, block.get('lan_text'))
            block['text'] = text
        return data

    def save_relationship(self, items, expected_updated_at=None, force=False):
        """Lan's edits to the relationship base. Her text & locks always win."""
        if not isinstance(items, list):
            raise UserError('relationship 必须是条目列表。')
        with self._manual_save('relationship', expected_updated_at, force) as (data, rel_block, stamp):
            stored = {it['id']: it for it in rel_block['items']}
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
            self._validate_items('relationship', cleaned)
            rel_block['items'] = cleaned
        return data

    def set_relationship_lock(self, item_id, locked, expected_updated_at=None):
        if not isinstance(item_id, str) or not item_id:
            raise UserError('缺少条目 id。')
        with self._manual_save('relationship', expected_updated_at, operation='lock_relationship') as (data, block, stamp):
            target = next((r for r in block['items'] if r['id'] == item_id), None)
            if target is None:
                raise UserError(f'找不到关系条目：{item_id}。')
            if locked:
                target['locked'] = True
            else:
                target.pop('locked', None)
            target['updated_at'] = stamp
            return data

    def restore_relationship_item(self, item_id, expected_updated_at=None):
        """Restore an outdated relationship item as a new current item owned by Lan."""
        if not isinstance(item_id, str) or not item_id:
            raise UserError('缺少要恢复的条目 id。')
        with self._manual_save('relationship', expected_updated_at, operation='restore_relationship') as (data, block, stamp):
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
            new_item = {'id': uuid.uuid4().hex[:12], 'text': text, 'status': 'confirmed', 'source': 'user',
                        'sources': list(source_item.get('sources') or []), 'restored_from': item_id,
                        'created_at': stamp, 'updated_at': stamp}
            for row in to_retire:
                row.update(status='outdated', superseded_by=new_item['id'], updated_at=stamp)
            items.append(new_item)
            _lift_exact_veto(block, text)
            self._validate_items('relationship', items)
            return data

    def _recheck_notes(self, snapshots, index, budget, stamp):
        blocks = [(name, data[name]) for data in snapshots for name in SECTIONS if data[name].get('citations')]
        ongoing = [(data['ongoing'], item) for data in snapshots for item in data['ongoing']['items']
                   if item.get('citations')]
        refs = {ref for _, block in blocks for proof in block['citations'].values() for ref in proof}
        refs.update(ref for _, item in ongoing for ref in item['citations'])
        if not refs:
            return
        check = self._evaluate_sources(refs, chat_index=index, budget=budget)
        if check['source_unavailable']:
            raise UserError('资料来源暂时无法核对。')

        def remaining(proof):
            valid, changed = {}, False
            for ref, versions in proof.items():
                if ref in check['missing_refs']:
                    changed = True
                elif versions.items() <= check['versions'].get(ref, {}).items():
                    valid[ref] = versions
                else:
                    # After regrouping keep the original messages, never a new event's unrelated evidence.
                    for mid, version in versions.items():
                        if current_chat_evidence(index.get(mid), None, None, None, version=version):
                            valid['chat:' + mid] = {mid: version}
                        else:
                            changed = True
            return valid, changed

        for name, block in blocks:
            paragraphs = []
            for row in text_entries(name, block):
                proof = block['citations'].get(row['id'], {})
                valid, changed = remaining(proof) if not row['requires_approval'] else (proof, False)
                if valid != proof:
                    block['updated_at'] = stamp
                if not changed:
                    paragraphs.append((row['text'], valid))
                elif valid:
                    paragraphs.append(('[Source changed. Revisit remaining references in profile_sheet.]', valid))
            set_paragraphs(block, name, paragraphs)
        for block, item in ongoing:
            if item.get('lan_text') or item.get('lan_completed'):
                continue
            valid, changed = remaining(item['citations'])
            if valid != item['citations']:
                item.update(sources=list(valid), citations=valid, updated_at=stamp)
                block['updated_at'] = stamp
            if changed:
                item.update(status='uncertain', text='[Source changed. Revisit this open matter.]')
                item.pop('completed_at', None)

    def reverify_relationship_evidence(self):
        """Re-verify all active relationship items and persist updated stale_ref/degradation."""
        with self.lock:
            data = self.read()
            block = data.get('relationship') or {}
            items = block.get('items') or []
            before, stamp = copy.deepcopy(data), _now()
            budget = _EvidenceBudget(EVIDENCE_QUEUE_BUDGET_MS)
            if not items and not any(data[s].get('citations') for s in SECTIONS) and not any(
                    i.get('citations') for i in data['ongoing']['items']):
                return {'changed': False, 'items': []}
            chat_index = self._chat_user_index(budget)
            self._recheck_notes([data], chat_index, budget, stamp)
            for item in items:
                if not isinstance(item, dict) or item.get('status') not in ('confirmed', 'uncertain'):
                    continue
                sources = item.get('sources') or []
                if not sources and item.get('source') != 'evidence':
                    continue
                ev = self._evaluate_sources(sources, claim_text=item['text'], data=data, chat_index=chat_index,
                                            budget=budget, cited_at=item.get('created_at') or '')
                missing_refs = ev['missing_refs']
                if ev['source_unavailable']:
                    missing_refs = sorted(set(missing_refs).union(item.get('missing_refs') or []))
                ev_state = ev['evidence_state']
                item['evidence_state'] = 'partial_stale' if missing_refs and ev_state == 'valid' else ev_state
                if missing_refs:
                    item.update(stale_ref=True, missing_refs=missing_refs)
                else:
                    item.pop('missing_refs', None)
                    item.pop('stale_ref', None)
                if (item.get('status') == 'confirmed' and item.get('source') == 'evidence'
                        and not item.get('locked') and ev_state in ('invalid', 'rebutted', 'none')):
                    item.update(status='uncertain', source='character', updated_at=stamp)
            changed = data != before
            if changed:
                if block != before['relationship']:
                    block['updated_at'] = stamp
                self._commit_with_version('reverify_relationship', before, data)
            return {'changed': changed, 'items': [dict(i) for i in items if isinstance(i, dict)]}

    def status(self, with_text=True):
        try:
            data = self.read()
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
                    'entries': text_entries(sec, data[sec]) if with_text else [],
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
            if name == 'profile_sheet':
                return self.profile_manifest(args)
            if name == 'jot_about_lan':
                return self.profile_edit(args, **kwargs)
            if name == 'ongoing':
                return self._invoke_ongoing(args, operation_id, **kwargs)
            return 'Unknown profile tool.', '被拒绝', name
        except UserError as exc:
            self._log_error(name, exc)
            return str(exc), '被拒绝', name
