"""Resolve the chat and Brain evidence behind Learned Context."""
import json
import re
import sqlite3
import time

from veil.core.agent_types import identity_text


SECTIONS = ('facts', 'growth')
ALL_SECTIONS = ('facts', 'growth', 'relationship', 'ongoing')

SOURCE_RANK = {'user': 3, 'evidence': 2, 'character': 1}

SOURCE_REF = re.compile(r'^(chat|memory|event|long_task):[A-Za-z0-9_-]{1,100}$')

# One wall-clock budget covers the whole evidence pass (all relationship items), so N
# serial SQLite waits cannot accumulate into chat latency. Overflow degrades conservatively.
CHAT_SCAN_CHUNK = 1 << 20
EVIDENCE_BUDGET_MS = 1200
EVIDENCE_QUEUE_BUDGET_MS = 3000
EVIDENCE_PAGE_ROWS = 200
EVIDENCE_QUOTE_PAGES = 4
EVIDENCE_SOURCE_PAGES = 4
EVIDENCE_STAGE_PAGES = 5

def _resolve_evidence_budget(settings, default_ms=EVIDENCE_BUDGET_MS):
    raw = settings.get('evidence_budget_ms') if isinstance(settings, dict) else None
    if type(raw) is int and 100 <= raw <= 10000:
        return raw
    return default_ms


class _EvidenceBudget:
    """Monotonic deadline shared by every evidence query in one verification pass."""

    __slots__ = ('deadline',)

    def __init__(self, milliseconds):
        self.deadline = time.monotonic() + max(0.05, float(milliseconds) / 1000.0)

    def expired(self):
        return time.monotonic() >= self.deadline

    def remaining(self):
        return max(0.0, self.deadline - time.monotonic())

_CJK_RE = re.compile(r'[\u4e00-\u9fff]')
_WORD_RE = re.compile(r'[a-z0-9]{2,}', re.IGNORECASE)

def _norm_text(value):
    return ' '.join(str(value or '').split()).strip().lower()


def _lexical_tokens(text):
    """Extract ASCII words and CJK bigrams/chars for lightweight programmatic support checks."""
    cleaned = _norm_text(text)
    tokens = set(_WORD_RE.findall(cleaned))
    cjk = ''.join(_CJK_RE.findall(cleaned))
    if len(cjk) == 1:
        tokens.add(cjk)
    elif len(cjk) >= 2:
        for idx in range(len(cjk) - 1):
            tokens.add(cjk[idx:idx + 2])
    return tokens


def _claim_units(text):
    """Split for comparison only; never use these units to rewrite a stored note."""
    return [piece.strip() for piece in re.split(r'\n+|(?<=[.!?;])\s+|(?<=[。！？；])', text)
            if piece.strip()]


def _matches_governed_claim(text, reference):
    """Match the same normalized wording, nothing else; this is a veto check, not entailment.

    Substring and lexical-overlap matching answered "same claim" for heavily overlapping text, which
    also suppressed a new claim with the opposite meaning. Only a normalized exact match of the whole
    text or one of its units counts as the governed claim; different wording stays free for the model
    and for Lan's explicit veto or lock.
    """
    ref = _norm_text(reference)
    if not ref:
        return False
    for candidate in [text, *_claim_units(text)]:
        left = re.sub(r'^\s*(?:[-*+•]\s+|\d+[.)]\s+)', '', _norm_text(candidate)).rstrip('.!?。！？;；')
        right = ref.rstrip('.!?。！？;；')
        if left == right:
            return True
    return False


def _veto_text(block, text, now, reason, item_id=None):
    norm = _norm_text(text)
    if not norm:
        return
    rows = block.setdefault('vetoed', [])
    if not any(isinstance(v, dict) and v.get('norm_text') == norm for v in rows):
        rows.append({'id': item_id, 'text': text, 'norm_text': norm,
                     'vetoed_at': now, 'reason': reason})


def _lift_exact_veto(block, text):
    norm = _norm_text(text)
    if block.get('vetoed'):
        block['vetoed'] = [row for row in block['vetoed']
                           if not (isinstance(row, dict) and row.get('norm_text') == norm)]





