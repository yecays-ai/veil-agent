
SECTION_PARAM = {'type': 'string', 'enum': ['facts', 'growth', 'relationship'],
                 'description': ('facts = stable facts and preferences about the user; '
                                 'growth = your own lessons and reflections from experience; '
                                 'relationship = shared agreements, boundaries and habits.')}
RELATIONSHIP_STATUS = {'type': 'string', 'enum': ['confirmed', 'uncertain'],
                       'description': ('relationship only: confirmed needs a verifiable source in the user\'s '
                                       'own words (chat:<id>, or event:/memory: tracing to them). '
                                       'An independent check may be needed; do not claim confirmation while '
                                       'pending. Use uncertain for your own unconfirmed reading.')}
RELATIONSHIP_SOURCES = {'type': 'array', 'items': {'type': 'string'},
                        'description': ('relationship only: evidence refs pointing to the user\'s words, '
                                        'like chat:<message_id>, event:<id>, memory:<id>. '
                                        'Without verifiable user evidence it stays uncertain.')}
PROFILE_APPEND = {'type': 'function', 'function': {
    'name': 'profile_append',
    'description': ('Add a passage to the user\'s profile (each section has its own UTF-8 byte budget; '
                    'the result reports bytes used and warns when a section is nearly full). '
                    'facts = about the user; growth = your own lessons; relationship = shared agreements '
                    'and boundaries. Use profile_replace to revise a passage. When the user sets a lasting '
                    'ritual or boundary, consider a relationship entry without being asked. Cite the '
                    'user\'s saved words with search_chat_history; request confirmed only with evidence. '
                    'Direct use.'),
    'parameters': {'type': 'object', 'properties': {
        'text': {'type': 'string', 'minLength': 1}, 'section': SECTION_PARAM,
        'status': RELATIONSHIP_STATUS, 'sources': RELATIONSHIP_SOURCES},
        'required': ['text'], 'additionalProperties': False},
}}
PROFILE_REPLACE = {'type': 'function', 'function': {
    'name': 'profile_replace',
    'description': ('Revise or retire a passage in their profile (empty new_text retires it). '
                    'old_text must match once in its section. Use it also to merge or shorten a section '
                    'that reports nearly full: the replacement must free bytes. In relationship, old notes '
                    'stay as outdated history; user-locked items cannot change. Direct use.'),
    'parameters': {'type': 'object', 'properties': {
        'old_text': {'type': 'string', 'minLength': 1}, 'new_text': {'type': 'string'},
        'section': SECTION_PARAM, 'status': RELATIONSHIP_STATUS, 'sources': RELATIONSHIP_SOURCES},
        'required': ['old_text', 'new_text'], 'additionalProperties': False},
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
                    'there are, and action list returns them with the completion time. Archive was removed; '
                    'use complete. This section has a small byte budget; when it reports nearly full, '
                    'complete or shorten old items instead of adding more.'),
    'parameters': {'type': 'object', 'properties': {
        'action': {'type': 'string', 'enum': ['add', 'update', 'complete', 'reopen', 'list']},
        'id': {'type': 'string', 'description': 'Required for update/complete/reopen.'},
        'text': {'type': 'string', 'description': 'Short current state; required for add.'},
        'sources': {'type': 'array', 'items': {'type': 'string'},
                    'description': 'References such as chat:<message_id>, memory:<id>, long_task:<id>.'},
        'status': {'type': 'string', 'enum': ['active', 'uncertain', 'completed', 'all'],
                   'description': 'For update: active or uncertain. For list: which items to show (default completed).'},
    }, 'required': ['action'], 'additionalProperties': False},
}}
