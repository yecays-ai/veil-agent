"""Resolve the chat and Brain evidence behind Learned Context."""
from contextlib import closing
import json
import re
import sqlite3
import time

from veil.brain.memory_tool_protocol import turn_provenance
from veil.brain.storage.brain_events import STAGE_EVIDENCE, chat_revisions
from veil.brain.storage.brain_read import connect_readonly, user_stage_citations
from veil.brain.storage.primitives import ACTIVE_MEMORY_SQL, SOURCE_REF, norm_text as _norm_text, sha256_hex
from veil.core.agent_types import (
    UserError, character_chat_text, identity_text, is_shared_chat_message, message_id_for, timeline_time, whisper_payload,
)
from veil.core.facts import visible_activity

SECTIONS = ('facts', 'growth')
ALL_SECTIONS = ('facts', 'growth', 'relationship', 'ongoing')
SOURCE_RANK = {'user': 3, 'evidence': 2, 'character': 1}
EVIDENCE_BUDGET_MS = 1200
EVIDENCE_QUEUE_BUDGET_MS = 3000
EVIDENCE_PAGE_ROWS = 200
EVIDENCE_QUOTE_PAGES = 4
EVIDENCE_SOURCE_PAGES = 4
EVIDENCE_STAGE_PAGES = 5


def _resolve_evidence_budget(settings, default_ms=EVIDENCE_BUDGET_MS):
    raw = settings.get('evidence_budget_ms') if isinstance(settings, dict) else None
    return raw if type(raw) is int and 100 <= raw <= 10000 else default_ms


class _EvidenceBudget:
    """Monotonic deadline shared by every evidence query in one verification pass."""
    __slots__ = ('deadline',)

    def __init__(self, milliseconds):
        self.deadline = time.monotonic() + max(0.05, float(milliseconds) / 1000.0)

    def expired(self):
        return time.monotonic() >= self.deadline

    def remaining(self):
        return max(0.0, self.deadline - time.monotonic())


def _claim_units(text):
    return [p.strip() for p in re.split(r'\n+|(?<=[.!?;])\s+|(?<=[。！？；])', text) if p.strip()]


def _matches_governed_claim(text, reference):
    """Normalized exact match of whole text or one claim unit (veto check, not entailment)."""
    right = _norm_text(reference).rstrip('.!?。！？;；')
    if not right:
        return False
    return any(re.sub(r'^\s*(?:[-*+•]\s+|\d+[.)]\s+)', '', _norm_text(c)).rstrip('.!?。！？;；') == right
               for c in (text, *_claim_units(text)))


def _veto_text(block, text, now, reason, item_id=None):
    norm = _norm_text(text)
    if not norm:
        return
    rows = block.setdefault('vetoed', [])
    if not any(isinstance(v, dict) and v.get('norm_text') == norm for v in rows):
        rows.append({'id': item_id, 'text': text, 'norm_text': norm, 'vetoed_at': now, 'reason': reason})


def _lift_exact_veto(block, text):
    norm = _norm_text(text)
    if block.get('vetoed'):
        block['vetoed'] = [r for r in block['vetoed'] if not (isinstance(r, dict) and r.get('norm_text') == norm)]


def chat_unchanged_since(row, saved_at):
    """An ID alone cannot identify the original text after a later edit."""
    if not row:
        return False
    edited = row.get('edited_at')
    return not edited or float('-inf') < timeline_time(edited) <= timeline_time(saved_at)


def message_version(role, text, edited_at):
    return sha256_hex(role + '\n' + ' '.join(text.split()) + ('\n' + edited_at if edited_at else ''))


def current_chat_evidence(row, quote, saved_at, limit, *, role='user', version=None):
    if not row or row['role'] != role:
        return False
    if version:
        return message_version(role, row['text'], row.get('edited_at')) == version
    if quote is None:
        return chat_unchanged_since(row, saved_at)
    text = ' '.join(row['text'].split())
    # A clipped prefix cannot vouch for an edited suffix.
    if limit and len(quote) == limit:
        return quote == text[:limit] and chat_unchanged_since(row, saved_at)
    return quote == text


def _pages(db, query, key, budget, pages, size=50):
    if budget.expired():
        return
    cursor = db.execute(query + ' LIMIT ?', (key, pages * size))
    for _ in range(pages):
        if budget.expired():
            return
        yield cursor.fetchmany(size)