class LearnedEvidence:
    """Resolve and verify source records without changing the profile."""

    def _chat_user_index(self, budget=None, *, ids=None):
        """One read-only scan of complete lines in chat.jsonl for a verification pass.

        None means the log could not be read or the shared deadline expired before the scan
        completed. An empty dict means the file is absent. Duplicate IDs, recalled rows, and
        unfinished tail lines without a trailing newline are never admitted as evidence.
        """
        path = self.root / 'chat.jsonl'
        if not path.exists():
            return {}
        seen = {}
        seq = 0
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
                        mid = row.get('message_id') or row.get('id')
                        if not isinstance(mid, str) or not SOURCE_REF.fullmatch(f'chat:{mid}'):
                            continue
                        if ids is not None and mid not in ids:
                            continue
                        if mid in seen or row.get('recalled'):
                            seen[mid] = None
                            continue
                        text = row.get('content') if 'content' in row else row.get('text')
                        if (row.get('role') == 'user' and isinstance(text, str)
                                and text.strip() and '\ufffd' not in text):
                            when = row.get('time') if isinstance(row.get('time'), str) else ''
                            seen[mid] = {'role': 'user', 'text': text, 'time': when, 'seq': seq}
                        else:
                            seen[mid] = None
        except OSError:
            return None
        if budget is not None and budget.expired():
            return None
        return {mid: info for mid, info in seen.items() if info is not None}

    def _chat_lookup(self, mid, budget=None, chat_index=None):
        """Resolve one chat:<id> row using a shared read-only scan or a fresh scan."""
        if not isinstance(mid, str) or not mid:
            return None, 'missing'
        if chat_index is None:
            chat_index = self._chat_user_index(budget, ids={mid})
        if chat_index is None:
            return None, 'unavailable'
        info = chat_index.get(mid)
        if info is None:
            return None, 'missing'
        return dict(info), 'ok'

    def _resolve_db_evidence(self, pointer_kind, pointer_id, chat_index, budget=None):
        """Resolve event and memory pointers with bounded pages and one shared wall-clock budget.

        Fixed query windows used to miss valid evidence just outside the limit (and could then look
        like "no evidence"). Pagination stops early once an origin is found, is bounded by both page
        count and the caller's deadline, and never reports "missing" when the window was truncated.
        """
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
        from veil.brain.storage.brain_read import connect_readonly
        remaining = budget.remaining() if budget is not None else 1.0
        timeout = next((edge for edge in (1, .8, .4, .2, .1) if edge <= remaining), .05)
        conn = None
        try:
            conn = connect_readonly(self.root / 'brain.db', timeout=timeout)
            conn.execute('BEGIN')
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            memory_id = pointer_id
            if pointer_kind == 'event':
                if 'events' not in tables:
                    return result
                event = conn.execute('SELECT memory_id FROM events WHERE event_id=?', (pointer_id,)).fetchone()
                if event is None:
                    return result
                memory_id = event['memory_id']
            if pointer_kind == 'memory' or memory_id:
                if 'memories' not in tables or conn.execute(
                    'SELECT 1 FROM memories WHERE id=? AND is_tombstone=0 AND is_deleted=0', (memory_id,),
                ).fetchone() is None:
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
                    return
                # Copies can never supply the text we judge, nor can a later unrelated chat
                # row with identical wording replace the identified original turn.
                if (raw and isinstance(copied, str) and copied.strip()
                        and ' '.join(copied.split()) == ' '.join(raw['text'].split())):
                    result['origins'].add(mid)
                    result['infos'][mid] = raw
                else:
                    result['missing_origin'] = True

            def budget_stop():
                if budget is not None and budget.expired():
                    result['unavailable'] = True
                    result['reason'] = 'evidence_budget_exhausted'
                    return True
                return False

            def read_pages(sql, owner, pages, size=50):
                cursor = None
                for _ in range(pages):
                    if budget_stop():
                        return
                    if cursor is None:
                        cursor = conn.execute(sql + ' LIMIT ?', (owner, pages * size))
                    yield cursor.fetchmany(size)

            if 'event_ledger' in tables and 'events' in tables:
                from veil.brain.storage.brain_events import STAGE_EVIDENCE
                owner = 'event_id' if pointer_kind == 'event' else 'memory_id'
                for rows in read_pages(
                    f"SELECT payload_json FROM {STAGE_EVIDENCE} WHERE {owner}=? ORDER BY ledger_seq DESC,id DESC",
                    pointer_id, EVIDENCE_STAGE_PAGES, EVIDENCE_PAGE_ROWS,
                ):
                    result['scanned'] += len(rows)
                    for row in rows:
                        try:
                            payload = json.loads(row['payload_json'])
                        except (ValueError, TypeError):
                            continue
                        if (isinstance(payload, dict) and payload.get('kind') == 'chat'
                                and payload.get('role') == 'user'):
                            verify(payload.get('message_id'), payload.get('text'))
                    if result['origins'] or len(rows) < EVIDENCE_PAGE_ROWS:
                        break
                else:
                    result.update(truncated=True, unavailable=True, reason='evidence_window_truncated')

            if memory_id and 'quotes' in tables:
                quote_texts, quote_truncated = set(), False
                for rows in read_pages(
                    "SELECT text FROM quotes WHERE memory_id=? AND speaker='user' ORDER BY ord,rowid",
                    memory_id, EVIDENCE_QUOTE_PAGES,
                ):
                    quote_texts.update(' '.join(text.split()) for (text,) in rows if isinstance(text, str) and text.strip())
                    if len(rows) < 50:
                        break
                else:
                    quote_truncated = True
                # A quote has no message ID; verify only the live chat refs of this same memory.
                if quote_texts and 'sources' in tables:
                    for rows in read_pages(
                        "SELECT ref FROM sources WHERE memory_id=? AND kind='chat' "
                        "AND (status IS NULL OR status IN ('', 'active', 'verified')) ORDER BY ord,rowid",
                        memory_id, EVIDENCE_SOURCE_PAGES,
                    ):
                        for (ref,) in rows:
                            mid = ref.removeprefix('chat:') if isinstance(ref, str) else None
                            raw = chat_index.get(mid)
                            if raw and ' '.join(raw['text'].split()) in quote_texts:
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
            return dict(exists=False, unavailable=True, missing_origin=False, origins=set(),
                        infos={}, truncated=False, scanned=0)
        finally:
            if conn is not None:
                conn.close()

    def _evaluate_sources(self, sources, claim_text='', data=None, *, chat_index=None, budget=None):
        """Unified strict evidence verification entry point.

        Distinguishes:
        1. Whether each ref exists (chat.jsonl / brain.db).
        2. Whether it traces to real user speech (never assistant/tool/autonomy/story).
        3. Same-origin deduplication across direct chat: and indirect event:/memory: refs.
        4. Whether Lan already vetoed/corrected this claim.
        """
        if budget is None:
            budget = _EvidenceBudget(self.evidence_budget_ms)
        if chat_index is None:
            chat_index = self._chat_user_index(budget)
        kept_refs, dropped, missing_refs = [], [], []
        resolved_infos, provenance = {}, {}
        any_unavailable = chat_index is None
        for source in dict.fromkeys(s for s in (sources or []) if isinstance(s, str)):
            if not SOURCE_REF.fullmatch(source):
                dropped.append(source)
                continue
            if budget.expired():
                # Out of wall-clock budget: keep the reference unresolved instead of claiming
                # it is missing. The caller degrades conservatively.
                any_unavailable = True
                kept_refs.append(source)
                continue
            kind, _, value = source.partition(':')
            if chat_index is None and kind != 'long_task':
                kept_refs.append(source)
                continue
            if kind == 'chat':
                info = chat_index.get(value)
                if info is None:
                    dropped.append(source)
                    missing_refs.append(source)
                    continue
                origins = {value}
                resolved_infos[value] = info
            elif kind in ('event', 'memory'):
                resolved = self._resolve_db_evidence(kind, value, chat_index, budget)
                any_unavailable |= resolved['unavailable']
                origins = resolved['origins']
                resolved_infos.update(resolved.get('infos') or {})
                if not resolved['unavailable'] and (not resolved['exists']
                                                     or resolved['missing_origin']):
                    missing_refs.append(source)
            else:
                kept_refs.append(source)  # long_task is for traceability only.
                continue
            kept_refs.append(source)
            provenance[source] = sorted(origins)
        rebutted = self._is_rebutted_by_lan(claim_text, data)
        if rebutted:
            evidence_state = 'rebutted'
        elif resolved_infos:
            evidence_state = 'partial_stale' if missing_refs else 'valid'
        else:
            evidence_state = 'unavailable' if any_unavailable else ('invalid' if missing_refs else 'none')

        return {
            'kept_refs': kept_refs,
            'dropped': dropped,
            'missing_refs': missing_refs,
            'valid_origin_count': len(resolved_infos),
            'raw_origins': [
                {'id': 'chat:' + mid, 'text': resolved_infos[mid]['text'],
                 'seq': resolved_infos[mid].get('seq', 0),
                 **({'question': resolved_infos[mid]['question']}
                    if 'question' in resolved_infos[mid] else {})}
                for mid in sorted(resolved_infos)
            ],
            'raw_provenance': provenance,
            'source_unavailable': any_unavailable,
            'chat_index': resolved_infos,
            'evidence_state': evidence_state,
            'rebutted': rebutted,
            'budget_exhausted': budget.expired(),
        }

    def _is_rebutted_by_lan(self, claim_text, data, *, section=None):
        """Apply persistent user vetoes across cognition sections."""
        if not _norm_text(claim_text) or not isinstance(data, dict):
            return False
        for key in ALL_SECTIONS:
            for veto in (data.get(key) or {}).get('vetoed') or []:
                if isinstance(veto, dict) and _matches_governed_claim(claim_text, veto.get('text', '')):
                    return True
        for item in (data.get('relationship') or {}).get('items') or []:
            if (isinstance(item, dict) and item.get('status') == 'outdated'
                    and item.get('source') == 'user'
                    and _matches_governed_claim(claim_text, item.get('text', ''))):
                return True
        return False

    def _retire_rebutted_items(self, data, now):
        """Notes Lan vetoed are already hidden from Peter; retire them so they stop holding room he cannot see."""
        # Remove only whole copies Lan vetoed, never a longer paragraph or her own writing.
        vetoed = {row['norm_text'] for section in ALL_SECTIONS for row in data[section].get('vetoed', [])
                  if isinstance(row, dict) and row.get('norm_text')}
        for section in SECTIONS:
            block = data[section]
            mine = block.get('lan_text') or []
            parts = re.split(r'\n[ \t]*\n', block['text'].strip())
            kept = [part for part in parts if part.strip() in mine or _norm_text(part) not in vetoed]
            if kept != parts:
                block.update(text='\n\n'.join(kept), updated_at=now)

        block = data['relationship']
        for item in block['items']:
            if (isinstance(item, dict) and item.get('status') in ('confirmed', 'uncertain')
                    and item.get('source') != 'user' and not item.get('locked')
                    and self._is_rebutted_by_lan(item.get('text'), data)):
                item['status'] = 'outdated'
                item['updated_at'] = now
                block['updated_at'] = now

    def _automatic_write_error(self, data, text, *, source='character', previous=None):
        """Single admission check for new/replaced text and retirement."""
        rank = SOURCE_RANK[source]
        if previous and (previous.get('locked') or previous.get('source') == 'user'
                         or SOURCE_RANK.get(previous.get('source'), 1) > rank):
            return 'This cognition is locked or has a higher-priority source; nothing was changed.'
        if not text:
            return None
        if self._is_rebutted_by_lan(text, data):
            return identity_text('This cognition was already vetoed or corrected by {user_name}; nothing was changed.', getattr(self, 'cfg', None))
        for item in data['relationship']['items']:
            if (item is not previous and item['status'] != 'outdated'
                    and (item.get('locked') or SOURCE_RANK.get(item.get('source'), 1) > rank)
                    and _matches_governed_claim(text, item['text'])):
                return 'This overlaps a locked or higher-priority relationship cognition; nothing was changed.'
        return None

    def _relationship_provenance(self, status, sources, claim_text='', data=None):
        """Strict evidence-chain provenance check.

        Only claims backed by >= 1 verified, non-rebutted user origin (via direct `chat:` or
        `event:`/`memory:` traced to user `stage-evidence` / `quotes`) can be `confirmed`.
        """
        ev = self._evaluate_sources(sources, claim_text=claim_text, data=data)
        rebutted = ev['rebutted']
        supported = not rebutted and ev['valid_origin_count'] >= 1
        return {
            'status': 'confirmed' if supported and status == 'confirmed' else 'uncertain',
            'source': 'evidence' if supported else 'character',
            'sources': ev['kept_refs'], 'dropped_sources': ev['dropped'],
            'missing_refs': ev['missing_refs'], 'evaluation': ev,
            'evidence_state': ev['evidence_state'],
            'downgraded': not supported and status == 'confirmed',
            'rebutted': rebutted,
        }


    # ---------- independent 4-section budget ----------
