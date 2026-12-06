"""Resolve the chat and Brain evidence behind Learned Context."""
from veil.core.character_config import identity_text, preserve_identity_rows
from collections import OrderedDict
import json
import os
import re
import sqlite3
import time


SECTIONS = ('facts', 'growth')
ALL_SECTIONS = ('facts', 'growth', 'relationship', 'ongoing')

SOURCE_RANK = {'user': 3, 'evidence': 2, 'character': 1}

SOURCE_REF = re.compile(r'^(chat|memory|event|long_task):[A-Za-z0-9_-]{1,100}$')

# S6 gate: the chat-evidence cache is bounded; old evidence is resolved by ID on demand. The
# append-only log is parsed incrementally instead of being re-read on every memory check.
CHAT_CACHE_LIMIT = 400
CHAT_MISS_LIMIT = 256
CHAT_SCAN_CHUNK = 1 << 20
# Seen IDs, duplicate IDs and correction rows are bounded. Evicting them never invents evidence:
# a dropped ID is resolved from the log, and a truncated duplicate set fails that lookup closed.
CHAT_SEEN_LIMIT = 8192
CHAT_DUP_LIMIT = 1024
# S6 gate: one wall-clock budget covers the whole evidence pass (all relationship items), so N
# serial SQLite waits cannot accumulate into chat latency. Overflow degrades conservatively.
EVIDENCE_BUDGET_MS = 1200
EVIDENCE_QUEUE_BUDGET_MS = 3000
EVIDENCE_PAGE_ROWS = 200
EVIDENCE_QUOTE_PAGES = 4
EVIDENCE_SOURCE_PAGES = 4
EVIDENCE_STAGE_PAGES = 5

_BUSY_TIMEOUT_SQL = {
    50: 'PRAGMA busy_timeout=50',
    100: 'PRAGMA busy_timeout=100',
    200: 'PRAGMA busy_timeout=200',
    400: 'PRAGMA busy_timeout=400',
    800: 'PRAGMA busy_timeout=800',
    1000: 'PRAGMA busy_timeout=1000',
}


def _busy_timeout_sql(seconds):
    """A complete PRAGMA statement. No formatted SQL: the millisecond value only selects one."""
    ms = int(max(50, min(1000, float(seconds) * 1000)))
    choice = 50
    for edge in _BUSY_TIMEOUT_SQL:
        if edge <= ms:
            choice = edge
    return _BUSY_TIMEOUT_SQL[choice]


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

_AGREEMENT_RE = re.compile(
    r'^(?:对|好的?|好呀|嗯|行|可以|同意|确认|没错|是的|是啊|'
    r'ok|okay|yes|yeah|yep|agreed|agree|confirmed|right|correct)[!！。.\s]*$',
    re.IGNORECASE,
)
_NON_ASSERTION_RE = re.compile(''.join((
    r'["“”‘「」『』《》�\x00\x60:：；;。.!！?？\r\n]|(?<!\w)[\x27’]|[\x27’](?!\w)',
    r'|(?:说|觉得|认为|以为|坦言|表示|提到|声称|写道|问我|可能|大概|也许|假如|如果|万一|',
    r'只要|除非|假设|好像|据说|不确定|不一定|吗$|么$|吧$|难道|反话|开玩笑)',
    r'|\b(?:said|says|told|claims?|thinks?|thought|believes?|according to|heard|',
    r'guess|maybe|perhaps|possibly|probably|if|unless|suppose|imagine|joking)\b',
)), re.IGNORECASE)
_COMPOUND_QUESTION_RE = re.compile(
    r'[,，、/]|还是|或者|而且|并且|以及|又要|同时|不但|可不可以|是不是|要不要'
    r'|\b(?:and|or|but|also|then|otherwise)\b', re.IGNORECASE,
)
_NEGATION_RE = re.compile(
    r'(?:不要|不能|不可|不会|不想|别|禁止|勿|无需|不用|不再|从未|从来不|不喜欢|讨厌|反感|'
    r'\b(?:never|don\'t|doesn\'t|didn\'t|cannot|can\'t|won\'t|not|no\s+longer|stop|avoid|hate|dislike)\b)',
    re.IGNORECASE,
)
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


