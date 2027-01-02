"""Shared types and errors used across the Agent's core modules."""
import json
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

# Persisted model slot shared by every character, independent of character identity.
CHAT_MODEL_SLOT = 'peter'
MAX_RUN_BUDGET_REQUEST = Decimal('50')
# Existing ledgers and desktop clients use these stable member IDs.
MEMBER_IDS = {'user': 'lan', 'character': 'peter'}
MEMBER_ROLES = {value: key for key, value in MEMBER_IDS.items()}
AUTONOMY_WAKE = object()
GLANCE_WAKE = object()
HISTORY_CLOCK_PREFIX = "History clock (next assistant message):"


def external_chat_source(source):
    return source not in (None, '', 'desktop', 'phone', 'voice_wake')


def is_shared_chat_message(row):
    return isinstance(row, dict) and not (row.get('deleted') or row.get('recalled') or row.get('delivery_rejected'))


def character_can_read_chat(row):
    return not row.get('deleted') and not (row.get('role') == 'user' and row.get('delivery_rejected'))


MESSAGE_ID_RE = re.compile(r'^[A-Za-z0-9_-]{1,100}$')
QQ_CHANNEL_TAG = '[Lan sent this on QQ; she is away from the computer.]\n'


def message_id_for(event):
    if isinstance(existing := event.get('message_id'), str) and MESSAGE_ID_RE.fullmatch(existing):
        return existing
    return 'legacy-' + uuid.uuid5(uuid.NAMESPACE_URL, json.dumps(event, ensure_ascii=False, sort_keys=True, separators=(',', ':'))).hex


_WHISPER_PREFIX = re.compile(r'^(?:' + re.escape(QQ_CHANNEL_TAG.rstrip()) + r'\r?\n)?\[悄悄话\]\s*(?=\{)')


def whisper_payload(text):
    if not isinstance(text, str) or not (prefix := _WHISPER_PREFIX.match(text)):
        return None
    try:
        data = json.loads(text[prefix.end():])
    except (ValueError, RecursionError):
        data = None
    # A broken envelope must stay sealed in every reader, including historical messages.
    return data if isinstance(data, dict) and isinstance(data.get('secret'), str) else {'secret': None}


def character_chat_text(text, message_id=None):
    if (card := whisper_payload(text)) is None:
        return text
    if card['secret'] is None:
        return '[Sealed whisper unavailable]'
    hint = card.get('hint')
    return ('[Sealed whisper' + (f' chat:{message_id}' if message_id else '') + ']'
            + (f' Hint: {hint}' if isinstance(hint, str) and hint else '')
            + ' Open by exact message ID using dig_back if you choose.')


def character_chat_batch_text(text, rows=(), message_id=None):
    if rows and any(whisper_payload(r.get('content')) for r in rows):
        return '\n'.join(character_chat_text(r.get('content') or '', r.get('message_id')) for r in rows)
    return character_chat_text(text, message_id)


class TruncatedToolResult(str):
    result_state = '已截断'


class SubagentResult(str):
    """Untrusted background subagent data returned through either status tool."""


class UserError(Exception):
    """An expected, user-safe Agent error."""


def _norm_edit_text(text):
    return str(text).replace('\r\n', '\n').replace('\r', '\n').strip()


def check_text_conflict(current, previous_text, label, new_text=None):
    if not isinstance(previous_text, str):
        raise UserError('保存基准无效，请刷新页面后重试。')
    cur = _norm_edit_text(current)
    if cur != _norm_edit_text(previous_text) and (new_text is None or cur != _norm_edit_text(new_text)):
        raise UserError(f'{label}已在别处更新，未覆盖。')


class ToolRejected(UserError):
    """A tool refused an action without performing it; the model can correct the call."""


class TooLong(UserError):
    """Nothing was saved or sent; the session can carry on."""


class RequestFailed(UserError):
    """The provider request failed. Its settlement is recorded separately in the cost ledger."""


class BudgetExceeded(UserError):
    """A request was refused before sending because of the configured limit."""


class EmptyReplyError(UserError):
    """The provider returned an empty or whitespace-only text reply."""


NOT_ASKED = 'not asked'
NOT_ASKED_TEXT = ('The user is not asked during your own autonomous activity, so this was not done. '
                  'It needs her approval: ask her later in chat.')


