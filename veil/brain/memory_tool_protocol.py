"""Memory tool schemas, live turn provenance context, and structured tool receipts."""
from contextvars import ContextVar
from typing import NamedTuple

from veil.brain.storage.primitives import (
    MERGED_MEMORY_LIMIT_BYTES as MERGED_MEMORY_LIMIT_BYTES,
)
from veil.tools.tool_access import local_tool

PINNED_LIMIT = 8
CONTENT_LIMIT, TITLE_LIMIT, WHY_LIMIT = 1500, 100, 500

turn_provenance: ContextVar[dict | None] = ContextVar('turn_provenance', default=None)


def _text(description):
    return {'type': 'string', 'description': description}


def _flag(description):
    return {'type': 'boolean', 'description': description}


def _priority(description):
    return {'type': 'integer', 'minimum': 1, 'maximum': 10, 'description': description}


def _refs(description):
    return {'type': 'array', 'items': {'type': 'string'}, 'description': description}


_SOURCES = _refs('Optional provenance refs (chat:<id>, autonomy:<id>).')

HOLD = local_tool(
    'hold',
    'Save first-person experiences or append progress whenever you judge them worth keeping: shared moments, decisions and why, '
    'relationship shifts, changes of mind or abilities. Not small talk, game logs, status reports, transcripts or to-dos (life_record). '
    'Edit existing memories via trace_mem; say saved only when confirmed.',
    {
        'content': _text('First-person memory text noting when it happened (e.g. 11-16). With link_to appends progress.'),
        'title': _text('Short title; required for a new memory, optional with link_to.'),
        'link_to': _text('Shown memory ID this continues: appends new progress (or links separately if locked).'),
        'sources': _SOURCES,
        'why_remembered': _text('Optional: why this matters, in first person.'),
        'interpretation': _text('Optional: your own reading at the time (never treated as fact).'),
        'importance': _priority('New memory only: 1-10 (default 5); controls opening priority.'),
        'pinned': _flag(f'New memory only: core memory (max {PINNED_LIMIT}, requires why_remembered, omit importance).'),
    },
    required=['content'],
)

SEARCH = local_tool(
    'recall',
    'Find memories. Continue with next_offset as offset and the same query and dates. Use read_memory for full text.',
    {
        'query': {'type': 'string'},
        'limit': {
            'type': 'integer',
            'minimum': 1,
            'maximum': 32,
            'description': 'Omit to prefer full entries. Set a count to share space among previews, or 1 for a deeper look.',
        },
        'offset': {'type': 'integer', 'minimum': 0},
        'date_from': _text('Created on or after YYYY-MM-DD.'),
        'date_to': _text('Created on or before YYYY-MM-DD.'),
    },
    required=['query'],
)

TRACE = local_tool(
    'trace_mem',
    'Edit or manage an existing memory by exact ID. Read the complete current version before replacing its body, '
    'changing title/why, or merging. For later progress, use hold(link_to) instead.',
    {
        'bucket_id': _text('Exact shown memory ID; read_memory first if its version is missing or changed.'),
        'old_str': _text('Exact unique passage to replace (pair with new_str).'),
        'new_str': _text('Replacement for old_str (empty string removes it).'),
        'content': _text('Replace the whole body (do not combine with old_str/new_str).'),
        'title': _text('New title.'),
        'why_remembered': _text('Why this matters to you. Empty text clears the current reason.'),
        'edit_reason': _text('Short reason kept in VEIL history (required for pin/close_event).'),
        'importance': _priority('Opening priority (1-10).'),
        'pinned': _flag('true pins (importance=10, needs edit_reason); false unpins.'),
        'sources': _SOURCES,
        'move_stage': _text('Stage ID from memory_timeline to move (use with move_to).'),
        'move_to': _text('Target shown memory_id or event_id for move_stage.'),
        'split_stages': _refs('Stage IDs to split into a new standalone memory.'),
        'merge_ids': _refs('With content: merge these fully read memories into bucket_id, preserving sources and archiving duplicates.'),
        'archive': _flag('Move to archive (restorable).'),
        'restore': _flag('Bring an archived memory back to active recall.'),
        'close_event': _flag('Close a finished event (alone, with edit_reason; reopens on new stages).'),
        'delete': _flag('Request user approval to erase (queued during autonomous activity).'),
        'delete_reason': _text('Required reason when delete=true.'),
    },
    required=['bucket_id'],
)

MEMORY_CATALOG = local_tool(
    'mem_shelf',
    'List visible memory IDs, titles and creation dates, up to count and result capacity. order: "id" '
    '(default, stable ID order), "newest" or "oldest" by creation time. created_from / created_to '
    '(YYYY-MM-DD, inclusive, optional) keep only memories created in that period; use them to walk a time '
    'span. Each result has total (all matches), items and next_after; pass next_after as after, with the same '
    'order and dates, to continue; an empty next_after means done. Use read_memory for current text; '
    'memory_history contains only older versions.',
    {
        'after': {'type': 'string'},
        'count': {'type': 'integer', 'minimum': 1},
        'order': {'type': 'string', 'enum': ['id', 'newest', 'oldest']},
        'created_from': _text('YYYY-MM-DD, inclusive.'),
        'created_to': _text('YYYY-MM-DD, inclusive.'),
    },
)
MEMORY_TIMELINE = local_tool(
    'memory_timeline',
    'Read one experience: current body, then its stages with provenance evidence, one page at a time. '
    'Use [chat:ID] with dig_back(message_id) or [autonomy:ID] with my_log(view="detail") for original records. '
    'Use next_offset from the previous answer to continue; read only.',
    {
        'event_id': {'type': 'string'},
        'offset': {'type': 'integer', 'minimum': 0},
        'limit': {'type': 'integer', 'minimum': 1, 'maximum': 60},
    },
    required=['event_id'],
)
_PAGE_PROPERTIES = {
    'memory_id': {'type': 'string'},
    'offset': {'type': 'integer', 'minimum': 0},
    'limit': {
        'type': 'integer',
        'minimum': 1,
        'description': 'Maximum characters wanted; defaults to the available result capacity.',
    },
    'version': {'type': 'string'},
}
_PAGE_HINT = 'Use limit to choose a reading range. Pass next_offset as offset (Unicode characters) and version to continue or use another offset in the same version. Restart if version changes.'
MEMORY_READ = local_tool(
    'read_memory',
    'Read by memory_id (also shown as bucket_id). For stages and sources use event_id with memory_timeline (expand memory_admin if needed). ' + _PAGE_HINT,
    _PAGE_PROPERTIES,
    required=['memory_id'],
)
MEMORY_HISTORY = local_tool(
    'memory_history',
    'Read older versions of a visible memory by memory_id, newest first. ' + _PAGE_HINT,
    _PAGE_PROPERTIES,
    required=['memory_id'],
)


MEMORY_TOOLS = (HOLD, SEARCH, TRACE, MEMORY_HISTORY, MEMORY_CATALOG, MEMORY_READ, MEMORY_TIMELINE)
NATIVE_TOOLS = tuple(tool.name for tool in MEMORY_TOOLS)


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
