"""Memory tool schemas and structured tool receipts."""
import json
from types import SimpleNamespace


PINNED_LIMIT = 8

HOLD = SimpleNamespace(name='hold', inputSchema={
    'type': 'object', 'required': ['content'], 'additionalProperties': False,
    'properties': {
        'content': {'type': 'string', 'description':
            'The whole memory in your own words, noting when it happened (e.g. 11-16). Take the length it needs; '
            'the program keeps every stage to read back. With target_id it replaces the old text '
            'entirely: keep what still matters, drop repeats.'},
        'title': {'type': 'string', 'description':
            'Short title; required for a new memory. With target_id, a new title replaces the old one.'},
        'target_id': {'type': 'string', 'description':
            'ID of a shown memory about the same event; its body is rewritten whole.'},
        'merge_ids': {'type': 'array', 'items': {'type': 'string'}, 'description':
            'With target_id: other shown memories that duplicate the same event; they are archived '
            '(the user can restore them).'},
        'link_to': {'type': 'string', 'description':
            'New memory only: ID of a shown memory this one continues (an earlier stage of the same experience).'},
        'why_remembered': {'type': 'string', 'description': 'Optional: why this matters, in first person.'},
        'interpretation': {'type': 'string', 'description':
            'Optional: how you read it at the time; your own understanding, never a fact.'},
        'importance': {'type': 'integer', 'minimum': 1, 'maximum': 10, 'description':
            'Optional, new memory only: 1-10, default 5; decides what surfaces first when a conversation opens.'},
        'pinned': {'type': 'boolean', 'description':
            'Optional, new memory only: a permanent core memory that always comes first. Very scarce: at most '
            + str(PINNED_LIMIT) + ' exist and why_remembered is required.'},
    }}, description=(
        'Save a lasting memory when YOU judge it worth keeping; the user need not say "remember". Worth keeping: '
        'shared experiences, decisions and why, the relationship, your own changes of mind, and talk about your '
        'memory, abilities or upgrades. Not memories: small talk, game records, to-dos (use life_record), '
        'status reports, transcripts, or just talking again about what you already remember. Write in first '
        'person, keeping what changed or still matters to you. A save may show related memories. Use '
        'target_id to rewrite your understanding of the same event, or link_to for a later stage of it, '
        'not a side conversation that reminded you of it. Only say you remembered it if this tool succeeded.'))
SEARCH = SimpleNamespace(name='breath_search', inputSchema={
    'type': 'object', 'required': ['query'], 'additionalProperties': False,
    'properties': {'query': {'type': 'string', 'description': 'What to look for.'},
                   'date_from': {'type': 'string', 'description': 'Optional YYYY-MM-DD: only memories created on or after it.'},
                   'date_to': {'type': 'string', 'description': 'Optional YYYY-MM-DD: only memories created on or before it.'}}},
    description='Look up your saved memories when automatic recall did not bring up what you need. '
                'date_from / date_to only search memories created in that period.')

TRACE = SimpleNamespace(name='trace', inputSchema={
    'type': 'object', 'required': ['bucket_id'], 'additionalProperties': False,
    'properties': {
        'bucket_id': {'type': 'string', 'description':
            'ID of a memory shown in this conversation (automatic recall or breath_search).'},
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
            'true keeps it in the opening front row; needs edit_reason. false unpins.'},
        'why_remembered': {'type': 'string', 'description':
            'Optional first-person note on why this matters.'},
        'edit_reason': {'type': 'string', 'description':
            'Short reason for this change, kept in VEIL history.'},
        'merge_into': {'type': 'string', 'description':
            'Archive this duplicate memory into another shown memory.'},
        'restore': {'type': 'boolean', 'description':
            'Bring an archived memory back into normal recall.'},
        'archive': {'type': 'boolean', 'description':
            'Move this memory to the archived list without deleting it.'},
        'delete': {'type': 'boolean', 'description':
            'Ask the user to delete this memory; during autonomous activity it becomes a pending request.'},
        'delete_reason': {'type': 'string', 'description': 'Why this memory should be deleted.'},
    }}, description=(
        'Correct or rethink an existing memory by its exact bucket_id; never guess an ID. '
        'Do not use trace to append another telling of the same event or side talk. A real later recurrence can go '
        'in its timeline with hold/link_to. content replaces the whole body; '
        'or old_str/new_str replaces one exact passage; not both. title renames it. importance 1-10 controls '
        'how strongly it surfaces; pinned=true keeps it in the opening front row (needs edit_reason and '
        'why_remembered). merge_into archives a duplicate; restore=true unarchives; '
        'delete=true asks the user (autonomous activity creates a pending request).'
        ' edit_reason says why you change it now and is kept only in VEIL history.'))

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
    'Use a [chat:ID] evidence link with search_chat_history(message_id) for the original message. '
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


NATIVE_TOOLS = tuple(tool.name for tool in (HOLD, SEARCH, TRACE, MEMORY_HISTORY, MEMORY_CATALOG, MEMORY_READ,
                                             MEMORY_TIMELINE))


def render_memory_read_page(key, raw, offset, version, related, result_limit):
    from veil.brain.recall.recall_rotation import MEMORY_READ_PAGE_CHARS

    end = min(len(raw), offset + MEMORY_READ_PAGE_CHARS)
    while end > offset or end == len(raw):
        page = {'memory_id': key, 'offset': offset, 'text': raw[offset:end],
                'next_offset': end if end < len(raw) else None, 'version': version}
        result = json.dumps(page, ensure_ascii=False)
        if len(result.encode('utf-8')) <= result_limit:
            if related:
                with_links = json.dumps(dict(page, related_memories=related), ensure_ascii=False)
                if len(with_links.encode('utf-8')) <= result_limit:
                    return with_links
            return result
        if end == offset:
            break
        end = offset + (end - offset) // 2
    return None


def is_memory_tool_record(row):
    name = row.get('canonical_name') or row.get('tool')
    return name in NATIVE_TOOLS or name == 'search_chat_history'


class MemoryToolResult(str):
    """Tool text plus a small, program-produced receipt for the existing activity log."""

    def __new__(cls, text, target_id, *, stage_count=None, edited=False):
        result = super().__new__(cls, text)
        result.memory_receipt = (target_id, stage_count, edited)
        return result
