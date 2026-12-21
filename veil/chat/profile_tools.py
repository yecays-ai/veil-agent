"""Dispatch Peter's profile tools and ask for one-time approval before changing the user's own text.

The core preview releases the storage lock before this module waits for an answer; the core
re-checks the section fingerprint under the lock before it commits.
"""
from veil.core.agent_types import UserError
from veil.tools import approvals


def execute(chat, call, *, autonomy, request_id, tool_call_id):
    name = call.function.name
    try:
        from veil.chat.tool_schemas import tool_arguments
        args = tool_arguments(call.function.arguments)
    except ValueError:
        return 'arguments must be an object.', '被拒绝', name
    operation_id = f'{request_id}:{tool_call_id}' if tool_call_id else None
    if name == 'profile_manifest':
        return chat.profile.invoke('profile_manifest', args if isinstance(args, dict) else {})
    if not isinstance(args, dict):
        return 'arguments must be an object.', '被拒绝', name
    if name == 'ongoing_update':
        return _ongoing(chat, args, autonomy, operation_id)
    return _edit(chat, args, autonomy)


def _edit(chat, args, autonomy):
    result = chat.profile.profile_edit(args, approval_preview=True)
    if not isinstance(result, dict):
        return result
    from veil.chat.delivery import turn_approval
    approval = turn_approval(chat, autonomy)
    if autonomy or approval is None:
        return result['approval_message'], '被拒绝', 'profile_edit'
    prompt = '\n'.join(part for part in (
        result['approval_prompt'], result['diff'], 'Allow this one change? y/N') if part)
    base = result['base']
    try:
        approvals.authorize_now(
            approval, kind='action', summary=result['summary'][:200],
            scope={'op': 'profile_edit', 'section': args['section'], 'change': base['fingerprint']},
            prompt=prompt,
            should_stop=lambda: bool(getattr(chat, 'user_stop', None) and chat.user_stop.is_set()))
    except approvals.ApprovalDenied:
        return 'Nothing changed: the user did not approve replacing her text.', '被拒绝', 'profile_edit'
    except UserError as exc:
        return str(exc), '被拒绝', 'profile_edit'
    return chat.profile.profile_edit(args, approved_base=base)


def _ongoing(chat, args, autonomy, operation_id):
    preview = chat.profile.preview_ongoing(args)
    if not preview.get('ok'):
        return preview.get('message', 'Nothing was changed.'), '被拒绝', 'ongoing_update'
    approved = False
    if preview.get('needs_approval'):
        from veil.chat.delivery import turn_approval
        approval = turn_approval(chat, autonomy)
        if autonomy or approval is None:
            return (preview.get('approval_message') or
                    'Nothing changed; night maintenance does not rewrite the user\'s text.'), '被拒绝', 'ongoing_update'
        prompt = '\n'.join(part for part in (
            preview.get('approval_prompt') or '', preview.get('diff') or '',
            'Allow this one change? y/N') if part)
        try:
            approvals.authorize_now(
                approval, kind='action',
                summary=(preview.get('summary') or 'Ongoing edit')[:200],
                scope={'op': 'ongoing_update', 'section': 'ongoing',
                       'change': (preview.get('base') or {}).get('fingerprint', '')},
                prompt=prompt,
                should_stop=lambda: bool(getattr(chat, 'user_stop', None) and chat.user_stop.is_set()))
        except approvals.ApprovalDenied:
            return 'Nothing changed: the user did not approve changing her text.', '被拒绝', 'ongoing_update'
        except UserError as exc:
            return str(exc), '被拒绝', 'ongoing_update'
        approved = True
    base = preview.get('base') or {}
    return chat.profile.invoke(
        'ongoing_update', args, operation_id=operation_id, allow_protected=approved,
        expected_updated_at=base.get('updated_at'), expected_fingerprint=base.get('fingerprint'))


SECTION_PARAM = {'type': 'string', 'enum': ['facts', 'growth', 'relationship'],
                 'description': ('facts = About the user: stable preferences, routines and useful personal details; '
                                 'growth = your own lessons and reflections from experience; '
                                 'relationship = shared agreements, boundaries and habits.')}
RELATIONSHIP_STATUS = {'type': 'string', 'enum': ['confirmed', 'uncertain'],
                       'description': ('relationship only: confirmed needs a verifiable source in the user\'s '
                                       'own words (chat:<id>, or event:/memory: tracing to them). '
                                       'An independent check may be needed; do not claim confirmation while '
                                       'pending. Use uncertain for your own unconfirmed reading.')}
