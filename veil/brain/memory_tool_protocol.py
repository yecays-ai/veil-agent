"""Memory tool schemas, live turn provenance context, and structured tool receipts."""
from contextvars import ContextVar
from types import SimpleNamespace
from typing import NamedTuple

from veil.brain.storage.primitives import MERGED_MEMORY_LIMIT_BYTES as MERGED_MEMORY_LIMIT_BYTES

PINNED_LIMIT = 8
CONTENT_LIMIT, TITLE_LIMIT, WHY_LIMIT = 1500, 100, 500

turn_provenance: ContextVar[dict | None] = ContextVar('turn_provenance', default=None)

HOLD = SimpleNamespace(
    name='hold',
    inputSchema={
        'type': 'object',
        'required': ['content'],
        'additionalProperties': False,
        'properties': {
            'content': {
                'type': 'string',
                'description': (
                    'First-person memory text noting when it happened (e.g. 11-16). '
                    'With link_to appends progress; with target_id rewrites the whole body.'
                ),
            },
            'title': {
                'type': 'string',
                'description': 'Short title; required for a new memory, optional with link_to or target_id.',
            },
            'target_id': {
                'type': 'string',
                'description': 'Shown memory ID of the same event to rewrite whole (for small edits use trace_mem old_str/new_str).',
            },
            'merge_ids': {
                'type': 'array',
                'items': {'type': 'string'},
                'description': 'With target_id: duplicate shown memories to archive (restorable by user).',
            },
            'link_to': {
                'type': 'string',
                'description': 'Shown memory ID this continues: appends new progress (or links separately if locked).',
            },
            'sources': {
                'type': 'array',
                'items': {'type': 'string'},
                'description': 'Optional provenance refs (chat:<id>, autonomy:<id>).',
            },
            'why_remembered': {'type': 'string', 'description': 'Optional: why this matters, in first person.'},
            'interpretation': {
                'type': 'string',
                'description': 'Optional: your own reading at the time (never treated as fact).',
            },
            'importance': {
                'type': 'integer',
                'minimum': 1,
                'maximum': 10,
                'description': 'New memory only: 1-10 (default 5); controls opening priority.',
            },
            'pinned': {
                'type': 'boolean',
                'description': f'New memory only: core memory (max {PINNED_LIMIT}, requires why_remembered, omit importance).',
            },
        },
    },
    description=(
        'Save a new memory or append progress (link_to) when YOU judge it worth keeping; the user need not say "remember". '
        'Worth keeping: shared experiences, decisions and why, relationship shifts, your own changes of mind, and talk about '
        'your memory/abilities/upgrades. Not memories: small talk, game logs, to-dos (use life_record), status reports, or transcripts. '
        'Write in first person. Use target_id to rewrite a whole memory; use trace_mem for targeted edits (old_str/new_str), '
        'renaming, pinning, archiving, stage regrouping, closing events, or deletion requests. Only say you remembered if this succeeded.'
    ),
)

SEARCH = SimpleNamespace(
    name='recall',
    inputSchema={
        'type': 'object',
        'required': ['query'],
        'additionalProperties': False,
        'properties': {
            'query': {'type': 'string'},
            'limit': {
                'type': 'integer',
                'minimum': 1,
                'maximum': 32,
                'description': 'Omit to prefer full entries. Set a count to share space among previews, or 1 for a deeper look.',
            },
            'offset': {'type': 'integer', 'minimum': 0},
            'date_from': {'type': 'string', 'description': 'Created on or after YYYY-MM-DD.'},
            'date_to': {'type': 'string', 'description': 'Created on or before YYYY-MM-DD.'},
        },
    },
    description='Find memories. Continue with next_offset as offset and the same query and dates. Use read_memory for full text.',
)

TRACE = SimpleNamespace(
    name='trace_mem',
    inputSchema={
        'type': 'object',
        'required': ['bucket_id'],
        'additionalProperties': False,
        'properties': {
            'bucket_id': {
                'type': 'string',
                'description': 'Exact shown memory ID; read_memory first if its version is missing or changed.',
            },
            'old_str': {'type': 'string', 'description': 'Exact unique passage to replace (pair with new_str).'},
            'new_str': {'type': 'string', 'description': 'Replacement for old_str (empty string removes it).'},
            'content': {'type': 'string', 'description': 'Replace the whole body (do not combine with old_str/new_str).'},
            'title': {'type': 'string', 'description': 'New title.'},
            'why_remembered': {'type': 'string', 'description': 'Why this matters to you. Empty text clears the current reason.'},
            'edit_reason': {'type': 'string', 'description': 'Short reason kept in VEIL history (required for pin/close_event).'},
            'importance': {'type': 'integer', 'minimum': 1, 'maximum': 10, 'description': 'Opening priority (1-10).'},
            'pinned': {'type': 'boolean', 'description': 'true pins (importance=10, needs edit_reason); false unpins.'},
            'sources': {'type': 'array', 'items': {'type': 'string'}, 'description': 'Optional provenance refs (chat:<id>, autonomy:<id>).'},
            'move_stage': {'type': 'string', 'description': 'Stage ID from memory_timeline to move (use with move_to).'},
            'move_to': {'type': 'string', 'description': 'Target shown memory_id or event_id for move_stage.'},
            'split_stages': {'type': 'array', 'items': {'type': 'string'}, 'description': 'Stage IDs to split into a new standalone memory.'},
            'merge_into': {'type': 'string', 'description': 'Alone: archive this duplicate without changing the target. Use hold(target_id, merge_ids) to combine text.'},
            'archive': {'type': 'boolean', 'description': 'Move to archive (restorable).'},
            'restore': {'type': 'boolean', 'description': 'Bring an archived memory back to active recall.'},
            'close_event': {'type': 'boolean', 'description': 'Close a finished event (alone, with edit_reason; reopens on new stages).'},
            'delete': {'type': 'boolean', 'description': 'Request user approval to erase (queued during autonomous activity).'},
            'delete_reason': {'type': 'string', 'description': 'Required reason when delete=true.'},
        },
    },
    description=(
        'Edit or manage an existing memory by exact bucket_id (never guess an ID). '
        'For new later progress on the same thing, use hold(link_to=...) instead. '
        'Supports targeted patch (old_str/new_str), full body replace (content), title/why/importance/pinned updates, '
        'timeline regrouping (move_stage+move_to or split_stages), merge_into/archive/restore, close_event, and delete requests.'
    ),
)