def _jaccard_similar(text_a, text_b, *, threshold=0.72, min_tokens=4):
    """Conservative lexical Jaccard check to catch minor rephrasings of vetoed/locked rules."""
    ta = _lexical_tokens(text_a)
    tb = _lexical_tokens(text_b)
    if len(ta) < min_tokens or len(tb) < min_tokens:
        return False
    inter = len(ta & tb)
    union = len(ta | tb)
    return union > 0 and (inter / union) >= threshold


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


def _veto_grounded_in_origins(evidence, counters):
    """Do not let translating the candidate hide an overlap in the original language.

    Explicitly quoted names/phrases in user vetoes are conservative protected anchors,
    not proof of agreement. Escalate to the user rather than authorizing another model
    to declare an overlapping source unrelated.
    """
    for row in counters:
        if row['kind'] != 'veto':
            continue
        veto = row['text']
        anchors = re.findall(r'[「『“"]([^」』”"]{3,80})[」』”"]', veto)
        for origin in evidence:
            text = origin['text']
            if _matches_governed_claim(text, veto):
                return True
            normalized = _norm_text(text)
            for anchor in anchors:
                anchor = _norm_text(anchor)
                if len(anchor) < 3:
                    continue
                # Whitespace-delimited scripts require a whole phrase; CJK does not
                # use word spacing. Only consider anchors taken verbatim from a veto.
                if ((_CJK_RE.search(anchor) and anchor in normalized)
                        or re.search(r'(?<!\w)' + re.escape(anchor) + r'(?!\w)', normalized)):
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


def _has_negation(text):
    return bool(_NEGATION_RE.search(str(text or '')))


def _literal_proposition(text):
    """Normalize only whitespace, case and a single terminal statement mark."""
    if not isinstance(text, str):
        return ''
    text = text.strip()
    if text.endswith(('.', '。', '!', '！')):
        text = text[:-1].rstrip()
    if _NON_ASSERTION_RE.search(text) or not (_CJK_RE.search(text) or _WORD_RE.search(text)):
        return ''
    return _norm_text(text)


def _confirmation_target(question):
    """Accept an explicit yes/no check of one literal proposition, never a free-form question."""
    if not isinstance(question, str) or not question.strip().endswith(('?', '？')):
        return ''
    question = question.strip()[:-1].rstrip()
    tag = re.fullmatch(r'(.+?)[,，]\s*(?:对吗|是吗|没错吧|right|correct)', question, re.I)
    if tag:
        target = tag[1]
    elif question.endswith('吗'):
        target = question[:-1]
    else:
        english = re.fullmatch(r'(?:do (you .+)|is it true that (.+))', question, re.I)
        if not english:
            return ''
        target = english[1] or english[2]
    if _COMPOUND_QUESTION_RE.search(target) or target.rstrip().endswith(('.', '。', '!', '！')):
        return ''
    return _literal_proposition(target)



