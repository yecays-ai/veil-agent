"""Resolve the chat and Brain evidence behind Learned Context."""
import json
import re
import sqlite3
import time

from veil.brain.storage.brain_events import STAGE_EVIDENCE, chat_revisions
from veil.brain.storage.brain_read import connect_readonly
from veil.brain.storage.primitives import SOURCE_REF, norm_text as _norm_text
from veil.core.agent_types import character_can_read_chat, character_chat_text, identity_text, message_id_for, timeline_time, whisper_payload

SECTIONS = ('facts', 'growth')
ALL_SECTIONS = ('facts', 'growth', 'relationship', 'ongoing')
SOURCE_RANK = {'user': 3, 'evidence': 2, 'character': 1}
CHAT_SCAN_CHUNK = 1 << 20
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


def chat_quote_matches(quote, original, limit):
    text = ' '.join(original.split())
    return quote == text or quote == text[:limit]


def current_chat_evidence(row, quote, revision_at, limit):
    if not row or row['role'] != 'user':
        return False
    if quote is not None:
        return chat_quote_matches(quote, row['text'], limit)
    return not revision_at or timeline_time(row.get('edited_at')) <= timeline_time(revision_at)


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
                carry = b''
                while True:
                    if budget is not None and budget.expired():
                        return None
                    chunk = handle.read(CHAT_SCAN_CHUNK)
                    if not chunk:
                        break
                    *lines, carry = (carry + chunk).split(b'\n')
                    for line in lines:
                        if not line.strip():
                            continue
                        seq += 1
                        if (seq & 1023) == 0 and budget is not None and budget.expired():
                            return None
                        try:
                            row = json.loads(line.decode('utf-8'))
                        except ValueError:
                            continue
                        if not isinstance(row, dict):
                            continue
                        mid = message_id_for(row) if whisper_payload(row.get('content')) else row.get('message_id') or row.get('id')
                        if not isinstance(mid, str) or not SOURCE_REF.fullmatch(f'chat:{mid}') or (ids is not None and mid not in ids):
                            continue
                        text = character_chat_text(row.get('content') if 'content' in row else row.get('text'), mid)
                        if (mid not in seen and not row.get('recalled') and row.get('role') in roles and character_can_read_chat(row)
                                and isinstance(text, str) and text.strip() and '\ufffd' not in text):
                            seen[mid] = {'role': row['role'], 'text': text, 'edited_at': row.get('edited_at'),
                                         'time': row.get('time') if isinstance(row.get('time'), str) else '', 'seq': seq}
                        else:
                            seen[mid] = None
        except OSError:
            return None
        return None if (budget is not None and budget.expired()) else {k: v for k, v in seen.items() if v is not None}

    def _chat_lookup(self, mid, budget=None, chat_index=None):
        if not isinstance(mid, str) or not mid:
            return None, 'missing'
        if chat_index is None:
            chat_index = self._chat_user_index(budget, ids={mid})
        if chat_index is None:
            return None, 'unavailable'
        info = chat_index.get(mid)
        return (dict(info), 'ok') if info is not None else (None, 'missing')

    def _resolve_db_evidence(self, pointer_kind, pointer_id, chat_index, budget=None):
        """Resolve event/memory pointers with bounded pages and one shared wall-clock budget."""
        result = {'exists': False, 'unavailable': False, 'missing_origin': False,
                  'origins': set(), 'infos': {}, 'truncated': False, 'scanned': 0}
        try:
            (self.root / 'brain.db').stat()
        except FileNotFoundError:
            return result
        except OSError:
            return {**result, 'unavailable': True}
        if budget is not None and budget.expired():
            return {**result, 'unavailable': True, 'reason': 'evidence_budget_exhausted'}
        remaining = budget.remaining() if budget is not None else 1.0
        timeout = next((e for e in (1, .8, .4, .2, .1) if e <= remaining), .05)
        conn = None
        try:
            conn = connect_readonly(self.root / 'brain.db', timeout=timeout)
            conn.execute('BEGIN')
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            memory_id = pointer_id
            if pointer_kind == 'event':
                if 'events' not in tables or (ev := conn.execute('SELECT memory_id FROM events WHERE event_id=?', (pointer_id,)).fetchone()) is None:
                    return result
                memory_id = ev['memory_id']
            if (pointer_kind == 'memory' or memory_id) and (
                'memories' not in tables or conn.execute(
                    'SELECT 1 FROM memories WHERE id=? AND is_tombstone=0 AND is_deleted=0', (memory_id,)).fetchone() is None
            ):
                return result
            result['exists'] = True
            if chat_index is None:
                return {**result, 'unavailable': True}

            def verify(mid, copied):
                if not isinstance(mid, str):
                    result['missing_origin'] = True
                    return
                raw, status = self._chat_lookup(mid, budget, chat_index=chat_index)
                if status == 'unavailable':
                    result['unavailable'] = True
                elif raw and isinstance(copied, str) and copied.strip() and ' '.join(copied.split()) == ' '.join(raw['text'].split()):
                    result['origins'].add(mid)
                    result['infos'][mid] = raw
                else:
                    result['missing_origin'] = True

            def read_pages(sql, owner, pages, size=50):
                cursor = None
                for _ in range(pages):
                    if budget is not None and budget.expired():
                        result.update(unavailable=True, reason='evidence_budget_exhausted')
                        return
                    if cursor is None:
                        cursor = conn.execute(sql + ' LIMIT ?', (owner, pages * size))
                    yield cursor.fetchmany(size)

            revisions = {}
            if 'event_ledger' in tables and 'events' in tables:
                owner = 'event_id' if pointer_kind == 'event' else 'memory_id'
                revisions = chat_revisions(conn, (r[0] for r in conn.execute(f'SELECT event_id FROM events WHERE {owner}=?', (pointer_id,))))
                for revision in revisions.values():
                    for mid in revision['source'].get('message_ids', []):
                        raw = chat_index.get(mid) if isinstance(mid, str) else None
                        if current_chat_evidence(raw, None, revision.get('at'), None):
                            result['origins'].add(mid)
                            result['infos'][mid] = raw
                        else:
                            result['missing_origin'] = True
                for rows in read_pages(f"SELECT event_id,id,payload_json FROM {STAGE_EVIDENCE} WHERE {owner}=? ORDER BY ledger_seq DESC,id DESC",
                                       pointer_id, EVIDENCE_STAGE_PAGES, EVIDENCE_PAGE_ROWS):
                    result['scanned'] += len(rows)
                    for row in rows:
                        if row['event_id'] in revisions and row['id'] <= revisions[row['event_id']]['ledger_id']:
                            continue
                        try:
                            payload = json.loads(row['payload_json'])
                        except (ValueError, TypeError):
                            continue
                        if isinstance(payload, dict) and payload.get('kind') == 'chat' and payload.get('role') == 'user':
                            verify(payload.get('message_id'), payload.get('text'))
                    if result['origins'] or len(rows) < EVIDENCE_PAGE_ROWS:
                        break
                else:
                    result.update(truncated=True, unavailable=True, reason='evidence_window_truncated')

            if memory_id and not revisions and 'quotes' in tables:
                quote_texts, quote_truncated = set(), False
                for rows in read_pages("SELECT text FROM quotes WHERE memory_id=? AND speaker='user' ORDER BY ord,rowid",
                                       memory_id, EVIDENCE_QUOTE_PAGES):
                    quote_texts.update(' '.join(t.split()) for (t,) in rows if isinstance(t, str) and t.strip())
                    if len(rows) < 50:
                        break
                else:
                    quote_truncated = True
                if quote_texts and 'sources' in tables:
                    for rows in read_pages(
                        "SELECT ref FROM sources WHERE memory_id=? AND kind='chat' "
                        "AND (status IS NULL OR status IN ('', 'active', 'verified')) ORDER BY ord,rowid",
                        memory_id, EVIDENCE_SOURCE_PAGES,
                    ):
                        for (ref,) in rows:
                            mid = ref.removeprefix('chat:') if isinstance(ref, str) else None
                            if (raw := chat_index.get(mid)) and ' '.join(raw['text'].split()) in quote_texts:
                                result['origins'].add(mid)
                                result['infos'][mid] = raw
                        if result['origins'] or len(rows) < 50:
                            break
                    else:
                        quote_truncated = True
                if quote_texts and not result['origins']:
                    if quote_truncated or (budget is not None and budget.expired()):
                        result.update(truncated=True, unavailable=True)
                        result.setdefault('reason', 'evidence_window_truncated')
                    else:
                        result['missing_origin'] = True
            return result
        except (sqlite3.Error, OSError, ValueError):
            return dict(exists=False, unavailable=True, missing_origin=False, origins=set(), infos={}, truncated=False, scanned=0)
        finally:
            if conn is not None:
                conn.close()

    def _evaluate_sources(self, sources, claim_text='', data=None, *, chat_index=None, budget=None, cited_at=None):
        """Unified strict evidence verification entry point."""
        budget = _EvidenceBudget(self.evidence_budget_ms) if budget is None else budget
        chat_index = self._chat_user_index(budget) if chat_index is None else chat_index
        kept_refs, dropped, missing_refs, resolved_infos, provenance = [], [], [], {}, {}
        any_unavailable = chat_index is None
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
                if info is None or (cited_at is not None and info.get('edited_at')
                                    and timeline_time(info['edited_at']) > timeline_time(cited_at)):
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
                if resolved['origins'] and not origins:
                    resolved['missing_origin'] = True
                if not resolved['unavailable'] and (not resolved['exists'] or resolved['missing_origin']):
                    missing_refs.append(source)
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
            'raw_provenance': provenance, 'source_unavailable': any_unavailable, 'chat_index': resolved_infos,
            'evidence_state': evidence_state, 'rebutted': rebutted, 'budget_exhausted': budget.expired(),
        }

    def _is_rebutted_by_lan(self, claim_text, data, *, section=None):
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