MEMORY_CATALOG = SimpleNamespace(name='mem_shelf', description=(
    'List visible memory IDs, titles and creation dates, up to count and result capacity. order: "id" '
    '(default, stable ID order), "newest" or "oldest" by creation time. created_from / created_to '
    '(YYYY-MM-DD, inclusive, optional) keep only memories created in that period; use them to walk a time '
    'span. Each result has total (all matches), items and next_after; pass next_after as after, with the same '
    'order and dates, to continue; an empty next_after means done. Use read_memory for current text; '
    'memory_history contains only older versions.'), inputSchema={
        'type': 'object', 'additionalProperties': False, 'properties': {
            'after': {'type': 'string'},
            'count': {'type': 'integer', 'minimum': 1},
            'order': {'type': 'string', 'enum': ['id', 'newest', 'oldest']},
            'created_from': {'type': 'string', 'description': 'YYYY-MM-DD, inclusive.'},
            'created_to': {'type': 'string', 'description': 'YYYY-MM-DD, inclusive.'}}})
MEMORY_TIMELINE = SimpleNamespace(name='memory_timeline', description=(
    'Read one experience: current body, then its stages with provenance evidence, one page at a time. '
    'Use [chat:ID] with dig_back(message_id) or [autonomy:ID] with my_log(view="detail") for original records. '
    'Use next_offset from the previous answer to continue; read only.'),
    inputSchema={
        'type': 'object', 'required': ['event_id'], 'additionalProperties': False, 'properties': {
            'event_id': {'type': 'string'},
            'offset': {'type': 'integer', 'minimum': 0},
            'limit': {'type': 'integer', 'minimum': 1, 'maximum': 60}}})
_PAGE_SCHEMA = {
        'type': 'object', 'required': ['memory_id'], 'additionalProperties': False,
        'properties': {'memory_id': {'type': 'string'}, 'offset': {'type': 'integer', 'minimum': 0},
                       'limit': {'type': 'integer', 'minimum': 1, 'description': 'Maximum characters wanted; defaults to the available result capacity.'},
                       'version': {'type': 'string'}}}
_PAGE_HINT = 'Use limit to choose a reading range. Pass next_offset as offset (Unicode characters) and version to continue or use another offset in the same version. Restart if version changes.'
MEMORY_READ = SimpleNamespace(name='read_memory', inputSchema=_PAGE_SCHEMA, description=(
    'Read a visible memory by memory_id. Use its event_id with memory_timeline for stages and provenance. ' + _PAGE_HINT))
MEMORY_HISTORY = SimpleNamespace(name='memory_history', inputSchema=_PAGE_SCHEMA, description=(
    'Read older versions of a visible memory by memory_id, newest first. ' + _PAGE_HINT))


NATIVE_TOOLS = tuple(tool.name for tool in (HOLD, SEARCH, TRACE, MEMORY_HISTORY, MEMORY_CATALOG, MEMORY_READ,
                                             MEMORY_TIMELINE))


def is_memory_tool_record(row):
    from veil.tools.recorded_tools import recorded_tool_name
    name = recorded_tool_name(row)
    return name in NATIVE_TOOLS or name == 'dig_back'


class ReadPages(NamedTuple):
    """Coverage of a single version; jumping to the last page is not a full read."""
    revision: str
    version: str
    size: int
    spans: tuple

    def add_to(self, prior):
        if prior == self.revision:
            return prior
        spans = self.spans
        if isinstance(prior, ReadPages) and prior[:3] == self[:3]:
            spans += prior.spans
        merged = []
        for start, end in sorted(spans):
            if merged and start <= merged[-1][1]:
                merged[-1] = merged[-1][0], max(end, merged[-1][1])
            else:
                merged.append((start, end))
        return self.revision if merged == [(0, self.size)] else self._replace(spans=tuple(merged))


class MemoryToolResult(str):
    """Tool text plus a small, program-produced receipt for activity logs and Dream read tracking."""

    def __new__(cls, text, target_id, *, stage_count=None, edited=False, complete_read=True, completed_ids=None):
        result = super().__new__(cls, text)
        result.memory_receipt = (target_id, stage_count, edited)
        result.complete_read = complete_read
        result.completed_ids = completed_ids
        return result