RELATIONSHIP_SOURCES = {'type': 'array', 'items': {'type': 'string'},
                        'description': ('For facts, cite the original user chat:<message_id> when learning from chat. '
                                        'For relationship, chat:, event: or memory: can trace to the user; '
                                        'without verifiable user evidence the item stays uncertain.')}

PROFILE_MANIFEST = {'type': 'function', 'function': {
    'name': 'profile_manifest',
    'description': ('Read the editable profile on demand: each section\'s used/limit bytes and every '
                    'current entry\'s id, exact text, author, lock, sources, byte size and whether it '
                    'needs the user\'s approval. Use it before merging, shortening or retiring anything; '
                    'do not guess ids or old text. Not carried on every turn.'),
    'parameters': {'type': 'object', 'properties': {
        'section': {'type': 'string', 'enum': ['facts', 'growth', 'relationship', 'ongoing'],
                    'description': 'Omit to read all four sections.'}},
        'additionalProperties': False},
}}

PROFILE_EDIT = {'type': 'function', 'function': {
    'name': 'profile_edit',
    'description': ('Change the profile in one atomic save. section is required. Each op is add '
                    '(text, optional status/sources), replace (id, text, optional inherit_from/status/'
                    'sources) or retire (id). To merge, replace one entry and put the other ids in '
                    'inherit_from, then retire them in the same call; their evidence is carried over. '
                    'Omit sources when reorganizing existing notes so the old evidence is kept; a new '
                    'claim needs its own sources. The receipt reports bytes freed or used. Entries the '
                    'user wrote need her approval; locked entries cannot change. Read profile_manifest first.'),
    'parameters': {'type': 'object', 'properties': {
        'section': SECTION_PARAM,
        'ops': {'type': 'array', 'minItems': 1, 'maxItems': 20, 'items': {
            'type': 'object',
            'properties': {
                'op': {'type': 'string', 'enum': ['add', 'replace', 'retire']},
                'id': {'type': 'string', 'description': 'Manifest id; required for replace/retire.'},
                'text': {'type': 'string', 'description': 'Entry text; required for add/replace.'},
                'status': RELATIONSHIP_STATUS,
                'sources': RELATIONSHIP_SOURCES,
                'inherit_from': {'type': 'array', 'items': {'type': 'string'},
                                 'description': 'Other entry ids whose evidence this replacement carries.'},
            },
            'required': ['op'], 'additionalProperties': False}},
    }, 'required': ['section', 'ops'], 'additionalProperties': False},
}}

ONGOING_TOOL = {'type': 'function', 'function': {
    'name': 'ongoing_update',
    'description': ('Track something not finished: a promise, a shared plan, an unresolved argument, or '
                    'work you are in the middle of. Unfinished items reach you every turn, so keep the text '
                    'short and current; you maintain them yourself and may edit or finish one when the chat '
                    'shows the state changed. Before add/update/complete, search recent chat and memory for '
                    'the actual history; keep source ids; if evidence is insufficient use status uncertain. '
                    'When you complete something, say in sources what showed it was over (the user\'s tone '
                    'counts as evidence). Finished items are no longer sent to you: you only see how many '
                    'there are; call ongoing_update with action=list to read them, including who completed each one. '
                    'This section has a small byte budget; when it reports nearly full, complete or shorten '
                    'old items instead of adding more.'),
    'parameters': {'type': 'object', 'properties': {
        'action': {'type': 'string', 'enum': ['add', 'update', 'complete', 'reopen', 'list']},
        'id': {'type': 'string', 'description': 'Required for update/complete/reopen.'},
        'offset': {'type': 'integer', 'minimum': 0,
                   'description': 'For list only: use the offset shown by the previous result to continue.'},
        'text': {'type': 'string', 'description': 'Short current state; required for add.'},
        'sources': {'type': 'array', 'items': {'type': 'string'},
                    'description': 'References such as chat:<message_id>, memory:<id>, long_task:<id>.'},
        'status': {'type': 'string', 'enum': ['active', 'uncertain', 'completed', 'all'],
                   'description': 'For update: active or uncertain. For list: which items to show (default completed).'},
    }, 'required': ['action'], 'additionalProperties': False},
}}
