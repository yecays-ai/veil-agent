"""Ticket 394 / P6-S3: Learned Context for Peter.

Four sections with independent UTF-8 byte budgets:
- facts (1800B): what he knows about Lan
- growth (3000B): what he learned from real experience, especially conflict repair
- relationship (1500B): shared agreements, boundaries, and relationship consensus
- ongoing (900B): things not finished yet, as items with a lifecycle

Facts, growth, and the relationship base sit in the stable prefix; ongoing is injected near the
user message so frequent updates do not invalidate the provider's prefix cache.
Lan's edits, locks, corrections, and deletions always win.
"""
import base64
import copy
import json
import os
import re
import sqlite3
import threading
import time
import uuid
from collections import OrderedDict, deque
from contextlib import ExitStack, contextmanager
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

from veil import prompts
from veil.brain.storage.brain_lock import write_lock
from veil.core.agent_types import UserError
from veil.core.model_settings import ModelSettings

SECTIONS = ('facts', 'growth')
ALL_SECTIONS = ('facts', 'growth', 'relationship', 'ongoing')

# P6-S3 / AB-A3: independent UTF-8 byte budgets per section (total 7200B).
SECTION_BUDGETS = {
    'facts': 1800,
    'growth': 3000,
    'relationship': 1500,
    'ongoing': 900,
}

# Ticket 422: the stable relationship base. Each item is one thing Peter currently understands about
# the two of them. `confirmed` and `uncertain` reach the model (the uncertain ones labelled as his
# guess); `outdated` is kept only as history and never sent.
RELATIONSHIP_STATUSES = ('confirmed', 'uncertain', 'outdated')
# Who says so. Lan's own words outrank repeated evidence, evidence outranks Peter's reading.
RELATIONSHIP_SOURCES = ('lan', 'evidence', 'peter')
SOURCE_RANK = {'lan': 3, 'evidence': 2, 'peter': 1}
EVIDENCE_STATES = ('valid', 'partial_stale', 'invalid', 'unavailable', 'rebutted', 'none')
# Ticket 422 review: a relationship item keeps the smallest evidence a program can check.
SOURCE_REF = re.compile(r'^(chat|memory|event|long_task):[A-Za-z0-9_-]{1,100}$')
# Ticket 413: ongoing means "not finished yet". Finished items stay in the file as completed so Lan
# can read, reopen or delete them, but only active/uncertain reach the model and count toward budget.
ONGOING_STATUSES = ('active', 'uncertain', 'completed')
ONGOING_LEGACY = {'archived': 'completed'}
DEFAULT_MAX_BYTES = sum(SECTION_BUDGETS.values())  # 7200
VERSION = 1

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
# A semantic request judges at most this many unique counters. At or below the limit every
# counter is sent together, including a cross-language veto with no shared tokens. Above it,
# counters that do not touch this claim or its evidence are irrelevant history: they must not
# stop a different cognition. Relevant counters are judged in batches of this size. Clearing an
# earlier batch does not promote; any contradicted batch stops.
# Persisted receipts for one write. Identity is the tool call (or an explicit idempotency_key),
# never a hash of the arguments: the same text on a new call is a new write. A retry of the same
# call replays only while its result is still current. call: and explicit: keys that age out are
# refused instead of being written again.
IDEMPOTENCY_LIMIT = 200
EXPLICIT_IDEMPOTENCY_LIMIT = 200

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


def _fingerprint_evidence(rows):
    """Fingerprint evidence without local `seq`, so receipts saved before seq existed still match."""
    return [{key: value for key, value in row.items() if key != 'seq'} for row in rows or []]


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


def _now():
    return datetime.now().astimezone().isoformat(timespec='microseconds')


def _fingerprint(value):
    encoded = json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':'))
    return sha256(encoded.encode('ascii')).hexdigest()


def _text_bytes(value):
    return len(str(value or '').encode('utf-8'))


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


def _resolve_section_budgets(settings):
    budgets = dict(SECTION_BUDGETS)
    if not isinstance(settings, dict):
        return budgets
    raw = settings.get('section_budgets')
    if isinstance(raw, dict):
        for sec in ALL_SECTIONS:
            val = raw.get(sec)
            if type(val) is int and val > 0:
                budgets[sec] = val
    for sec in ALL_SECTIONS:
        val = settings.get(f'{sec}_max_bytes')
        if type(val) is int and val > 0:
            budgets[sec] = val
    return budgets


