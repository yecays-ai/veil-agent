"""Read-only memory tool schemas and structured tool receipts."""
from types import SimpleNamespace


MEMORY_HISTORY = SimpleNamespace(name='memory_history', inputSchema={
    'type': 'object', 'required': ['memory_id'], 'additionalProperties': False,
    'properties': {'memory_id': {'type': 'string', 'description':
        'Stable memory ID from breath_search.'}}},
    description='Read the older versions saved before trace edits or hold(target_id) additions; '
                'hidden memories are unavailable.')

MEMORY_CATALOG = SimpleNamespace(name='memory_catalog', description=(
    'List visible memory IDs, titles and creation dates, five per page, from local metadata. order: "id" '
    '(default, stable ID order), "newest" or "oldest" by creation time. created_from / created_to '
    '(YYYY-MM-DD, inclusive, optional) keep only memories created in that period; use them to walk a time '
    'span. Each result has total (all matches), items and next_after; pass next_after as after, with the same '
    'order and dates, to continue; an empty next_after means done. Use memory_read for current text; '
    'memory_history contains only older versions.'), inputSchema={
        'type': 'object', 'additionalProperties': False, 'properties': {
            'after': {'type': 'string'},
            'order': {'type': 'string', 'enum': ['id', 'newest', 'oldest']},
            'created_from': {'type': 'string', 'description': 'YYYY-MM-DD, inclusive.'},
            'created_to': {'type': 'string', 'description': 'YYYY-MM-DD, inclusive.'}}})
MEMORY_TIMELINE = SimpleNamespace(name='memory_timeline', description=(
    'Read one experience: the whole story, then its stages with evidence, one page at a time. '
    'Use next_offset from the previous answer to continue; read only.'),
    inputSchema={
        'type': 'object', 'required': ['event_id'], 'additionalProperties': False, 'properties': {
            'event_id': {'type': 'string'},
            'offset': {'type': 'integer', 'minimum': 0},
            'limit': {'type': 'integer', 'minimum': 1, 'maximum': 60}}})
MEMORY_READ = SimpleNamespace(name='memory_read', description=(
    'Read one exact slice of a current visible memory, with its metadata. Use the memory_id from '
    'memory_catalog; pass the returned next_offset as offset until next_offset is null. Offsets count '
    'Unicode characters; send back the version on later pages and restart if it changed. Read only; no '
    'embeddings or model call.'), inputSchema={
        'type': 'object', 'required': ['memory_id'], 'additionalProperties': False,
        'properties': {'memory_id': {'type': 'string'}, 'offset': {'type': 'integer', 'minimum': 0}, 'version': {'type': 'string'}}})


class MemoryToolResult(str):
    """Tool text plus a small, program-produced receipt for the existing activity log."""

    def __new__(cls, text, target_id, *, stage_count=None, edited=False):
        result = super().__new__(cls, text)
        result.memory_receipt = (target_id, stage_count, edited)
        return result
