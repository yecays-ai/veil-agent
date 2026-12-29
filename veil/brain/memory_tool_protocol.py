"""Memory tool schemas, live turn provenance context, and structured tool receipts."""
from contextvars import ContextVar
from types import SimpleNamespace
from typing import NamedTuple

from veil.brain.storage.primitives import MERGED_MEMORY_LIMIT_BYTES as MERGED_MEMORY_LIMIT_BYTES


PINNED_LIMIT = 8
CONTENT_LIMIT, TITLE_LIMIT, WHY_LIMIT = 1500, 100, 500

turn_provenance: ContextVar[dict | None] = ContextVar('turn_provenance', default=None)

HOLD = SimpleNamespace(name='hold', inputSchema={
    'type': 'object', 'required': ['content'], 'additionalProperties': False,
    'properties': {
        'content': {'type': 'string', 'description':
            'Memory text in your own words, noting when it happened (e.g. 11-16). With link_to it appends '
            'new progress directly to that memory; with target_id it rewrites the whole body.'},
        'title': {'type': 'string', 'description':
            'Short title; required for a new memory, optional with link_to or target_id.'},
        'target_id': {'type': 'string', 'description':
            'ID of a shown memory about the same event; rewrites its whole body.'},
        'merge_ids': {'type': 'array', 'items': {'type': 'string'}, 'description':
            'With target_id: duplicate shown memories to archive (restorable by user).'},
        'link_to': {'type': 'string', 'description':
            'ID of a shown memory this continues: appends new progress immediately to that memory (or links separately if locked).'},
        'sources': {'type': 'array', 'items': {'type': 'string'}, 'description':
            'Optional provenance refs (e.g. chat:<id>, autonomy:<id>).'},
        'why_remembered': {'type': 'string', 'description': 'Optional: why this matters, in first person.'},
        'interpretation': {'type': 'string', 'description':
            'Optional: how you read it at the time; your own understanding, never a fact.'},
        'importance': {'type': 'integer', 'minimum': 1, 'maximum': 10, 'description':
            'Optional, new memory only: 1-10, default 5; controls opening recall priority.'},
        'pinned': {'type': 'boolean', 'description':
            'Optional, new memory only: permanent core memory (at most ' + str(PINNED_LIMIT) + ', needs why_remembered).'},
    }}, description=(
        'Save a lasting memory when YOU judge it worth keeping; the user need not say "remember". Worth keeping: '
        'shared experiences, decisions and why, the relationship, your own changes of mind, and talk about your '
        'memory, abilities or upgrades. Not memories: small talk, game records, to-dos (use life_record), '
        'status reports, transcripts, or just talking again about what you already remember. Write in first '
        'person, keeping what changed or still matters. Use link_to to append later progress directly onto an '
        'earlier memory of the same thing, or target_id to rewrite it whole. Only say you remembered if this succeeded.'))

SEARCH = SimpleNamespace(name='recall', inputSchema={
    'type': 'object', 'required': ['query'], 'additionalProperties': False,
    'properties': {'query': {'type': 'string'},
                   'limit': {'type': 'integer', 'minimum': 1, 'maximum': 32,
                             'description': 'Omit to prefer full entries. Set a count to share space among previews, or 1 for a deeper look.'},
                   'offset': {'type': 'integer', 'minimum': 0},
                   'date_from': {'type': 'string', 'description': 'Created on or after YYYY-MM-DD.'},
                   'date_to': {'type': 'string', 'description': 'Created on or before YYYY-MM-DD.'}}},
    description='Find memories. Continue with next_offset as offset and the same query and dates. Use read_memory for full text.')

TRACE = SimpleNamespace(name='trace_mem', inputSchema={
    'type': 'object', 'required': ['bucket_id'], 'additionalProperties': False,
    'properties': {
        'bucket_id': {'type': 'string', 'description':
            'ID of a shown memory. For edits to text or title/reason, read_memory again if its version is missing or changed.'},
        'content': {'type': 'string', 'description':
            'Replace the whole body with this text. Leave it empty with old_str/new_str.'},
        'old_str': {'type': 'string', 'description':
            'One exact, unique passage to replace; use with new_str.'},
        'new_str': {'type': 'string', 'description':
            'Replacement for old_str; an empty string removes the passage.'},
        'title': {'type': 'string', 'description': 'New title for this memory.'},
        'importance': {'type': 'integer', 'minimum': 1, 'maximum': 10, 'description':
            'How strongly this memory should surface (1-10).'},
        'pinned': {'type': 'boolean', 'description':
            'Pinning requires edit_reason and sets importance to 10. Set false to unpin.'},
        'why_remembered': {'type': 'string', 'description':
            'Optional first-person note on why this matters.'},
        'edit_reason': {'type': 'string', 'description':
            'Short reason for this change, kept in VEIL history.'},
        'sources': {'type': 'array', 'items': {'type': 'string'}, 'description':
            'Optional provenance refs (e.g. chat:<id>, autonomy:<id>).'},
        'move_stage': {'type': 'string', 'description':
            'Stage ID from memory_timeline to move to another shown memory/event (use with move_to).'},
        'move_to': {'type': 'string', 'description':
            'Target memory_id or event_id for move_stage.'},
        'split_stages': {'type': 'array', 'items': {'type': 'string'}, 'description':
            'Stage IDs from memory_timeline to split into a new standalone memory.'},
        'merge_into': {'type': 'string', 'description':
            'Archive this duplicate memory into another shown memory.'},
        'restore': {'type': 'boolean', 'description':
            'Bring an archived memory back into normal recall.'},
        'archive': {'type': 'boolean', 'description':
            'Move this memory to the archived list without deleting it.'},
        'close_event': {'type': 'boolean', 'description':
            'Mark this finished experience event closed (stays searchable and reopens on new stages). Requires edit_reason.'},
        'delete': {'type': 'boolean', 'description':
            'Ask the user to delete this memory; during autonomous activity it becomes a pending request.'},
        'delete_reason': {'type': 'string', 'description': 'Why this memory should be deleted.'},
    }}, description=(
        'Correct or rethink an existing memory by its exact bucket_id; never guess an ID. '
        'For new later progress on the same thing, prefer hold with link_to. content replaces the whole body; '
        'or old_str/new_str replaces one exact passage; not both. title renames it. importance 1-10 affects '
        'opening order; pinned=true keeps it in the opening front row. move_stage+move_to or split_stages '
        'fixes mis-grouped timeline stages while keeping provenance. merge_into archives a duplicate; '
        'restore=true unarchives; close_event=true closes a finished event; delete=true asks the user '
        '(autonomous activity creates a pending request). edit_reason is kept in VEIL history.'))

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