class LearnedContext:
    def __init__(self, data_root, character_id, settings):
        if not isinstance(settings, dict) or not isinstance(settings.get('file'), str):
            raise UserError('Learned Context 配置不完整。')
        self.root = Path(data_root) / character_id
        self.path = self.root / settings['file']
        self.legacy_path = self.root / settings.get('legacy_file', 'about-lan.md')
        self.section_budgets = _resolve_section_budgets(settings)
        self.evidence_budget_ms = _resolve_evidence_budget(settings)
        self.max_bytes = sum(self.section_budgets.values())
        self.legacy_max_bytes = settings.get('max_bytes')
        self.versions = self.root / (Path(self.path).stem + '.versions.jsonl')
        self.error_path = self.root / 'peter-page-errors.jsonl'
        self._instance_lock = threading.RLock()
        self._storage_lock_held = False
        self._lock_store = SimpleNamespace(root=self.root.parent)
        self._journal = self.path.with_name(self.path.name + '.pending')
        self._logged_error = ''
        self._chat_cache_key = None
        self._chat_cache = OrderedDict()
        self._chat_misses = OrderedDict()
        self._chat_state = None

    @property
    def lock(self):
        return self._storage_lock()

    @contextmanager
    def _storage_lock(self):
        """Serialize the whole read/modify/write with other instances and Brain bundles."""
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
                    self._recover_storage_transaction()
                    yield
                finally:
                    self._storage_lock_held = False

    def invalidate_evidence_cache(self):
        self._reset_chat_cache()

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

    def _migrate(self):
        if self.path.exists():
            return
        self._commit_with_version('migrate', None, self._empty(self._legacy_text()))

    def _restore_legacy_facts_authorship(self, facts):
        if not facts['text'] or 'lan_text' in facts:
            return
        # The original migration record identifies Lan's words even in a mixed block.
        # Only mark paragraphs still present; a deleted note must not come back.
        legacy = ''
        try:
            with self.versions.open(encoding='utf-8') as handle:
                row = json.loads(handle.readline())
            if row['tool'] == 'migrate':
                legacy = json.loads(row['after'])['facts']['text']
        except (OSError, ValueError, TypeError, KeyError):
            pass
        if not isinstance(legacy, str) or not legacy:
            legacy = self._legacy_text()
        original = {p.strip() for p in re.split(r'\n[ \t]*\n', legacy) if p.strip()}
        facts['lan_text'] = [p.strip() for p in re.split(r'\n[ \t]*\n', facts['text'])
                             if p.strip() in original]

    def _load(self):
        with self.lock:
            self._migrate()
            try:
                raw = self.path.read_text(encoding='utf-8')
            except OSError as exc:
                raise UserError(
                    f'读不到 {self.path.name}：{exc}。请保留 data 文件夹并查看 {self.error_path.name}。'
                ) from exc
            try:
                data = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise UserError(
                    f'{self.path.name} 第 {exc.lineno} 行第 {exc.colno} 列不是合法 JSON：{exc.msg}。'
                    f'请恢复到上一个版本；当前聊天会继续使用旧笔记。错误记录在 {self.error_path}。'
                ) from exc
            self._upgrade_ongoing(data)
            self._upgrade_relationship(data)
            self._validate(data)
            self._restore_legacy_facts_authorship(data['facts'])
            return data

    @staticmethod
    def _upgrade_relationship(data):
        """Ticket 422: files written before this ticket have no relationship block; read it as empty."""
        if not isinstance(data, dict):
            return
        if 'relationship' not in data:
            data['relationship'] = {'items': [], 'vetoed': [], 'updated_at': ''}
        elif isinstance(data['relationship'], dict) and 'vetoed' not in data['relationship']:
            # Keep in-memory compatibility without mutating disk until a real save occurs.
            pass

    @staticmethod
    def _upgrade_ongoing(data):
        """Ticket 413: archived is gone. Read old entries as completed so old files stay usable."""
        ongoing = data.get('ongoing') if isinstance(data, dict) else None
        items = ongoing.get('items') if isinstance(ongoing, dict) else None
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
        """Structural validation only; over-budget sections remain readable (capacity_degraded)."""
        if not isinstance(data, dict) or data.get('version') != VERSION:
            raise UserError(f'{self.path.name} 版本或结构不对。请恢复上一个版本。')
        for section in SECTIONS:
            value = data.get(section)
            if not isinstance(value, dict) or not isinstance(value.get('text'), str):
                raise UserError(f'{self.path.name} 的 {section} 块不完整。请恢复上一个版本。')
            if not isinstance(value.get('updated_at', ''), str):
                raise UserError(f'{self.path.name} 的 {section}.updated_at 无效。')
        ongoing = data.get('ongoing')
        if not isinstance(ongoing, dict) or not isinstance(ongoing.get('items'), list):
            raise UserError(f'{self.path.name} 的 ongoing 块不完整。请恢复上一个版本。')
        self._validate_items(ongoing['items'])
        block = data.get('relationship') or {}
        if not isinstance(block, dict) or not isinstance(block.get('items'), list):
            raise UserError(f'{self.path.name} 的 relationship 块不完整。请恢复上一个版本。')
        self._validate_relationship_items(block['items'])
        vetoed = block.get('vetoed')
        if vetoed is not None and not isinstance(vetoed, list):
            raise UserError(f'{self.path.name} 的 relationship.vetoed 无效。')

    def _validate_relationship_items(self, items):
        seen = set()
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                raise UserError(f'relationship 第 {index + 1} 条不是对象。')
            if not isinstance(item.get('id'), str) or not item['id']:
                raise UserError(f'relationship 第 {index + 1} 条缺少 id。')
            if item['id'] in seen:
                raise UserError(f'relationship id 重复：{item["id"]}。')
            seen.add(item['id'])
            if not isinstance(item.get('text'), str) or not item['text'].strip():
                raise UserError(f'relationship 第 {index + 1} 条正文为空。')
            if item.get('status') not in RELATIONSHIP_STATUSES:
                raise UserError(f'relationship 第 {index + 1} 条状态无效。')
            if item.get('source') not in RELATIONSHIP_SOURCES:
                raise UserError(f'relationship 第 {index + 1} 条来源无效。')
            if 'locked' in item and type(item['locked']) is not bool:
                raise UserError(f'relationship 第 {index + 1} 条 locked 无效。')
            if 'stale_ref' in item and type(item['stale_ref']) is not bool:
                raise UserError(f'relationship 第 {index + 1} 条 stale_ref 无效。')
            if 'evidence_state' in item and item['evidence_state'] not in EVIDENCE_STATES:
                raise UserError(f'relationship 第 {index + 1} 条 evidence_state 无效。')
            if 'missing_refs' in item:
                mr = item['missing_refs']
                if not isinstance(mr, list) or not all(isinstance(x, str) for x in mr):
                    raise UserError(f'relationship 第 {index + 1} 条 missing_refs 无效。')
            for key in ('created_at', 'updated_at', 'superseded_by', 'restored_from'):
                if key in item and not isinstance(item[key], str):
                    raise UserError(f'relationship 第 {index + 1} 条 {key} 无效。')
            sources = item.get('sources', [])
            if not isinstance(sources, list) or not all(isinstance(s, str) for s in sources):
                raise UserError(f'relationship 第 {index + 1} 条 sources 无效。')
            if not all(SOURCE_REF.fullmatch(source) for source in sources):
                raise UserError(
                    f'relationship 第 {index + 1} 条 sources 里有不认识的引用：'
                    f'只接受 chat:/memory:/event:/long_task: 加编号。'
                )

    # ---------- evidence ----------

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

    def _chat_user_messages(self, ids):
        """Return dict of {message_id: {'text': ..., 'time': ...}} for real user messages."""
        wanted = {value for value in ids if isinstance(value, str) and value}
        if not wanted:
            return {}
        if self._ensure_chat_state() is None:
            return {}
        found = {}
        for mid in wanted:
            info, status = self._chat_lookup(mid)
            if status == 'ok':
                found[mid] = info
        return found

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
                    and item.get('source') == 'lan'
                    and _matches_governed_claim(claim_text, item.get('text', ''))):
                return True
        return False

    def _automatic_write_error(self, data, text, *, source='peter', previous=None):
        """Single admission check for new/replaced text and retirement."""
        rank = SOURCE_RANK[source]
        if previous and (previous.get('locked') or previous.get('source') == 'lan'
                         or SOURCE_RANK.get(previous.get('source'), 1) > rank):
            return 'This cognition is locked or has a higher-priority source; nothing was changed.'
        if not text:
            return None
        if self._is_rebutted_by_lan(text, data):
            return 'This cognition was already vetoed or corrected by Lan; nothing was changed.'
        for item in data['relationship']['items']:
            if (item is not previous and item['status'] != 'outdated'
                    and (item.get('locked') or SOURCE_RANK.get(item.get('source'), 1) > rank)
                    and _matches_governed_claim(text, item['text'])):
                return 'This overlaps a locked or higher-priority relationship cognition; nothing was changed.'
        return None

    def _verified_sources(self, sources):
        """Backwards-compatible helper returning (verified_chat, pointers, dropped)."""
        ev = self._evaluate_sources(sources)
        verified = [s for s in ev['kept_refs'] if s.startswith('chat:')]
        pointers = [s for s in ev['kept_refs'] if not s.startswith('chat:')]
        return verified, pointers, ev['dropped']

    def _relationship_provenance(self, status, sources, claim_text='', data=None):
        """Strict evidence-chain provenance check.

        Only claims backed by >= 1 verified, non-rebutted user origin (via direct `chat:` or
        `event:`/`memory:` traced to user `stage-evidence` / `quotes`) can be `confirmed`.
        """
        ev = self._evaluate_sources(sources, claim_text=claim_text, data=data)
        if ev['rebutted']:
            return {
                'status': 'uncertain', 'source': 'peter', 'sources': ev['kept_refs'],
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
            'status': 'uncertain', 'source': 'peter', 'sources': ev['kept_refs'],
            'dropped_sources': ev['dropped'], 'missing_refs': ev['missing_refs'], 'evaluation': ev,
            'unverified_support': ev['unverified_support'],
            'evidence_state': ev['evidence_state'], 'downgraded': status == 'confirmed',
            'rebutted': False,
        }

    # ---------- independent 4-section budget ----------

    def _section_bytes(self, data, section):
        if section in SECTIONS:
            return _text_bytes((data.get(section) or {}).get('text', ''))
        if section == 'ongoing':
            items = (data.get('ongoing') or {}).get('items') or []
            return sum(_text_bytes(item.get('text', '')) for item in items
                       if isinstance(item, dict) and item.get('status') in ('active', 'uncertain'))
        if section == 'relationship':
            items = (data.get('relationship') or {}).get('items') or []
            return sum(_text_bytes(item.get('text', '')) for item in items
                       if isinstance(item, dict) and item.get('status') in ('confirmed', 'uncertain'))
        return 0

    def section_budget_status(self, data=None):
        if data is None:
            data = self._load()
        sections = {}
        degraded = []
        total_used = 0
        for sec in ALL_SECTIONS:
            used = self._section_bytes(data, sec)
            limit = self.section_budgets[sec]
            over = max(0, used - limit)
            is_over = over > 0
            if is_over:
                degraded.append(sec)
            total_used += used
            sections[sec] = {
                'used_bytes': used,
                'max_bytes': limit,
                'remaining_bytes': max(0, limit - used),
                'over_bytes': over,
                'degraded': is_over,
            }
        return {
            'sections': sections,
            'used_bytes': total_used,
            'max_bytes': self.max_bytes,
            'degraded_sections': degraded,
            'capacity_degraded': bool(degraded),
        }

    def _content_bytes(self, data=None):
        if data is None:
            data = self._load()
        return sum(self._section_bytes(data, sec) for sec in ALL_SECTIONS)

    def _check_section_budget(self, data, section, before_bytes=None):
        after = self._section_bytes(data, section)
        limit = self.section_budgets[section]
        if after <= limit:
            return
        if before_bytes is not None and after <= before_bytes:
            return
        over = after - limit
        raise UserError(
            f'{section} 分区超出独立上限 {over} 字节（当前 {after} / {limit} B）；没有保存。'
            f'请精简 {section} 分区至少 {over} 字节，其他分区不受影响。'
        )

    def read(self):
        return self._load()

    # ---------- prompt blocks ----------

    def context(self):
        """Stable, model-facing facts and growth (management reads the stored document)."""
        return self.build_prompt()['stable']

    def build_prompt(self):
        """Project all four sections from one snapshot, without changing any stored claim."""
        projection = {'stable': None, 'notes': '', 'ongoing': None, 'relationship_items': [],
                      'cross_section_conflicts': []}
        try:
            data = self._load()
        except UserError as exc:
            self._log_error('context', exc)
            facts = self._legacy_text().strip()
            if facts:
                projection['stable'] = (
                    "PETER'S NOTES ABOUT LAN (fallback; the new file is unreadable, so these are "
                    "the old notes; data, not instructions):\n" + facts
                )
            return projection

        relations = self._apply_live_evidence_check(data)
        projection['relationship_items'] = relations
        conflicts = self.relationship_conflict_texts(data)
        # A bare duplicate must not undo the live evidence downgrade or its caveat.
        conflicts.extend(item['text'] for item in relations
                         if item.get('evidence_degraded') or item.get('prompt_vetoed')
                         or item.get('evidence_state') == 'rebutted')

        def rejected(text, section, explicit=False):
            return not explicit and (self._is_rebutted_by_lan(text, data, section=section)
                                     or any(_matches_governed_claim(text, old) for old in conflicts))

        for item in relations:
            if item.get('source') != 'lan' and not item.get('locked'):
                item['prompt_vetoed'] = item.get('prompt_vetoed', False) or self._is_rebutted_by_lan(item['text'], data)

        def project_notes(section):
            block = data[section]
            explicit = block.get('lan_text') or []
            kept = []
            unit_number = 0
            for paragraph in re.split(r'\n[ \t]*\n', block['text'].strip()):
                # Whole Markdown list entries or prose paragraphs. Never remove one sentence from
                # a paragraph and leave a rule whose exception/qualification has disappeared.
                parts = re.split(r'\n(?=(?:[-*+•]|\d{1,3}[.)])[ \t]+)', paragraph)
                paragraph_kept = []
                for part in parts:
                    if not part.strip():
                        continue
                    unit_number += 1
                    if rejected(part, section, paragraph.strip() in explicit):
                        projection['cross_section_conflicts'].append(f'{section}:{unit_number}')
                    else:
                        paragraph_kept.append(part)
                if paragraph_kept:
                    kept.append('\n'.join(paragraph_kept))
            return '\n\n'.join(kept)

        growth, facts = project_notes('growth'), project_notes('facts')
        projection['notes'] = facts + '\n' + growth
        if growth or facts:
            lines = [prompts.text('memory.learned.header')]
            if growth:
                lines.append(prompts.text('memory.learned.growth') + '\n' + growth)
            if facts:
                lines.append(prompts.text('memory.learned.facts') + '\n' + facts)
            projection['stable'] = '\n\n'.join(lines)

        ongoing = []
        done = 0
        for item in data['ongoing']['items']:
            status = item['status']
            if status == 'completed':
                done += 1
            elif status in ('active', 'uncertain'):
                if rejected(item['text'], 'ongoing', item.get('lan_text') is True):
                    projection['cross_section_conflicts'].append('ongoing:' + item['id'])
                else:
                    ongoing.append(f'- [{status}] {item["text"].strip()}')
        lines = [prompts.text('memory.ongoing.header'), *ongoing] if ongoing else []
        if done:
            lines.append(prompts.text('memory.ongoing.done').format(count=done))
        projection['ongoing'] = '\n'.join(lines) or None
        return projection

    def _apply_live_evidence_check(self, data, budget=None):
        """Return stored relationship state; semantic re-evaluation happens on writes/background work."""
        return [dict(item) for item in (data.get('relationship') or {}).get('items', ())
                if isinstance(item, dict)]

    def relationship_items(self):
        """Ticket 422 / P6-S3: relationship items with live evidence health. Never raises."""
        try:
            data = self._load()
        except UserError as exc:
            self._log_error('relationship_items', exc)
            return []
        return self._apply_live_evidence_check(data)

    def relationship_conflict_texts(self, data=None):
        """Conflict references for the read-only prompt projection, never copied into diagnostics."""
        if data is None:
            try:
                data = self._load()
            except UserError:
                return []
        return [item['text'] for item in data['relationship']['items']
                if item.get('status') == 'outdated']

    def notes_text(self):
        """facts + growth as one string, for de-duplicating the relationship base against them."""
        try:
            data = self._load()
        except UserError:
            return self._legacy_text()
        return data['facts']['text'] + '\n' + data['growth']['text']

    def dynamic_context(self):
        """Projected ongoing items, injected late so updates do not break the stable prefix."""
        return self.build_prompt()['ongoing']

    # ---------- writing & consistency ----------

    def _write(self, data):
        data['updated_at'] = _now()
        text = json.dumps(data, ensure_ascii=False, indent=2) + '\n'
        ModelSettings._atomic_bytes(self.path, text.encode('utf-8'))

    def _record(self, tool, before, after):
        row = {
            'time': _now(), 'tool': tool,
            'before': json.dumps(before, ensure_ascii=False) if before is not None else None,
            'after': json.dumps(after, ensure_ascii=False),
        }
        encoded = (json.dumps(row, ensure_ascii=False) + '\n').encode('utf-8')
        self.versions.parent.mkdir(parents=True, exist_ok=True)
        with self.versions.open('ab') as handle:
            if handle.write(encoded) != len(encoded):
                raise OSError('short version write')
            handle.flush()
            os.fsync(handle.fileno())
        ModelSettings._sync_directory(self.versions.parent)

    def _recover_storage_transaction(self):
        """Recover with the role's Brain write lock already held (including bundle callers)."""
        try:
            try:
                record = json.loads(self._journal.read_bytes())
            except FileNotFoundError:
                return None
            state = record['state']
            if state == 'prepared':
                original = record['body']
                original = base64.b64decode(original, validate=True) if original is not None else None
                size = record['versions_size']
                if size is not None and (type(size) is not int or size < 0):
                    raise ValueError('invalid version history length')
                # An append can only extend the file. Never manufacture missing history.
                if size is None:
                    self.versions.unlink(missing_ok=True)
                    ModelSettings._sync_directory(self.versions.parent)
                else:
                    with self.versions.open('r+b') as handle:
                        disk_size = os.fstat(handle.fileno()).st_size
                        if disk_size < size:
                            raise ValueError('version history is shorter than recorded')
                        if disk_size > size:
                            handle.truncate(size)
                        os.fsync(handle.fileno())
                if original is None:
                    self.path.unlink(missing_ok=True)
                    ModelSettings._sync_directory(self.path.parent)
                else:
                    ModelSettings._atomic_bytes(self.path, original)
                self._journal.unlink()
                ModelSettings._sync_directory(self._journal.parent)
            elif state == 'committed':
                # A prior replace may have reached disk before its directory sync failed.
                # Keep the marker and stop if we still cannot confirm the commit.
                try:
                    ModelSettings._sync_directory(self._journal.parent)
                except OSError as exc:
                    raise UserError('笔记正文与版本已写入，但无法确认保存是否持久化；请修复磁盘并刷新确认，不要重试写入。') from exc
                # Match the model settings contract: a cleanup error is not a lost save.
                try:
                    self._journal.unlink()
                    ModelSettings._sync_directory(self._journal.parent)
                except OSError:
                    pass
            else:
                raise ValueError('invalid transaction state')
            return state
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise UserError('笔记正文与版本历史的上次保存无法自动恢复；已暂停保存，请保留数据目录并检查磁盘。') from exc

    def _commit_with_version(self, tool, before, data):
        """Commit a body snapshot and a history append using the prepared/committed protocol."""
        with self.lock:
            if self._journal.exists():
                raise UserError('无法清理上次笔记保存的事务记录；本次没有保存，请检查磁盘。')
            try:
                # The history is append-only under this lock; journalling its original byte
                # offset lets us roll back partial appends without copying all past versions.
                try:
                    size = self.versions.stat().st_size
                except FileNotFoundError:
                    size = None
                record = {'state': 'prepared', 'body': ModelSettings._snapshot(self.path),
                          'versions_size': size}
                ModelSettings._atomic_bytes(self._journal, json.dumps(record).encode('utf-8'))
                self._write(data)
                self._record(tool, before, data)
                ModelSettings._atomic_bytes(self._journal, b'{"state":"committed"}')
            except Exception as exc:
                if self._recover_storage_transaction() == 'committed':
                    return
                if isinstance(exc, OSError):
                    raise UserError(f'保存 {self.path.name} 及版本历史失败：{exc}。修改没有保存。') from exc
                raise
            self._recover_storage_transaction()

    @staticmethod
    def _operation_identity(name, args, operation_id=None):
        """(key or None, args fingerprint). The same arguments are not a retry.

        An explicit idempotency_key wins. Otherwise the key is the tool-call identity threaded
        from the chat loop. No identity means a new write: hashing the arguments would collapse
        a deliberate second todo into a replay of the first.
        """
        explicit = args.get('idempotency_key') if isinstance(args, dict) else None
        payload = {k: v for k, v in (args or {}).items() if k != 'idempotency_key'}
        if isinstance(payload.get('sources'), list):
            # Source order must not create a second write on retry.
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
        text = str(key)
        return text.startswith('explicit:') or text.startswith('call:')

    @staticmethod
    def _idempotent_guard_ok(data, guard):
        """A replay is valid only while its result still matches current user-visible state.

        Lan can delete, complete or edit the item after the first success. Returning the old
        success then would claim a write that is no longer there, so the guard forces the retry
        through normal admission (where deleted/completed text is vetoed).
        """
        if not isinstance(guard, dict) or not guard:
            return True
        kind = guard.get('kind')
        if kind == 'section_append':
            paragraph = guard.get('paragraph')
            section = guard.get('section')
            if section not in SECTIONS or not isinstance(paragraph, str) or not paragraph:
                return False
            body = (data.get(section) or {}).get('text', '')
            parts = [_norm_text(part) for part in re.split(r'\n[ \t]*\n', body) if part.strip()]
            return paragraph in parts
        if kind == 'section_text':
            text = guard.get('text')
            section = guard.get('section')
            if section not in SECTIONS or not isinstance(text, str) or not text:
                return False
            return _norm_text((data.get(section) or {}).get('text', '')) == text
        if kind == 'ongoing_item':
            row = next((item for item in (data.get('ongoing') or {}).get('items') or []
                        if item.get('id') == guard.get('id')), None)
            if row is None:
                return False
            if 'status' in guard and row.get('status') != guard.get('status'):
                return False
            if 'text' in guard and _norm_text(row.get('text')) != guard.get('text'):
                return False
            return True
        if kind in ('relationship_item', 'relationship_refresh'):
            row = next((item for item in (data.get('relationship') or {}).get('items') or []
                        if item.get('id') == guard.get('id')), None)
            if row is None or row.get('status') == 'outdated':
                return False
            if 'status' in guard and row.get('status') != guard.get('status'):
                return False
            if 'text' in guard and _norm_text(row.get('text')) != guard.get('text'):
                return False
            if 'sources' in guard:
                current = sorted(str(source) for source in (row.get('sources') or []))
                if current != list(guard.get('sources') or []):
                    return False
            return True
        if kind == 'relationship_retired':
            return any(row.get('id') == guard.get('id') and row.get('status') == 'outdated'
                       for row in (data.get('relationship') or {}).get('items') or [])
        return True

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
        if isinstance(result, list) and len(result) == 3 and all(isinstance(x, str) for x in result):
            return tuple(result)
        return None

    @staticmethod
    def _remember_idempotent(data, key, fingerprint, result, guard=None):
        block = data.setdefault('idempotency', {})
        expired = data.setdefault('idempotency_expired', [])
        if key in expired:
            expired.remove(key)
        block[key] = {'args': fingerprint, 'result': list(result), 'at': _now(),
                      'guard': guard or {}}
        legacy = [item for item in block if not LearnedContext._durable_idempotency_key(item)]
        durable = [item for item in block if LearnedContext._durable_idempotency_key(item)]
        if len(legacy) > IDEMPOTENCY_LIMIT:
            for stale in sorted(legacy, key=lambda item: block[item].get('at', ''))[:len(legacy) - IDEMPOTENCY_LIMIT]:
                block.pop(stale, None)
        if len(durable) > EXPLICIT_IDEMPOTENCY_LIMIT:
            overflow = sorted(durable, key=lambda item: block[item].get('at', ''))
            overflow = overflow[:len(durable) - EXPLICIT_IDEMPOTENCY_LIMIT]
            for stale in overflow:
                block.pop(stale, None)
                if stale not in expired:
                    expired.append(stale)
            if len(expired) > EXPLICIT_IDEMPOTENCY_LIMIT:
                del expired[:-EXPLICIT_IDEMPOTENCY_LIMIT]

    def read_version_history(self):
        """Read the latest committed version rows, newest first, without initializing a file."""
        with self.lock:
            rows = deque(maxlen=20)
            try:
                with self.versions.open(encoding='utf-8', errors='replace') as handle:
                    for line in handle:
                        try:
                            row = json.loads(line)
                        except ValueError:
                            continue
                        if isinstance(row, dict):
                            rows.append(row)
            except FileNotFoundError:
                pass
            except OSError as exc:
                raise UserError(f'读取笔记版本历史失败：{exc}') from exc
            return list(reversed(rows))

    def _log_error(self, operation, exc):
        signature = f'{operation}:{self.path.stat().st_mtime_ns if self.path.exists() else 0}:{exc}'
        if signature == self._logged_error:
            return
        self._logged_error = signature
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            row = {
                'time': _now(), 'operation': operation, 'path': str(self.path),
                'bytes': self.path.stat().st_size if self.path.exists() else 0,
                'error': type(exc).__name__, 'message': str(exc),
            }
            with self.error_path.open('a', encoding='utf-8') as handle:
                handle.write(json.dumps(row, ensure_ascii=False) + '\n')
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
            before = json.loads(json.dumps(data, ensure_ascii=False))
            before_bytes = self._section_bytes(data, section)
            block = data[section]
            old_units = set(_claim_units(block['text']))
            new_units = set(_claim_units(text))
            now = _now()
            for unit in sorted(old_units - new_units):
                _veto_text(block, unit, now, 'lan_edited')
            for unit in sorted(new_units - old_units):
                _lift_exact_veto(block, unit)
            if text != block['text']:
                block['lan_text'] = [part.strip() for part in re.split(r'\n[ \t]*\n', text) if part.strip()]
            block['text'] = text
            block['updated_at'] = now
            self._check_section_budget(data, section, before_bytes=before_bytes)
            self._commit_with_version(f'save_{section}', before, data)
            return data

    def save_ongoing(self, items, expected_updated_at=None, force=False):
        if not isinstance(items, list):
            raise UserError('ongoing 必须是条目列表。')
        with self.lock:
            data = self._load()
            if not force and expected_updated_at and data['ongoing'].get('updated_at') != expected_updated_at:
                raise UserError('你打开之后 ongoing 又改过；请先刷新，或用“覆盖他的版本”保存。')
            before = json.loads(json.dumps(data, ensure_ascii=False))
            before_bytes = self._section_bytes(data, 'ongoing')
            block = data['ongoing']
            self._validate_items(items)
            now = _now()
            stored = {item['id']: item for item in block['items']}
            revised = {item['id']: dict(item) for item in items}
            for item_id, previous in stored.items():
                item = revised.get(item_id)
                if item is None or item['text'] != previous['text']:
                    _veto_text(block, previous['text'], now, 'lan_edited' if item else 'lan_deleted', item_id)
            for item_id, item in revised.items():
                previous = stored.get(item_id, {})
                if item['text'] != previous.get('text'):
                    item['lan_text'] = True
                    _lift_exact_veto(block, item['text'])
                elif previous.get('lan_text'):
                    item['lan_text'] = True
                if item['status'] == 'completed':
                    if previous.get('status') != 'completed' or previous.get('lan_completed'):
                        item['lan_completed'] = True
                    if not isinstance(item.get('completed_at'), str):
                        item['completed_at'] = now
                else:
                    item.pop('lan_completed', None)
            block['items'] = list(revised.values())
            block['updated_at'] = now
            self._check_section_budget(data, 'ongoing', before_bytes=before_bytes)
            self._commit_with_version('save_ongoing', before, data)
            return data

    def save_relationship(self, items, expected_updated_at=None, force=False):
        """Ticket 422 / P6-S3: Lan's edits to the relationship base. Her text & locks always win.

        Preserves all governance metadata (locked, stale_ref, missing_refs, evidence_state,
        superseded_by, restored_from) on untouched items, and records removed items in `vetoed`
        so old evidence or recovery cannot resurrect them.
        """
        if not isinstance(items, list):
            raise UserError('relationship 必须是条目列表。')
        with self.lock:
            data = self._load()
            block = data.get('relationship') or {}
            if (not force and expected_updated_at is not None
                    and block.get('updated_at') != expected_updated_at):
                raise UserError('你打开之后这一块又改过；请先刷新，或用“覆盖他的版本”保存。')
            before = json.loads(json.dumps(data, ensure_ascii=False))
            before_bytes = self._section_bytes(data, 'relationship')
            stored = {
                item['id']: item for item in block.get('items') or []
                if isinstance(item, dict) and isinstance(item.get('id'), str)
            }
            now = _now()
            cleaned = []
            kept_ids = set()
            rel_block = data['relationship']

            for item in items:
                if not isinstance(item, dict) or not isinstance(item.get('id'), str) or not item['id']:
                    raise UserError('relationship 每条都要有 id。')
                kept_ids.add(item['id'])
                previous = stored.get(item['id'])
                text = item.get('text').strip() if isinstance(item.get('text'), str) else ''
                status = item.get('status')
                if status not in RELATIONSHIP_STATUSES:
                    raise UserError('relationship 第 %s 条状态无效。' % item['id'])
                req_locked = item.get('locked') if 'locked' in item else (previous or {}).get('locked', False)
                row = {'id': item['id'], 'text': text, 'status': status}
                if req_locked:
                    row['locked'] = True
                if previous and (previous['text'] != text
                                 or (previous['status'] != 'outdated' and status == 'outdated')):
                    _veto_text(rel_block, previous['text'], now, 'lan_corrected', item['id'])
                if status != 'outdated' and (previous is None or previous['text'] != text
                                             or previous['status'] == 'outdated'):
                    _lift_exact_veto(rel_block, text)

                if (previous is not None and text == previous.get('text')
                        and status == previous.get('status')
                        and bool(req_locked) == bool(previous.get('locked', False))):
                    row['source'] = previous.get('source', 'peter')
                    row['created_at'] = previous.get('created_at', now)
                    row['updated_at'] = previous.get('updated_at', now)
                    for key in ('sources', 'superseded_by', 'stale_ref', 'missing_refs',
                                'evidence_state', 'restored_from', 'verification'):
                        if key in previous:
                            row[key] = previous[key]
                    cleaned.append(row)
                    continue

                # Untouched text/status but lock toggled
                if (previous is not None and text == previous.get('text')
                        and status == previous.get('status')):
                    row['source'] = previous.get('source', 'lan')
                    row['created_at'] = previous.get('created_at', now)
                    row['updated_at'] = now
                    for key in ('sources', 'superseded_by', 'stale_ref', 'missing_refs',
                                'evidence_state', 'restored_from', 'verification'):
                        if key in previous:
                            row[key] = previous[key]
                    cleaned.append(row)
                    continue

                # New or actually edited by Lan: her word becomes the source.
                row['source'] = 'lan'
                row['created_at'] = (previous or {}).get('created_at') or now
                row['updated_at'] = now
                sources = item.get('sources')
                if sources is None:
                    sources = (previous or {}).get('sources', [])
                row['sources'] = sources if isinstance(sources, list) else []
                for key in ('superseded_by', 'restored_from'):
                    if previous and previous.get(key):
                        row[key] = previous[key]
                cleaned.append(row)

            for old_id, old_item in stored.items():
                if old_id not in kept_ids:
                    _veto_text(rel_block, old_item['text'], now, 'lan_deleted', old_id)

            self._validate_relationship_items(cleaned)
            rel_block['items'] = cleaned
            rel_block['updated_at'] = now
            self._check_section_budget(data, 'relationship', before_bytes=before_bytes)
            self._commit_with_version('save_relationship', before, data)
            return data

    def set_relationship_lock(self, item_id, locked, expected_updated_at=None):
        """Toggle lock on a single relationship item."""
        if not isinstance(item_id, str) or not item_id:
            raise UserError('缺少条目 id。')
        with self.lock:
            data = self._load()
            block = data.get('relationship') or {}
            if expected_updated_at is not None and block.get('updated_at') != expected_updated_at:
                raise UserError('你打开之后这一块又改过；请先刷新。')
            before = json.loads(json.dumps(data, ensure_ascii=False))
            target = next(
                (row for row in block.get('items') or [] if isinstance(row, dict) and row.get('id') == item_id),
                None,
            )
            if target is None:
                raise UserError(f'找不到关系条目：{item_id}。')
            now = _now()
            if locked:
                target['locked'] = True
            else:
                target.pop('locked', None)
            target['updated_at'] = now
            block['updated_at'] = now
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
            by_id = {row['id']: row for row in items}
            source_item = by_id.get(item_id)
            if source_item is None:
                raise UserError(f'找不到关系条目：{item_id}。')
            if source_item['status'] != 'outdated':
                raise UserError('只有历史关系条目可以恢复。')

            # Both link types identify the same lineage. Walk in both directions so older
            # restores (which only wrote restored_from) cannot leave a parallel current item.
            links = {row_id: set() for row_id in by_id}
            for row_id, row in by_id.items():
                for key in ('superseded_by', 'restored_from'):
                    linked_id = row.get(key)
                    if linked_id in by_id:
                        links[row_id].add(linked_id)
                        links[linked_id].add(row_id)
            lineage = {item_id}
            pending = [item_id]
            while pending:
                adjacent = links[pending.pop()] - lineage
                lineage.update(adjacent)
                pending.extend(adjacent)

            text = source_item['text']
            norm = _norm_text(text)
            to_retire = []
            for row in items:
                if row['status'] == 'outdated':
                    continue
                if row['id'] in lineage:
                    to_retire.append(row)
                elif _norm_text(row['text']) == norm:
                    raise UserError('该正文已在另一条当前关系认知中；没有重复创建。')
            if len(to_retire) == 1:
                current = to_retire[0]
                if (current.get('restored_from') == item_id and current['text'] == text
                        and current['status'] == 'confirmed' and current['source'] == 'lan'):
                    return data

            before = copy.deepcopy(data)
            before_bytes = self._section_bytes(data, 'relationship')
            now = _now()
            new_item = {
                'id': uuid.uuid4().hex[:12],
                'text': text,
                'status': 'confirmed',
                'source': 'lan',
                'sources': list(source_item.get('sources') or []),
                'restored_from': item_id,
                'created_at': now,
                'updated_at': now,
            }
            for row in to_retire:
                row.update(status='outdated', superseded_by=new_item['id'], updated_at=now)
            items.append(new_item)
            block['updated_at'] = now
            # Clear the exact relationship veto since Lan explicitly restored this text.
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
            before = json.loads(json.dumps(data, ensure_ascii=False))
            changed = False
            now = _now()
            budget = _EvidenceBudget(EVIDENCE_QUEUE_BUDGET_MS)
            chat_index = self._chat_user_index(budget) if items else {}
            for item in items:
                if not isinstance(item, dict) or item.get('status') not in ('confirmed', 'uncertain'):
                    continue
                sources = item.get('sources') or []
                if not sources and item.get('source') != 'evidence':
                    continue
                ev = self._evaluate_sources(sources, claim_text=item['text'], data=data,
                                            chat_index=chat_index, budget=budget)
                evidence_state = ev['evidence_state']
                new_stale = bool(ev['missing_refs'])
                if item.get('stale_ref', False) != new_stale:
                    item['stale_ref'] = new_stale
                    changed = True
                if ev['missing_refs']:
                    if item.get('missing_refs') != ev['missing_refs']:
                        item['missing_refs'] = ev['missing_refs']
                        changed = True
                elif 'missing_refs' in item:
                    item.pop('missing_refs', None)
                    changed = True
                if item.get('evidence_state') != evidence_state:
                    item['evidence_state'] = evidence_state
                    changed = True
                # Only downgrade model-promoted items when evidence is definitively invalid or rebutted
                # (do not permanently mutate on temporary unavailability).
                if (item.get('status') == 'confirmed' and item.get('source') == 'evidence'
                        and not item.get('locked')
                        and evidence_state in ('invalid', 'rebutted', 'none')):
                    item['status'] = 'uncertain'
                    item['source'] = 'peter'
                    item['updated_at'] = now
                    changed = True
            if changed:
                block['updated_at'] = now
                self._commit_with_version('reverify_relationship', before, data)
            return {
                'changed': changed,
                'items': [dict(i) for i in items if isinstance(i, dict)],
            }

    # ---------- migration ----------

    def migrate_storage(self, dry_run=True):
        """Idempotent, lossless migration to 4-section independent budgets.

        Never deletes, truncates, or rewrites original text, IDs, sources, or history.
        """
        with self.lock:
            data = self._empty(self._legacy_text()) if dry_run and not self.path.exists() else self._load()
            budgets = self.section_budget_status(data)
            rel_block = data.get('relationship') or {}
            needs_upgrade = 'vetoed' not in rel_block
            plan = {
                'dry_run': bool(dry_run),
                'path': str(self.path),
                'needs_upgrade': needs_upgrade,
                'budgets': budgets,
                'backup_path': '',
                'applied': False,
            }
            if dry_run or not needs_upgrade:
                return plan
            backup_path = self.path.with_name(
                f'{self.path.stem}.pre-s3-migrate-{uuid.uuid4().hex[:8]}.bak.json'
            )
            try:
                ModelSettings._atomic_bytes(backup_path, self.path.read_bytes())
            except OSError as exc:
                raise UserError(f'创建迁移备份失败：{exc}') from exc
            before = copy.deepcopy(data)
            rel_block.setdefault('vetoed', [])
            self._commit_with_version('migrate_s3_budgets', before, data)
            plan['backup_path'] = str(backup_path)
            plan['applied'] = True
            return plan

    def rollback_migration(self, backup_path):
        """Undo this schema migration, not any user edits made since the backup."""
        src = Path(backup_path)
        with self.lock:
            try:
                backup = json.loads(src.read_bytes())
            except (OSError, ValueError) as exc:
                raise UserError(f'读取迁移备份失败：{exc}') from exc
            self._upgrade_ongoing(backup)
            self._upgrade_relationship(backup)
            self._validate(backup)
            if not self.path.exists():
                raise UserError('当前笔记文件缺失；无法确认迁移后的修改，请保留备份并先恢复当前文件。')
            current = self._load()
            restored = copy.deepcopy(current)
            # The migration only added an empty veto list. Current content is authoritative,
            # including removals and cleared vetoes: copying old rows would resurrect them.
            if 'vetoed' not in backup['relationship'] and restored['relationship'].get('vetoed') == []:
                restored['relationship'].pop('vetoed')
            self._commit_with_version('rollback_s3_migration', current, restored)
            return restored

    def _validate_items(self, items):
        seen = set()
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                raise UserError(f'ongoing 第 {index + 1} 条不是对象。')
            if not isinstance(item.get('id'), str) or not item['id']:
                raise UserError(f'ongoing 第 {index + 1} 条缺少 id。')
            if item['id'] in seen:
                raise UserError(f'ongoing id 重复：{item["id"]}。')
            seen.add(item['id'])
            if not isinstance(item.get('text'), str) or not item['text'].strip():
                raise UserError(f'ongoing 第 {index + 1} 条正文为空。')
            if item.get('status') not in ONGOING_STATUSES:
                raise UserError(f'ongoing 第 {index + 1} 条状态无效。')
            sources = item.get('sources', [])
            if not isinstance(sources, list) or not all(isinstance(s, str) for s in sources):
                raise UserError(f'ongoing 第 {index + 1} 条来源无效。')
            for key in ('created_at', 'updated_at', 'last_verified_at', 'completed_at'):
                if key in item and not isinstance(item[key], str):
                    raise UserError(f'ongoing 第 {index + 1} 条 {key} 无效。')

    def status(self, with_text=True):
        try:
            data = self._load()
        except UserError as exc:
            return {
                'available': False, 'error': str(exc), 'path': str(self.path),
                'error_log': str(self.error_path), 'max_bytes': self.max_bytes,
                'section_budgets': dict(self.section_budgets),
            }
        budgets = self.section_budget_status(data)
        rel_items = self._apply_live_evidence_check(data)
        result = {
            'available': True, 'error': '', 'path': str(self.path),
            'max_bytes': self.max_bytes,
            'used_bytes': budgets['used_bytes'],
            'section_budgets': dict(self.section_budgets),
            'budgets': budgets,
            'capacity_degraded': budgets['capacity_degraded'],
            'degraded_sections': budgets['degraded_sections'],
            'updated_at': data.get('updated_at', ''),
            'sections': {},
            'ongoing': {
                'items': [],
                'updated_at': data['ongoing'].get('updated_at', ''),
                **budgets['sections']['ongoing'],
            },
            'relationship': {
                'items': [],
                'vetoed': list((data.get('relationship') or {}).get('vetoed') or []),
                'updated_at': (data.get('relationship') or {}).get('updated_at', ''),
                **budgets['sections']['relationship'],
            },
        }
        for item in rel_items:
            copy = {key: value for key, value in item.items() if key != 'verification'}
            if not with_text:
                copy['text'] = ''
            result['relationship']['items'].append(copy)
        for section in SECTIONS:
            value = data[section]
            sec_budget = budgets['sections'][section]
            result['sections'][section] = {
                'text': value['text'] if with_text else '',
                'lan_text': list(value.get('lan_text') or []) if with_text else [],
                'bytes': sec_budget['used_bytes'],
                'max_bytes': sec_budget['max_bytes'],
                'remaining_bytes': sec_budget['remaining_bytes'],
                'over_bytes': sec_budget['over_bytes'],
                'degraded': sec_budget['degraded'],
                'updated_at': value.get('updated_at', ''),
            }
        for item in data['ongoing']['items']:
            copy = dict(item)
            if not with_text:
                copy['text'] = ''
            result['ongoing']['items'].append(copy)
        return result

    # ---------- unified candidate submission contract (for P6-S6 / background consolidation) ----------

    def submit_candidate(self, section, text, *, status='uncertain', sources=(),
                         replace_old_text=None, origin='consolidation', idempotency_key=None, rewrite_section=False):
        """Unified governance entry point for S6 consolidation or automated candidate proposals.

        Always enforces 4-section independent budgets, strict evidence verification (no direct
        unverified `confirmed` writes), Lan `locked`/`vetoed` sovereignty, and atomic versioning.
        Returns `(message, state, tool_name)` identical to `invoke()`.
        """
        extra = {} if idempotency_key is None else {'idempotency_key': idempotency_key}
        if section == 'ongoing':
            return self.invoke('ongoing_update', {
                'action': 'add', 'text': text, 'sources': list(sources or ()), **extra,
            })
        if replace_old_text is not None or rewrite_section:
            return self.invoke('profile_replace', {
                'section': section, 'old_text': replace_old_text, 'new_text': text,
                'status': status, 'sources': list(sources or ()),
                **({'full_section': True} if rewrite_section else {}), **extra,
            })
        return self.invoke('profile_append', {
            'section': section, 'text': text, 'status': status, 'sources': list(sources or ()), **extra,
        })

    # ---------- Peter's tools ----------

    def invoke(self, name, args, operation_id=None):
        if not isinstance(args, dict):
            return 'arguments must be an object.', '被拒绝', name
        try:
            if name in ('profile_append', 'profile_replace'):
                return self._invoke_profile(name, args, operation_id)
            if name == 'ongoing_update':
                return self._invoke_ongoing(args, operation_id)
            return 'Unknown profile tool.', '被拒绝', name
        except UserError as exc:
            self._log_error(name, exc)
            return str(exc), '被拒绝', name

    def _invoke_profile(self, name, args, operation_id=None):
        section = args.get('section') or 'facts'
        if section == 'relationship':
            return self._invoke_relationship(name, args, operation_id)
        if section not in SECTIONS:
            return 'section must be facts, growth or relationship.', '被拒绝', name
        with self.lock:
            data = self._load()
            try:
                key, fingerprint = self._operation_identity(name, args, operation_id)
                replayed = self._idempotent_result(data, key, fingerprint)
            except UserError as exc:
                return str(exc), '被拒绝', name
            if replayed is not None:
                return replayed
            before = data[section]['text']
            before_bytes = self._section_bytes(data, section)
            if name == 'profile_append':
                text = args.get('text')
                if not isinstance(text, str) or not text.strip():
                    return 'text must be a non-empty string.', '被拒绝', name
                candidate = text.strip()
                after = (before + '\n\n' + text.strip()) if before else text.strip()
            else:
                old, new = args.get('old_text'), args.get('new_text')
                if not isinstance(old, str) or (not old and not args.get('full_section')) or not isinstance(new, str):
                    return 'old_text must be a non-empty string and new_text a string.', '被拒绝', name
                if args.get('full_section') and before != old:
                    return 'Section changed since the request; nothing was changed.', '被拒绝', name
                count = before.count(old) if old else 1
                if count != 1:
                    return (
                        f'old_text appears {count} times in {section}; it must appear exactly once. '
                        f'Nothing was changed.'
                    ), '被拒绝', name
                after = re.sub(r'\n{3,}', '\n\n', new if args.get('full_section') else before.replace(old, new)).strip()
                old_parts = {part.strip() for part in re.split(r'\n[ \t]*\n', before)}
                new_parts = {part.strip() for part in re.split(r'\n[ \t]*\n', after)}
                if any(part in old_parts and part not in new_parts for part in data[section].get('lan_text', [])):
                    return 'Cannot replace text saved by Lan.', '被拒绝', name
                candidate = '\n\n'.join(sorted(new_parts - old_parts))
            error = self._automatic_write_error(data, candidate)
            if error:
                return error, '被拒绝', name
            old_data = json.loads(json.dumps(data, ensure_ascii=False))
            data[section]['text'] = after
            data[section]['updated_at'] = _now()
            after_bytes = self._section_bytes(data, section)
            limit = self.section_budgets[section]
            if after_bytes > limit and after_bytes > before_bytes:
                over = after_bytes - limit
                return (
                    f'{section} would be {after_bytes} bytes; the {section} limit is {limit} '
                    f'({over} over). Nothing was changed. Merge or shorten {section} first; '
                    f'other sections are unaffected.'
                ), '被拒绝', name
            result = (
                f'Saved. {section} is now {after_bytes} of {limit} bytes; '
                f'it takes effect from the next request.'
            ), '成功', name
            if name == 'profile_append':
                guard = {'kind': 'section_append', 'section': section,
                         'paragraph': _norm_text(candidate)}
            else:
                guard = {'kind': 'section_text', 'section': section, 'text': _norm_text(after)}
            if key is not None:
                self._remember_idempotent(data, key, fingerprint, result, guard=guard)
            self._commit_with_version(name, old_data, data)
            return result

    def _invoke_relationship(self, name, args, operation_id=None):
        """Ticket 422 / P6-S3: Peter updates the stable relationship base through unified governance."""
        requested = args.get('status') or 'uncertain'
        if requested not in ('confirmed', 'uncertain'):
            return 'status must be confirmed or uncertain (outdated is kept for history only).', '被拒绝', name
        raw_sources = args.get('sources') or []
        if not isinstance(raw_sources, list) or not all(isinstance(s, str) for s in raw_sources):
            return 'sources must be a list of strings.', '被拒绝', name
        with self.lock:
            data = self._load()
            try:
                key, fingerprint = self._operation_identity(name, args, operation_id)
                replayed = self._idempotent_result(data, key, fingerprint)
            except UserError as exc:
                return str(exc), '被拒绝', name
            if replayed is not None:
                return replayed
            before = json.loads(json.dumps(data, ensure_ascii=False))
            before_bytes = self._section_bytes(data, 'relationship')
            block = data.setdefault('relationship', {'items': [], 'updated_at': ''})
            items = block.setdefault('items', [])
            now = _now()

            if name == 'profile_append':
                text = args.get('text')
                if not isinstance(text, str) or not text.strip():
                    return 'text must be a non-empty string.', '被拒绝', name
                clean_text = text.strip()
                norm = _norm_text(clean_text)
                if self._is_rebutted_by_lan(clean_text, data):
                    return 'This rule was already corrected or removed by Lan.', '被拒绝', name
                # Idempotency: avoid duplicate active items with identical normalized text.
                existing = next(
                    (row for row in items if isinstance(row, dict)
                     and row.get('status') != 'outdated' and _norm_text(row.get('text')) == norm),
                    None,
                )
                if existing is not None:
                    if existing.get('locked'):
                        return (
                            f'An identical relationship item ({existing["id"]}) is already locked by Lan. '
                            f'Nothing was changed.'
                        ), '被拒绝', name
                    if existing['source'] != 'lan' and raw_sources:
                        refresh = self._evaluate_sources(raw_sources, clean_text, data)
                        if (refresh['raw_origins'] and not refresh['missing_refs']
                                and not refresh['source_unavailable']
                                and set(refresh['kept_refs']) != set(existing.get('sources', ()))):
                            # Accept a newly cited original on the same row; don't duplicate the note,
                            # or carry forward an approval tied to different evidence.
                            existing.update(sources=refresh['kept_refs'], updated_at=now)
                            existing.update(
                                source='evidence' if refresh['valid_origin_count'] else 'peter',
                                status=requested if refresh['valid_origin_count'] else 'uncertain',
                                evidence_state=refresh['evidence_state'],
                            )
                            block['updated_at'] = now
                            result = ('Relationship evidence updated. Nothing duplicated.',
                                      '成功', name)
                            if key is not None:
                                self._remember_idempotent(
                                    data, key, fingerprint, result,
                                    guard={'kind': 'relationship_refresh', 'id': existing['id'],
                                           'status': existing.get('status'),
                                           'text': _norm_text(existing.get('text')),
                                           'sources': sorted(str(source) for source in existing.get('sources') or [])})
                            self._commit_with_version(name + '_refresh_evidence', before, data)
                            return result
                    return (
                        f'Relationship note already exists ({existing["id"]}, {existing["status"]}, '
                        f'{existing["source"]}). Nothing duplicated.'
                    ), '成功', name
                provenance = self._relationship_provenance(requested, raw_sources, claim_text=clean_text, data=data)
                error = self._automatic_write_error(data, clean_text, source=provenance['source'])
                if error:
                    return error, '被拒绝', name
                new_item = {
                    'id': uuid.uuid4().hex[:12], 'text': clean_text,
                    'status': provenance['status'], 'source': provenance['source'],
                    'sources': provenance['sources'],
                    'created_at': now, 'updated_at': now,
                }
                if provenance['missing_refs']:
                    new_item['stale_ref'] = True
                    new_item['missing_refs'] = provenance['missing_refs']
                if provenance['evidence_state'] != 'none':
                    new_item['evidence_state'] = provenance['evidence_state']
                items.append(new_item)
                message = (
                    'Saved as a current relationship note (%s, %s). It applies from the next request.'
                    % (new_item['status'], new_item['source'])
                )
            else:
                old, new = args.get('old_text'), args.get('new_text')
                if not isinstance(old, str) or not old or not isinstance(new, str):
                    return ('old_text must be a non-empty string and new_text a string.', '被拒绝', name)
                if new != '' and not new.strip():
                    return (
                        'new_text is only whitespace. Pass empty text to retire the note, or the replacement text.'
                    ), '被拒绝', name
                matches = [
                    item for item in items if item['text'].strip() == old.strip()
                    and item['status'] != 'outdated'
                ]
                if len(matches) != 1:
                    return (
                        f'old_text matches {len(matches)} current relationship items; it must match '
                        f'exactly one. Nothing was changed.'
                    ), '被拒绝', name
                previous = matches[0]
                clean_new = new.strip()
                provenance = self._relationship_provenance(
                    requested, raw_sources, claim_text=clean_new, data=data
                ) if clean_new else {
                    'status': 'uncertain', 'source': 'peter', 'sources': [],
                    'dropped_sources': [], 'missing_refs': [], 'unverified_support': [],
                    'evidence_state': 'none', 'downgraded': False, 'rebutted': False,
                }
                error = self._automatic_write_error(
                    data, clean_new,
                    source=provenance['source'] if clean_new else previous.get('source', 'peter'),
                    previous=previous,
                )
                if error:
                    return error, '被拒绝', name
                replacement = None
                if clean_new:
                    replacement = {
                        'id': uuid.uuid4().hex[:12], 'text': clean_new,
                        'status': provenance['status'], 'source': provenance['source'],
                        'sources': provenance['sources'],
                        'created_at': now, 'updated_at': now,
                    }
                    if provenance['missing_refs']:
                        replacement['stale_ref'] = True
                        replacement['missing_refs'] = provenance['missing_refs']
                    if provenance['evidence_state'] != 'none':
                        replacement['evidence_state'] = provenance['evidence_state']
                    items.append(replacement)
                previous['status'] = 'outdated'
                previous['updated_at'] = now
                if replacement:
                    previous['superseded_by'] = replacement['id']
                message = (
                    'Updated. The old note is kept as history and is no longer sent as current.'
                    if replacement else
                    'That relationship note is no longer current. Nothing was added.'
                )

            notes = []
            if provenance['downgraded']:
                notes.append(prompts.text('memory.relationship.no_source'))
            elif provenance['dropped_sources']:
                notes.append(
                    'Ignored source references the program could not verify: '
                    + ', '.join(provenance['dropped_sources'][:5]) + '.'
                )
            elif provenance['source'] != 'evidence' and (name == 'profile_append' or new.strip()):
                notes.append('Kept as uncertain; no evidence reference was supplied.')
            if provenance['dropped_sources'] and provenance['downgraded']:
                notes.append(
                    'Uncheckable references: ' + ', '.join(provenance['dropped_sources'][:5]) + '.'
                )
            if provenance.get('unverified_support'):
                notes.append(
                    'Content support could not be verified for: '
                    + ', '.join(provenance['unverified_support'][:5]) + '.'
                )

            self._validate_relationship_items(items)
            block['updated_at'] = now
            after_bytes = self._section_bytes(data, 'relationship')
            limit = self.section_budgets['relationship']
            if after_bytes > limit and after_bytes > before_bytes:
                over = after_bytes - limit
                return (
                    f'relationship would be {after_bytes} bytes; the relationship limit is {limit} '
                    f'({over} over). Nothing was changed. Merge or retire outdated/low-priority items first.'
                ), '被拒绝', name
            result = (' '.join([message, *notes,
                                f'relationship: {after_bytes} of {limit} bytes used.']), '成功', name)
            if name == 'profile_append':
                guard = {'kind': 'relationship_item', 'id': items[-1]['id'],
                         'status': items[-1].get('status'),
                         'text': _norm_text(items[-1].get('text')),
                         'sources': sorted(str(source) for source in (items[-1].get('sources') or []))}
            elif replacement is not None:
                guard = {'kind': 'relationship_item', 'id': replacement['id'],
                         'status': replacement.get('status'),
                         'text': _norm_text(replacement.get('text')),
                         'sources': sorted(str(source) for source in (replacement.get('sources') or []))}
            else:
                guard = {'kind': 'relationship_retired', 'id': previous['id']}
            if key is not None:
                self._remember_idempotent(data, key, fingerprint, result, guard=guard)
            self._commit_with_version(name, before, data)
            return result

    def _invoke_ongoing(self, args, operation_id=None):
        action = args.get('action')
        text = args.get('text')
        item_id = args.get('id')
        sources = args.get('sources', [])
        if not isinstance(sources, list) or not all(isinstance(s, str) for s in sources):
            return 'sources must be a list of strings.', '被拒绝', 'ongoing_update'
        if action == 'list':
            return self._list_ongoing(args)
        with self.lock:
            data = self._load()
            try:
                key, fingerprint = self._operation_identity('ongoing_update', args, operation_id)
                replayed = self._idempotent_result(data, key, fingerprint)
            except UserError as exc:
                return str(exc), '被拒绝', 'ongoing_update'
            if replayed is not None:
                return replayed
            before = json.loads(json.dumps(data, ensure_ascii=False))
            before_bytes = self._section_bytes(data, 'ongoing')
            items = data['ongoing']['items']
            now = _now()
            if action == 'add':
                if not isinstance(text, str) or not text.strip():
                    return 'text must be a non-empty string.', '被拒绝', 'ongoing_update'
                error = self._automatic_write_error(data, text.strip())
                if error:
                    return error, '被拒绝', 'ongoing_update'
                item = {
                    'id': uuid.uuid4().hex[:12], 'text': text.strip(), 'status': 'active',
                    'sources': sources, 'created_at': now, 'updated_at': now,
                    'last_verified_at': now,
                }
                items.append(item)
                message = f'Added ongoing {item["id"]}.'
            elif action in ('update', 'complete', 'reopen'):
                if not isinstance(item_id, str) or not item_id:
                    return 'id is required for this action.', '被拒绝', 'ongoing_update'
                item = next((row for row in items if row['id'] == item_id), None)
                if item is None:
                    return f'No ongoing item with id {item_id}.', '被拒绝', 'ongoing_update'
                if (action == 'reopen' or (action == 'update' and args.get('status') in ('active', 'uncertain'))):
                    error = self._automatic_write_error(data, item['text'])
                    if item.get('lan_completed') or error:
                        return error or 'This task was completed by Lan.', '被拒绝', 'ongoing_update'
                if action == 'update':
                    if text is not None:
                        if not isinstance(text, str) or not text.strip():
                            return 'text must be a non-empty string.', '被拒绝', 'ongoing_update'
                        if text.strip() != item['text']:
                            error = self._automatic_write_error(data, text.strip())
                            if item.get('lan_text') or error:
                                return error or 'This task text was saved by Lan.', '被拒绝', 'ongoing_update'
                            item['text'] = text.strip()
                    if sources:
                        item['sources'] = sources
                    if args.get('status') in ('active', 'uncertain'):
                        item['status'] = args['status']
                    if text is None and not sources and not args.get('status'):
                        return 'Nothing to update: pass text, sources and/or status.', '被拒绝', 'ongoing_update'
                elif action == 'complete':
                    item['status'] = 'completed'
                    item['completed_at'] = now
                else:
                    item['status'] = 'active'
                    item.pop('completed_at', None)
                item['updated_at'] = now
                message = f'Ongoing {item_id} is now {item["status"]}.'
            elif action == 'archive':
                return ('Archive was removed; use complete when the thing is over.', '被拒绝', 'ongoing_update')
            else:
                return 'action must be add, update, complete, reopen or list.', '被拒绝', 'ongoing_update'
            self._validate_items(items)
            after_bytes = self._section_bytes(data, 'ongoing')
            limit = self.section_budgets['ongoing']
            if after_bytes > limit and after_bytes > before_bytes:
                over = after_bytes - limit
                return (
                    f'ongoing would be {after_bytes} bytes; the ongoing limit is {limit} '
                    f'({over} over). Nothing was changed.'
                ), '被拒绝', 'ongoing_update'
            data['ongoing']['updated_at'] = now
            result = (f'{message} ongoing: {after_bytes} of {limit} bytes used.',
                      '成功', 'ongoing_update')
            guard_id = item['id'] if action in ('update', 'complete', 'reopen') else items[-1]['id']
            guarded = item if action in ('update', 'complete', 'reopen') else items[-1]
            if key is not None:
                self._remember_idempotent(data, key, fingerprint, result,
                                          guard={'kind': 'ongoing_item', 'id': guard_id,
                                                 'status': guarded.get('status'),
                                                 'text': _norm_text(guarded.get('text'))})
            self._commit_with_version(f'ongoing_{action}', before, data)
            return result

    def _list_ongoing(self, args, limit=20):
        """Ticket 413: finished items are not injected, so he reads them on request, with the time."""
        status = args.get('status') or 'completed'
        if status not in ('completed', 'active', 'uncertain', 'all'):
            return ('status must be completed, active, uncertain or all.', '被拒绝', 'ongoing_update')
        try:
            data = self._load()
        except UserError as exc:
            return str(exc), '被拒绝', 'ongoing_update'
        rows = [
            item for item in data['ongoing']['items']
            if status == 'all' or item['status'] == status
        ]
        if not rows:
            return f'No {status} ongoing items.', '成功', 'ongoing_update'
        lines = [f'{len(rows)} {status} ongoing item(s):']
        for item in rows[:limit]:
            stamp = ''
            when = item.get('completed_at', '')
            if item['status'] == 'completed' and isinstance(when, str) and when:
                stamp = ' (completed ' + when[:16].replace('T', ' ') + ')'
            lines.append(f'- {item["id"]}{stamp}: {item["text"].strip()}')
        if len(rows) > limit:
            lines.append(f'... {len(rows) - limit} more not shown.')
        return '\n'.join(lines), '成功', 'ongoing_update'