def not_asked(*_):
    return NOT_ASKED


def now():
    """Return the local ISO timestamp format used by existing Agent ledgers."""
    return datetime.now().astimezone().isoformat()


def timeline_time(value):
    """Compare ledger timestamps by instant, with undated legacy rows first."""
    try:
        stamp = datetime.fromisoformat(value or '')
    except (ValueError, TypeError):
        return float('-inf')
    return (stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)).timestamp()


def format_cny(value):
    """Format a CNY Decimal cleanly without scientific notation like 0E-8."""
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return str(value)
    if not dec.is_finite():
        return str(value)
    if dec == 0:
        return '0'
    raw = format(dec, 'f')
    if '.' not in raw:
        return raw
    whole, frac = raw.split('.', 1)
    if len(frac) <= 2:
        return raw
    trimmed = frac.rstrip('0')
    if not trimmed:
        return whole
    if len(trimmed) < 2:
        trimmed = trimmed.ljust(2, '0')
    return f'{whole}.{trimmed}'


class ModelStopped(RequestFailed):
    """Lan pressed stop while a model request was still in flight; the request was abandoned."""


class RequestNotSent(UserError):
    """The provider request failed locally before anything was sent, so nothing was charged."""


@dataclass(frozen=True)
class SavedBubble:
    name: str
    row: dict

    def __post_init__(self):
        has_heart = bool(
            self.row.get('has_heart')
            or self.row.get('heart_note')
            or (self.row.get('heart_followup') or {}).get('heart_note')
        )
        sanitized = {
            k: v for k, v in self.row.items()
            if k not in ('heart_note', 'heart_note_time', 'heart_followup', 'has_heart')
        }
        if has_heart:
            sanitized['has_heart'] = True
        object.__setattr__(self, 'row', sanitized)

    def __str__(self):
        return f'{self.name}: {self.row["content"]}'


class ChatOutput(str):
    def __new__(cls, text, *, message_id=None, request_id=None, is_error=False,
                receipt=None, reset=False, trace=None, elapsed=None):
        value = super().__new__(cls, text)
        value.message_id = message_id
        value.request_id = request_id
        value.is_error = bool(is_error)
        value.receipt = receipt
        value.trace, value.elapsed = trace, elapsed
        value.reset = reset
        return value


@dataclass(frozen=True)
class _ToolExecution:
    result: object
    state: str
    summary: str
    activity_detail: str = None
    failure_detail: str = None
    outcome_unknown: bool = False
    queued_ids: tuple = ()


class LifeNotice(str):
    """Calendar notice linked to its record."""
    def __new__(cls, text, life_id=None, undo_id=None, *, day=None):
        value = super().__new__(cls, text)
        value.calendar_undo_id = undo_id
        value.life_day = day
        value.life_id = life_id if isinstance(life_id, str) else None
        return value


def character_name(cfg):
    return str(getattr(cfg, 'name', '') or getattr(cfg, 'id', '') or '角色')


def user_name(cfg):
    return str(getattr(cfg, 'user_name', '') or '用户')


def identity_names(cfg):
    return {'character_name': character_name(cfg), 'user_name': user_name(cfg)}


def identity_text(text, cfg=None):
    names = identity_names(cfg)
    return re.sub(r'\{(character_name|user_name)\}', lambda match: names[match[1]], text)


def semantic_role(value):
    """Legacy display names are read aliases, never replacements inside historical prose."""
    return {'Lan': 'user', 'lan': 'user', 'Peter': 'character', 'peter': 'character',
            'assistant': 'character'}.get(value, value) if isinstance(value, str) else value


def identity_fields(row):
    return {key: [identity_fields(item) if isinstance(item, dict) else item for item in value]
            if key == 'history' and isinstance(value, list) else
            semantic_role(value) if key in ('actor', 'owner', 'created_by', 'updated_by',
                                               'deleted_by', 'by', 'sender', 'recipient', 'source') else value
            for key, value in row.items()}


def preserve_identity_rows(rows, originals):
    """A normal save must not migrate untouched old rows from its read projection."""
    by_id = {row['id']: row for row in originals}
    return [by_id[row['id']] if row['id'] in by_id and identity_fields(by_id[row['id']]) == row
            else row for row in rows]