class LearnedEvidence:
    """Resolve and verify source records without changing the profile."""

    def _chat_user_index(self, budget=None, *, ids=None):
        return self.chat_index(self.root / 'chat.jsonl', budget, ids=ids)

    @staticmethod
    def chat_index(path, budget=None, *, ids=None, roles=('user',)):
        """One read-only scan of complete lines in chat.jsonl for a verification pass."""
        if (ids is not None and not ids) or not path.exists():
            return {}
        seen, seq = {}, 0
        try:
            with path.open('rb') as handle:
                for n, line in enumerate(handle):
                    if not (n % 1024) and budget is not None and budget.expired():
                        return None
                    if not line.endswith(b'\n') or not line.strip():
                        continue
                    seq += 1
                    try:
                        row = json.loads(line.decode('utf-8'))
                    except ValueError:
                        continue
                    if not isinstance(row, dict):
                        continue
                    mid = message_id_for(row) if whisper_payload(row.get('content')) else row.get('message_id') or row.get('id')
                    if not isinstance(mid, str) or not SOURCE_REF.fullmatch(f'chat:{mid}') or (ids is not None and mid not in ids):
                        continue
                    text = character_chat_text(row.get('content', row.get('text')), mid)
                    if (mid not in seen and row.get('role') in roles and is_shared_chat_message(row)
                            and isinstance(text, str) and text.strip() and '\ufffd' not in text):
                        seen[mid] = {'role': row['role'], 'text': text, 'edited_at': row.get('edited_at'),
                                     'time': row.get('time') if isinstance(row.get('time'), str) else '', 'seq': seq}
                    else:
                        seen[mid] = None
        except OSError:
            return None
        return None if (budget is not None and budget.expired()) else {k: v for k, v in seen.items() if v is not None}

    def _resolve_db_evidence(self, pointer_kind, pointer_id, chat_index, budget):
        result = {'unavailable': False, 'missing_origin': True, 'infos': {}}
        path = self.root / 'brain.db'
        try:
            if not path.is_file():
                return result
            if budget.expired():
                return dict(result, unavailable=True)
            with closing(connect_readonly(path, timeout=min(1.0, budget.remaining()))) as db:
                db.execute('BEGIN')
                tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                mid = pointer_id
                if pointer_kind == 'event':
                    row = db.execute('SELECT memory_id FROM events WHERE event_id=?', (pointer_id,)).fetchone() if 'events' in tables else None
                    if not row:
                        return result
                    mid = row[0]
                if mid and ('memories' not in tables or not db.execute(
                        'SELECT 1 FROM memories WHERE id=? AND is_tombstone=0 AND is_deleted=0', (mid,)).fetchone()):
                    return result
                if mid and 'delete_requests' in tables and not db.execute(
                        f"SELECT 1 FROM memories m WHERE m.id=? AND {ACTIVE_MEMORY_SQL}", (mid,)).fetchone():
                    return result
                result['missing_origin'] = False
                if {'event_ledger', 'events'} <= tables:
                    if self._stage_origins(db, pointer_kind, pointer_id, mid, chat_index, budget, result):
                        return result
                if mid and 'quotes' in tables:
                    self._card_origins(db, tables, mid, chat_index, budget, result)
            return result
        except (sqlite3.Error, OSError, ValueError):
            return {'unavailable': True, 'missing_origin': False, 'infos': {}}

    @staticmethod
    def _stage_origins(db, kind, key, memory_id, chat_index, budget, result):
        def verify(mid, quote=None, stamp=None, version=None):
            raw = chat_index.get(mid) if isinstance(mid, str) else None
            if current_chat_evidence(raw, quote, stamp, None, version=version):
                result['infos'][mid] = raw
            else:
                result['missing_origin'] = True

        owner = 'event_id' if kind == 'event' else 'memory_id'
        event_payload = bool(db.execute("SELECT 1 FROM pragma_table_info('events') WHERE name='payload_json'").fetchone())
        fields = 'status,payload_json' if event_payload else 'NULL,NULL'
        events = db.execute(f"SELECT event_id,{fields} FROM events WHERE {owner}=?", (key,)).fetchall()
        cards = [memory_id] if memory_id and not events else []
        revisions = chat_revisions(db, [r[0] for r in events], cards=cards, event_payload=event_payload)
        for revision in revisions.values():
            for mid in revision['source'].get('message_ids', []):
                verify(mid, stamp=revision.get('at'))
        # A merged source can cite only its own moved stages.
        moved = {sid: eid for eid, status, raw in events if status == 'merged'
                 for sid in json.loads(raw or '{}').get('story_coverage') or ()}
        where = f'{owner}=?'
        if moved:
            where, key = 'stage_id IN (SELECT value FROM json_each(?))', json.dumps(list(moved))
        query = f"SELECT event_id,memory_id,stage_id,payload_json,id FROM {STAGE_EVIDENCE} WHERE {where} ORDER BY ledger_seq DESC,id DESC"
        for rows in _pages(db, query, key, budget, EVIDENCE_STAGE_PAGES, EVIDENCE_PAGE_ROWS):
            for _, _, _, mid, proof in user_stage_citations(rows, revisions, moved):
                verify(mid, ' '.join((proof.get('text') or '').split()), version=proof.get('version'))
            if result['infos'] or len(rows) < EVIDENCE_PAGE_ROWS:
                break
        else:
            result['unavailable'] = True
        return bool(revisions)

    @staticmethod
    def _card_origins(db, tables, mid, chat_index, budget, result):
        quotes = "SELECT text FROM quotes WHERE memory_id=? AND speaker='user' ORDER BY ord,rowid"
        texts, truncated = set(), False
        for rows in _pages(db, quotes, mid, budget, EVIDENCE_QUOTE_PAGES):
            texts.update(' '.join(t.split()) for t, in rows if isinstance(t, str) and t.strip())
            if len(rows) < 50:
                break
        else:
            truncated = True
        if texts and 'sources' in tables:
            sources = ("SELECT ref FROM sources WHERE memory_id=? AND kind='chat' "
                       "AND (status IS NULL OR status IN ('', 'active', 'verified')) ORDER BY ord,rowid")
            for rows in _pages(db, sources, mid, budget, EVIDENCE_SOURCE_PAGES):
                for ref, in rows:
                    cid = ref.removeprefix('chat:') if isinstance(ref, str) else None
                    if (raw := chat_index.get(cid)) and ' '.join(raw['text'].split()) in texts:
                        result['infos'][cid] = raw
                if result['infos'] or len(rows) < 50:
                    break
            else:
                truncated = True
        if texts and not result['infos']:
            result['unavailable' if truncated or budget.expired() else 'missing_origin'] = True

    def _evaluate_sources(self, sources, claim_text='', data=None, *, chat_index=None, budget=None, cited_at=None, completing=False):
        """Unified strict evidence verification entry point."""
        budget = _EvidenceBudget(self.evidence_budget_ms) if budget is None else budget
        chat_index = self._chat_user_index(budget) if chat_index is None else chat_index
        kept_refs, dropped, missing_refs, resolved_infos, provenance = [], [], [], {}, {}
        any_unavailable = chat_index is None
        activities = None
        live = turn_provenance.get() or {}
        for source in dict.fromkeys(s for s in (sources or []) if isinstance(s, str)):
            if not SOURCE_REF.fullmatch(source):
                dropped.append(source)
                continue
            if budget.expired():
                any_unavailable = True
                kept_refs.append(source)
                continue
            kind, _, value = source.partition(':')
            if chat_index is None and kind != 'long_task':
                kept_refs.append(source)
                continue
            if kind == 'chat':
                # Edits keep the bubble ID, but a later version cannot support an earlier citation.
                info = chat_index.get(value)
                if info is None or (cited_at is not None and not chat_unchanged_since(info, cited_at)):
                    dropped.append(source)
                    missing_refs.append(source)
                    continue
                origins, resolved_infos[value] = {value}, info
            elif kind in ('event', 'memory'):
                resolved = self._resolve_db_evidence(kind, value, chat_index, budget)
                any_unavailable |= resolved['unavailable']
                # A later event update cannot retroactively supply proof for an earlier claim.
                origins = {mid for mid, raw in resolved['infos'].items() if not cited_at
                           or max(timeline_time(raw.get('time')), timeline_time(raw.get('edited_at'))) <= timeline_time(cited_at)}
                resolved_infos.update((mid, resolved['infos'][mid]) for mid in origins)
                if resolved['infos'] and not origins:
                    resolved['missing_origin'] = True
                if not resolved['unavailable'] and resolved['missing_origin']:
                    missing_refs.append(source)
            elif kind == 'autonomy':
                if source == live.get('activity_id'):
                    tools = live.get('completed_tools', [])
                else:
                    if activities is None:
                        from veil.system.ledger_recovery import Store
                        rows = Store(self.root.parent).read_incremental(f'{self.root.name}/autonomy.jsonl')
                        activities = {r['started_at']: r for r in rows if isinstance(r, dict) and r.get('started_at')}
                    row = activities.get(value)
                    if not row or not visible_activity(row):
                        missing_refs.append(source)
                        continue
                    tools = row.get('tools') or []
                if completing and not any(t.get('state') == '成功' for t in tools):
                    missing_refs.append(source)
                    continue
                kept_refs.append(source)
                continue
            else:
                kept_refs.append(source)
                continue
            kept_refs.append(source)
            provenance[source] = sorted(origins)
        rebutted = self._is_rebutted_by_lan(claim_text, data)
        evidence_state = ('rebutted' if rebutted else ('partial_stale' if missing_refs else 'valid') if resolved_infos
                          else ('unavailable' if any_unavailable else ('invalid' if missing_refs else 'none')))
        return {
            'kept_refs': kept_refs, 'dropped': dropped, 'missing_refs': missing_refs,
            'valid_origin_count': len(resolved_infos),
            'raw_origins': [
                {'id': 'chat:' + mid, 'text': resolved_infos[mid]['text'], 'seq': resolved_infos[mid].get('seq', 0),
                 **({'question': resolved_infos[mid]['question']} if 'question' in resolved_infos[mid] else {})}
                for mid in sorted(resolved_infos)
            ],
            'versions': {ref: {mid: message_version('user', resolved_infos[mid]['text'], resolved_infos[mid].get('edited_at'))
                               for mid in ids} for ref, ids in provenance.items()},
            'raw_provenance': provenance, 'source_unavailable': any_unavailable, 'chat_index': resolved_infos,
            'evidence_state': evidence_state, 'rebutted': rebutted, 'budget_exhausted': budget.expired(),
        }

    def _citation_versions(self, refs, *, completing=False):
        if not refs:
            return {}
        live = turn_provenance.get() or {}
        expected = live.get('chat_versions', {})
        evidence = self._evaluate_sources(refs, completing=completing)
        versions = evidence['versions']
        if evidence['source_unavailable'] or evidence['missing_refs'] or evidence['dropped']:
            raise UserError('Source does not exist, changed or lacks a receipt. Cite a real user message or current record. Nothing was changed.')
        for ref in refs:
            kind, _, key = ref.partition(':')
            if kind == 'chat' and key in expected and versions[ref][key][:16] != expected[key]:
                raise UserError('Message changed since reading. Check dig_back again.')
            if kind == 'long_task':
                path = self.root / 'long-task.json'
                task = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
                if task.get('task_id') != key or (completing and task.get('status') != 'completed'):
                    raise UserError('Check the task ID and completion state. Nothing was changed.')
            versions.setdefault(ref, {})
        return versions

    def _is_rebutted_by_lan(self, claim_text, data):
        if not _norm_text(claim_text) or not isinstance(data, dict):
            return False
        if any(isinstance(v, dict) and _matches_governed_claim(claim_text, v.get('text', ''))
               for k in ALL_SECTIONS for v in (data.get(k) or {}).get('vetoed') or []):
            return True
        return any(isinstance(it, dict) and it.get('status') == 'outdated' and it.get('source') == 'user'
                   and _matches_governed_claim(claim_text, it.get('text', ''))
                   for it in (data.get('relationship') or {}).get('items') or [])

    def _retire_rebutted_items(self, data, now):
        vetoed = {r['norm_text'] for sec in ALL_SECTIONS for r in data[sec].get('vetoed', []) if isinstance(r, dict) and r.get('norm_text')}
        for sec in SECTIONS:
            block, mine = data[sec], data[sec].get('lan_text') or []
            parts = re.split(r'\n[ \t]*\n', block['text'].strip())
            kept = [p for p in parts if p.strip() in mine or _norm_text(p) not in vetoed]
            if kept != parts:
                block.update(text='\n\n'.join(kept), updated_at=now)
        block = data['relationship']
        for item in block['items']:
            if (isinstance(item, dict) and item.get('status') in ('confirmed', 'uncertain')
                    and item.get('source') != 'user' and not item.get('locked')
                    and self._is_rebutted_by_lan(item.get('text'), data)):
                item.update(status='outdated', updated_at=now)
                block['updated_at'] = now

    def _automatic_write_error(self, data, text, *, source='character', previous=None):
        rank = SOURCE_RANK[source]
        if previous and (previous.get('locked') or previous.get('source') == 'user' or SOURCE_RANK.get(previous.get('source'), 1) > rank):
            return 'This cognition is locked or has a higher-priority source; nothing was changed.'
        if not text:
            return None
        if self._is_rebutted_by_lan(text, data):
            return identity_text('This cognition was already vetoed or corrected by {user_name}; nothing was changed.', getattr(self, 'cfg', None))
        if any(it is not previous and it['status'] != 'outdated'
               and (it.get('locked') or SOURCE_RANK.get(it.get('source'), 1) > rank)
               and _matches_governed_claim(text, it['text']) for it in data['relationship']['items']):
            return 'This overlaps a locked or higher-priority relationship cognition; nothing was changed.'
        return None

    def _relationship_provenance(self, status, sources, claim_text='', data=None):
        ev = self._evaluate_sources(sources, claim_text=claim_text, data=data)
        rebutted, supported = ev['rebutted'], not ev['rebutted'] and ev['valid_origin_count'] >= 1
        return {
            'status': 'confirmed' if supported and status == 'confirmed' else 'uncertain',
            'source': 'evidence' if supported else 'character',
            'sources': ev['kept_refs'], 'dropped_sources': ev['dropped'], 'missing_refs': ev['missing_refs'],
            'evaluation': ev, 'evidence_state': ev['evidence_state'],
            'downgraded': not supported and status == 'confirmed', 'rebutted': rebutted,
        }