class LearnedEvidence:
    """Resolve and verify source records without changing the profile."""

    def _chat_path(self):
        return self.root / 'chat.jsonl'

    def _chat_file_signature(self):
        """Cheap change detector: identity + size + mtime. Never reads the whole file."""
        try:
            st = self._chat_path().stat()
        except OSError:
            return None
        return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)

    def _reset_chat_cache(self):
        with self._instance_lock:
            self._chat_state = None
            self._chat_cache = OrderedDict()
            self._chat_misses = OrderedDict()
            self._chat_cache_key = None

    @staticmethod
    def _sample_offsets(offset):
        return sorted({0, offset // 4, offset // 2, (offset * 3) // 4, max(0, offset - 64)})

    def _chat_state_current(self, handle, stat, state):
        """Append-only proof without re-reading the file: identity, size and sampled fingerprints.

        A same-size rewrite within one clock tick (Windows) would otherwise be served from the
        old cache. Five 64-byte windows across the already-read prefix make that case detectable
        without hashing the whole log on every memory check.
        """
        if state.get('identity') != (stat.st_dev, stat.st_ino):
            return False
        offset = state.get('offset', 0)
        if stat.st_size < offset:
            return False
        if stat.st_size == offset and stat.st_mtime_ns != state.get('mtime_ns'):
            return False
        for position, sample in state.get('samples') or []:
            if len(sample) != 64 or position + 64 > stat.st_size:
                return False
            handle.seek(position)
            if handle.read(64) != sample:
                return False
        return True

    def _new_chat_state(self, handle):
        try:
            st = os.fstat(handle.fileno())
        except OSError:
            return None
        return {
            'identity': (st.st_dev, st.st_ino), 'offset': 0, 'seq': 0,
            'head': b'', 'tail': b'', 'mtime_ns': st.st_mtime_ns,
            'seen': OrderedDict(), 'duplicates': OrderedDict(),
            'question': None, 'watchers': {}, 'samples': [],
            'scan_incomplete': False,
        }

    def _cache_chat_row(self, mid, info):
        self._chat_cache[mid] = info
        self._chat_cache.move_to_end(mid)
        while len(self._chat_cache) > CHAT_CACHE_LIMIT:
            self._chat_cache.popitem(last=False)

    def _drop_chat_row(self, mid):
        self._chat_cache.pop(mid, None)

    def _remember_seen(self, state, mid):
        seen = state['seen']
        seen[mid] = True
        seen.move_to_end(mid)
        while len(seen) > CHAT_SEEN_LIMIT:
            seen.popitem(last=False)
            state['seen_truncated'] = True

    def _mark_chat_duplicate(self, state, mid):
        """A repeated ID is ambiguous: drop its text, confirmation and any correction it carried."""
        state['seen'].pop(mid, None)
        duplicates = state['duplicates']
        duplicates[mid] = True
        duplicates.move_to_end(mid)
        while len(duplicates) > CHAT_DUP_LIMIT:
            duplicates.popitem(last=False)
            state['duplicates_truncated'] = True
        self._drop_chat_row(mid)
        for watcher in state['watchers'].pop(mid, ()):
            info = self._chat_cache.get(watcher)
            if info is not None:
                info['confirmation_target'] = ''
                info.pop('question', None)
        state['question'] = None

    def _apply_chat_row(self, state, row, seq, preceding):
        """One row of the append-only chat log, keeping only bounded evidence and veto cues."""
        mid = row.get('message_id') or row.get('id')
        if not isinstance(mid, str) or not SOURCE_REF.fullmatch(f'chat:{mid}'):
            state['question'] = None
            return
        if mid in state['seen'] or mid in state['duplicates']:
            self._mark_chat_duplicate(state, mid)
            return
        # Once an ID has been evicted, absence from the bounded sets is not proof that this
        # row is new. Do not cache it: lookup counts the log, so a duplicate stays missing
        # and a unique old id is still found.
        admit = not (state.get('seen_truncated') or state.get('duplicates_truncated'))
        if admit:
            self._remember_seen(state, mid)
        else:
            self._drop_chat_row(mid)
            for watcher in state['watchers'].pop(mid, ()):
                info = self._chat_cache.get(watcher)
                if info is not None:
                    info['confirmation_target'] = ''
                    info.pop('question', None)
        if row.get('recalled'):
            state['question'] = None
            return
        role = row.get('role')
        text = row.get('content') if 'content' in row else row.get('text')
        if not isinstance(text, str) or not text.strip() or '\ufffd' in text:
            state['question'] = None
            return
        when = row.get('time') if isinstance(row.get('time'), str) else ''
        # For short acknowledgments, the proposed text is not itself evidence; it is only the
        # object of this user turn's explicit confirmation.
        if role == 'assistant':
            target = _confirmation_target(text)
            state['question'] = (mid, target, text) if target else None
            return
        if role != 'user':
            state['question'] = None
            return
        info = {'text': text, 'time': when, 'seq': seq}
        if preceding and _AGREEMENT_RE.fullmatch(text.strip()):
            qid, target, question = preceding
            if qid not in state['duplicates']:
                info['confirmation_target'] = target
                info['question'] = {'id': 'chat:' + qid, 'text': question}
                if admit:
                    state['watchers'].setdefault(qid, []).append(mid)
        if not admit:
            return
        self._cache_chat_row(mid, info)

    def _remember_chat_samples(self, handle, state):
        st = os.fstat(handle.fileno())
        state['mtime_ns'] = st.st_mtime_ns
        if not state['offset']:
            return
        samples = []
        for position in self._sample_offsets(state['offset']):
            if position + 64 > state['offset']:
                continue
            handle.seek(position)
            samples.append((position, handle.read(64)))
        state['samples'] = samples
        handle.seek(0)
        state['head'] = handle.read(min(64, state['offset']))
        handle.seek(max(0, state['offset'] - 64))
        state['tail'] = handle.read(min(64, state['offset']))

    def _parse_chat_append(self, handle, state, budget=None):
        """Parse only bytes appended since the last call, stopping at the shared deadline.

        A timeout keeps the offset of complete lines already parsed and marks the index
        incomplete. The unfinished tail is not evidence and is not reported as missing.
        """
        handle.seek(state['offset'])
        offset = state['offset']
        carry = b''
        incomplete = False
        while True:
            if budget is not None and budget.expired():
                incomplete = True
                break
            chunk = handle.read(CHAT_SCAN_CHUNK)
            if not chunk:
                break
            carry += chunk
            start = 0
            while True:
                newline = carry.find(b'\n', start)
                if newline < 0:
                    break
                line = carry[start:newline]
                start = newline + 1
                # Every line, including a malformed one, breaks assistant-question adjacency;
                # the preceding assistant question is captured before it is cleared for this row.
                preceding = state['question']
                state['question'] = None
                if not line.strip():
                    continue
                state['seq'] += 1
                try:
                    row = json.loads(line.decode('utf-8'))
                except ValueError:
                    continue
                if isinstance(row, dict):
                    self._apply_chat_row(state, row, state['seq'], preceding)
            carry = carry[start:]
            offset += start
            if budget is not None and budget.expired():
                incomplete = True
                break
        state['offset'] = offset
        state['scan_incomplete'] = incomplete
        # A torn/partial tail stays unparsed until its newline arrives; that row can never be
        # cited from a torn file. Samples cover only the committed prefix.
        self._remember_chat_samples(handle, state)

    def _ensure_chat_state(self, budget=None):
        """(state or None). None means the log is missing/unreadable right now, never "empty".

        Append parsing of the shared state is serialized: two callers must not read the same
        offset, or the second pass would treat a real message ID as a duplicate and drop it.
        """
        path = self._chat_path()
        for _attempt in range(2):
            try:
                handle = path.open('rb')
            except FileNotFoundError:
                self._reset_chat_cache()
                return None
            except OSError:
                self._reset_chat_cache()
                return None
            with handle:
                try:
                    with self._instance_lock:
                        st = os.fstat(handle.fileno())
                        state = self._chat_state
                        if state is not None and not self._chat_state_current(handle, st, state):
                            state = None
                        if state is None:
                            self._chat_cache.clear()
                            self._chat_misses.clear()
                            state = self._new_chat_state(handle)
                            if state is None:
                                return None
                        self._parse_chat_append(handle, state, budget)
                        try:
                            after = path.stat()
                        except OSError:
                            self._reset_chat_cache()
                            return None
                        if (after.st_dev, after.st_ino, after.st_size) != (
                                st.st_dev, st.st_ino, st.st_size):
                            continue  # replaced while reading: rebuild from the new file
                        self._chat_state = state
                        return state
                except OSError:
                    self._reset_chat_cache()
                    return None
        self._reset_chat_cache()
        return None

    def _chat_user_index(self, budget=None):
        """Bounded recent user-speech index; old evidence is resolved by _chat_lookup on demand.

        None means the log could not be read or the shared deadline expired before the index
        was complete. An empty dict means the file is absent. Callers must not treat None as
        "no evidence".
        """
        if not self._chat_path().exists():
            self._reset_chat_cache()
            return {}
        state = self._ensure_chat_state(budget)
        if state is None or state.get('scan_incomplete'):
            return None
        with self._instance_lock:
            return dict(self._chat_cache)

    def _chat_lookup(self, mid, budget=None):
        """Resolve one chat:<id> row by ID, reading the file on demand for old evidence.

        Returns (info, status) with status in ok | missing | unavailable. A scan is bounded by the
        caller's wall-clock budget; timing out is "unavailable", never "this evidence never existed".
        An evicted row keeps the same confirmation link the incremental parser recorded, and a
        question ID that appears twice is not a confirmation.
        """
        if not isinstance(mid, str) or not mid:
            return None, 'missing'
        if not self._chat_path().exists():
            self._reset_chat_cache()
            return None, 'missing'
        state = self._ensure_chat_state(budget)
        if state is None:
            return None, 'unavailable'
        with self._instance_lock:
            cached = self._chat_cache.get(mid)
            if cached is not None:
                return dict(cached), 'ok'
            if mid in state['duplicates']:
                return None, 'missing'
        if state.get('scan_incomplete') and budget is not None and budget.expired():
            return None, 'unavailable'
        signature = self._chat_file_signature()
        missing_at = self._chat_misses.get(mid)
        if missing_at is not None and missing_at == signature and not state.get('duplicates_truncated'):
            return None, 'missing'
        found = None
        preceding = None
        question = None
        counts = {}
        line_no = 0
        try:
            with self._chat_path().open('rb') as handle:
                carry = b''
                while True:
                    if budget is not None and budget.expired():
                        return None, 'unavailable'
                    chunk = handle.read(CHAT_SCAN_CHUNK)
                    if not chunk:
                        break
                    carry += chunk
                    start = 0
                    while True:
                        newline = carry.find(b'\n', start)
                        if newline < 0:
                            break
                        line = carry[start:newline]
                        start = newline + 1
                        if not line.strip():
                            question = None
                            continue
                        line_no += 1
                        try:
                            row = json.loads(line.decode('utf-8'))
                        except ValueError:
                            question = None
                            continue
                        if not isinstance(row, dict):
                            question = None
                            continue
                        rid = row.get('message_id') or row.get('id')
                        if isinstance(rid, str):
                            counts[rid] = counts.get(rid, 0) + 1
                        if row.get('recalled'):
                            question = None
                            continue
                        role = row.get('role')
                        text = row.get('content') if 'content' in row else row.get('text')
                        valid = isinstance(text, str) and bool(text.strip()) and '\ufffd' not in text
                        if role == 'assistant' and valid and isinstance(rid, str):
                            target = _confirmation_target(text)
                            question = (rid, target, text) if target else None
                            continue
                        if (found is None and role == 'user' and rid == mid and valid):
                            found = {
                                'role': 'user',
                                'text': text,
                                'time': row.get('time') if isinstance(row.get('time'), str) else '',
                                'seq': line_no,
                            }
                            preceding = question
                        question = None
                    carry = carry[start:]
        except OSError:
            return None, 'unavailable'
        if found is None or counts.get(mid, 0) != 1:
            with self._instance_lock:
                self._chat_misses[mid] = signature
                self._chat_misses.move_to_end(mid)
                while len(self._chat_misses) > CHAT_MISS_LIMIT:
                    self._chat_misses.popitem(last=False)
            return None, 'missing'
        if (preceding and counts.get(preceding[0], 0) == 1
                and _AGREEMENT_RE.fullmatch(found['text'].strip())):
            qid, target, question_text = preceding
            found['confirmation_target'] = target
            found['question'] = {'id': 'chat:' + qid, 'text': question_text}
        with self._instance_lock:
            self._cache_chat_row(mid, found)
        return dict(found), 'ok'

    def _open_brain_ro(self, budget=None):
        try:
            timeout = 1.0
            if budget is not None:
                if budget.expired():
                    return None, False
                timeout = max(0.05, min(1.0, budget.remaining()))
            uri = self.root.joinpath('brain.db').resolve().as_uri() + '?mode=ro'
            conn = sqlite3.connect(uri, uri=True, timeout=timeout, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute(_busy_timeout_sql(timeout))
            return conn, True
        except (OSError, sqlite3.Error, ValueError):
            return None, False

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
        conn, ok = self._open_brain_ro(budget)
        if not ok:
            return {**result, 'unavailable': True}
        try:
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
                raw, status = self._chat_lookup(mid, budget)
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

            if 'event_ledger' in tables and 'events' in tables:
                cursor = None
                pages = 0
                ended_early = False
                while pages < EVIDENCE_STAGE_PAGES:
                    if budget_stop():
                        break
                    if pointer_kind == 'event':
                        if cursor is None:
                            rows = conn.execute(
                                "SELECT ledger_seq, rowid AS rid, payload_json FROM event_ledger "
                                "WHERE kind='stage-evidence' AND event_id=? "
                                "ORDER BY ledger_seq DESC, rowid DESC LIMIT ?",
                                (pointer_id, EVIDENCE_PAGE_ROWS)).fetchall()
                        else:
                            rows = conn.execute(
                                "SELECT ledger_seq, rowid AS rid, payload_json FROM event_ledger "
                                "WHERE kind='stage-evidence' AND event_id=? "
                                "AND (ledger_seq < ? OR (ledger_seq = ? AND rowid < ?)) "
                                "ORDER BY ledger_seq DESC, rowid DESC LIMIT ?",
                                (pointer_id, cursor[0], cursor[0], cursor[1], EVIDENCE_PAGE_ROWS)).fetchall()
                    elif cursor is None:
                        rows = conn.execute(
                            "SELECT ledger_seq, rowid AS rid, payload_json FROM event_ledger "
                            "WHERE kind='stage-evidence' AND event_id IN "
                            "(SELECT event_id FROM events WHERE memory_id=?) "
                            "ORDER BY ledger_seq DESC, rowid DESC LIMIT ?",
                            (pointer_id, EVIDENCE_PAGE_ROWS)).fetchall()
                    else:
                        rows = conn.execute(
                            "SELECT ledger_seq, rowid AS rid, payload_json FROM event_ledger "
                            "WHERE kind='stage-evidence' AND event_id IN "
                            "(SELECT event_id FROM events WHERE memory_id=?) "
                            "AND (ledger_seq < ? OR (ledger_seq = ? AND rowid < ?)) "
                            "ORDER BY ledger_seq DESC, rowid DESC LIMIT ?",
                            (pointer_id, cursor[0], cursor[0], cursor[1], EVIDENCE_PAGE_ROWS)).fetchall()
                    if not rows:
                        ended_early = True
                        break
                    pages += 1
                    result['scanned'] += len(rows)
                    for row in rows:
                        try:
                            payload = json.loads(row['payload_json'])
                        except (ValueError, TypeError):
                            continue
                        if (isinstance(payload, dict) and payload.get('kind') == 'chat'
                                and payload.get('role') == 'user'):
                            verify(payload.get('message_id'), payload.get('text'))
                    if result['origins']:
                        ended_early = True
                        break
                    if len(rows) < EVIDENCE_PAGE_ROWS:
                        ended_early = True
                        break
                    cursor = (rows[-1]['ledger_seq'], rows[-1]['rid'])
                if not ended_early and not result['origins']:
                    result['truncated'] = True
                    result['unavailable'] = True
                    result['reason'] = 'evidence_window_truncated'

            if memory_id and 'quotes' in tables:
                quote_texts, quote_truncated, quote_found = set(), False, False
                cursor = None
                pages = 0
                while pages < EVIDENCE_QUOTE_PAGES:
                    if budget_stop():
                        break
                    if cursor is None:
                        rows = conn.execute(
                            "SELECT ord, rowid AS rid, text FROM quotes WHERE memory_id=? AND speaker='user' "
                            "ORDER BY ord, rowid LIMIT 50", (memory_id,)).fetchall()
                    else:
                        rows = conn.execute(
                            "SELECT ord, rowid AS rid, text FROM quotes WHERE memory_id=? AND speaker='user' "
                            "AND (ord > ? OR (ord = ? AND rowid > ?)) "
                            "ORDER BY ord, rowid LIMIT 50",
                            (memory_id, cursor[0], cursor[0], cursor[1])).fetchall()
                    if not rows:
                        quote_found = True
                        break
                    pages += 1
                    for row in rows:
                        if isinstance(row['text'], str) and row['text'].strip():
                            quote_texts.add(' '.join(row['text'].split()))
                    if len(rows) < 50:
                        quote_found = True
                        break
                    cursor = (rows[-1]['ord'], rows[-1]['rid'])
                if pages >= EVIDENCE_QUOTE_PAGES and not quote_found:
                    quote_truncated = True
                # The quote projection has no message ID. A structured, live chat ref on
                # this same memory can supply it; never search globally for similar text.
                if quote_texts and 'sources' in tables:
                    cursor = None
                    pages = 0
                    sources_ended = False
                    while pages < EVIDENCE_SOURCE_PAGES:
                        if budget_stop():
                            break
                        if cursor is None:
                            rows = conn.execute(
                                "SELECT ord, rowid AS rid, ref FROM sources WHERE memory_id=? AND kind='chat' "
                                "AND (status IS NULL OR status IN ('', 'active', 'verified')) "
                                "ORDER BY ord, rowid LIMIT 50", (memory_id,)).fetchall()
                        else:
                            rows = conn.execute(
                                "SELECT ord, rowid AS rid, ref FROM sources WHERE memory_id=? AND kind='chat' "
                                "AND (status IS NULL OR status IN ('', 'active', 'verified')) "
                                "AND (ord > ? OR (ord = ? AND rowid > ?)) "
                                "ORDER BY ord, rowid LIMIT 50",
                                (memory_id, cursor[0], cursor[0], cursor[1])).fetchall()
                        if not rows:
                            sources_ended = True
                            break
                        pages += 1
                        for row in rows:
                            ref = row['ref']
                            mid = ref.removeprefix('chat:') if isinstance(ref, str) else None
                            raw, status = self._chat_lookup(mid, budget) if isinstance(mid, str) else (None, 'missing')
                            if status == 'unavailable':
                                result['unavailable'] = True
                            elif raw and ' '.join(raw['text'].split()) in quote_texts:
                                result['origins'].add(mid)
                                result['infos'][mid] = raw
                        if result['origins'] or len(rows) < 50:
                            sources_ended = True
                            break
                        cursor = (rows[-1]['ord'], rows[-1]['rid'])
                    if pages >= EVIDENCE_SOURCE_PAGES and not sources_ended:
                        quote_truncated = True
                if quote_texts and not result['origins']:
                    if quote_truncated or (budget is not None and budget.expired()):
                        result['truncated'] = True
                        result['unavailable'] = True
                        result.setdefault('reason', 'evidence_window_truncated')
                    else:
                        result['missing_origin'] = True
            return result
        except sqlite3.Error:
            return {'exists': False, 'unavailable': True, 'missing_origin': False,
                    'origins': set(), 'infos': {}, 'truncated': False, 'scanned': 0}
        finally:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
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
        kept_refs, dropped, missing_refs, unverified_support = [], [], [], []
        valid_origins, resolved_infos, provenance = set(), {}, {}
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
            if kind == 'chat':
                if chat_index is None:
                    any_unavailable = True
                    kept_refs.append(source)
                    continue
                info, status = self._chat_lookup(value, budget)
                if status == 'unavailable':
                    any_unavailable = True
                    kept_refs.append(source)
                    continue
                if status != 'ok' or info is None:
                    dropped.append(source)
                    missing_refs.append(source)
                    continue
                origins = {value}
                resolved_infos[value] = info
            elif kind in ('event', 'memory'):
                if chat_index is None:
                    any_unavailable = True
                    kept_refs.append(source)
                    continue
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
            matched = set()
            for mid in origins:
                info = resolved_infos.get(mid)
                if info is None:
                    info, status = self._chat_lookup(mid, budget)
                    if status == 'unavailable':
                        any_unavailable = True
                        continue
                    if status != 'ok' or info is None:
                        continue
                    resolved_infos[mid] = info
                matched.add(('chat', mid))
            valid_origins.update(matched)

        rebutted = self._is_rebutted_by_lan(claim_text, data)
        if rebutted:
            evidence_state = 'rebutted'
        elif any_unavailable and not valid_origins:
            evidence_state = 'unavailable'
        elif missing_refs and valid_origins:
            evidence_state = 'partial_stale'
        elif missing_refs and not valid_origins:
            evidence_state = 'invalid'
        elif valid_origins:
            evidence_state = 'valid'
        elif kept_refs:
            evidence_state = 'none'
        else:
            evidence_state = 'none'

        return {
            'kept_refs': kept_refs,
            'dropped': dropped,
            'missing_refs': missing_refs,
            'unverified_support': unverified_support,
            'valid_origin_count': len(valid_origins),
            'raw_origins': [
                {'id': 'chat:' + mid, 'text': resolved_infos[mid]['text'],
                 'seq': resolved_infos[mid].get('seq', 0),
                 **({'question': resolved_infos[mid]['question']}
                    if 'question' in resolved_infos[mid] else {})}
                for mid in sorted(resolved_infos)
            ],
            'raw_provenance': provenance,
            'source_unavailable': any_unavailable or chat_index is None,
            'chat_index': resolved_infos,
            'evidence_state': evidence_state,
            'rebutted': rebutted,
            'budget_exhausted': bool(budget is not None and budget.expired()),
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

    def _identity_storage_projection(self, data):
        old = json.loads(self.path.read_text(encoding='utf-8')) if self.path.exists() else {}
        return {**data, 'relationship': {**data['relationship'], 'items': preserve_identity_rows(
            data['relationship']['items'], old.get('relationship', {}).get('items', []))}}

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
        if ev['rebutted']:
            return {
                'status': 'uncertain', 'source': 'character', 'sources': ev['kept_refs'],
                'dropped_sources': ev['dropped'], 'missing_refs': ev['missing_refs'], 'evaluation': ev,
                'unverified_support': ev['unverified_support'],
                'evidence_state': 'rebutted', 'downgraded': status == 'confirmed',
                'rebutted': True,
            }
        if ev['valid_origin_count'] >= 1:
            return {
                'status': 'confirmed' if status == 'confirmed' else 'uncertain',
                'source': 'evidence', 'sources': ev['kept_refs'],
                'dropped_sources': ev['dropped'], 'missing_refs': ev['missing_refs'], 'evaluation': ev,
                'unverified_support': ev['unverified_support'],
                'evidence_state': ev['evidence_state'], 'downgraded': False,
                'rebutted': False,
            }
        return {
            'status': 'uncertain', 'source': 'character', 'sources': ev['kept_refs'],
            'dropped_sources': ev['dropped'], 'missing_refs': ev['missing_refs'], 'evaluation': ev,
            'unverified_support': ev['unverified_support'],
            'evidence_state': ev['evidence_state'], 'downgraded': status == 'confirmed',
            'rebutted': False,
        }

    # ---------- independent 4-section budget ----------
