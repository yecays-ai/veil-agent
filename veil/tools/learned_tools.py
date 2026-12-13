"""Peter's profile tools: one on-demand manifest, one atomic editor, and ongoing items."""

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
