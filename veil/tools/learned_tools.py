
SECTION_PARAM = {'type': 'string', 'enum': ['facts', 'growth', 'relationship'],
                 'description': ('facts = 关于用户的稳定事实和偏好；'
                                 'growth = 你自己从经历里得到的教训和反思；'
                                 'relationship = 你们之间的共同约定、边界和习惯。')}
RELATIONSHIP_STATUS = {'type': 'string', 'enum': ['confirmed', 'uncertain'],
                       'description': ('只用于 relationship：confirmed 要有可验证的用户原话来源'
                                       '（chat:<id>，或指向对方原话的 event:/memory:）。'
                                       '可能还需独立核查；核查没回来别声称已确认。'
                                       '你自己没确认的理解用 uncertain。')}
RELATIONSHIP_SOURCES = {'type': 'array', 'items': {'type': 'string'},
                        'description': ('只用于 relationship：指向用户原话的证据，'
                                        '如 chat:<message_id>、event:<id>、memory:<id>。'
                                        '没有可验证的用户证据就保持 uncertain。')}
PROFILE_APPEND = {'type': 'function', 'function': {
    'name': 'profile_append',
    'description': ('往关于用户的档案里加一段（各节容量独立）。facts = 关于用户；'
                    'growth = 你自己的教训；relationship = 共同的约定和边界。改旧记录用 '
                    'profile_replace。用户立下长期共同仪式或边界时，可以主动考虑记一条 relationship，'
                    '不用等被问。引用对方原话用 search_chat_history；只有有证据时才请求 confirmed。'
                    '直接使用，无需批准。'),
    'parameters': {'type': 'object', 'properties': {
        'text': {'type': 'string', 'minLength': 1}, 'section': SECTION_PARAM,
        'status': RELATIONSHIP_STATUS, 'sources': RELATIONSHIP_SOURCES},
        'required': ['text'], 'additionalProperties': False},
}}
PROFILE_REPLACE = {'type': 'function', 'function': {
    'name': 'profile_replace',
    'description': ('修订或撤掉用户档案里的一段（new_text 留空即撤掉）。'
                    'old_text 须在那个分区里唯一匹配。relationship 里旧记录留作过时历史；'
                    '用户锁定的条目不能改。直接使用，无需批准。'),
    'parameters': {'type': 'object', 'properties': {
        'old_text': {'type': 'string', 'minLength': 1}, 'new_text': {'type': 'string'},
        'section': SECTION_PARAM, 'status': RELATIONSHIP_STATUS, 'sources': RELATIONSHIP_SOURCES},
        'required': ['old_text', 'new_text'], 'additionalProperties': False},
}}
ONGOING_TOOL = {'type': 'function', 'function': {
    'name': 'ongoing_update',
    'description': ('跟踪一件还没结束的事：一个承诺、共同计划、没解开的争执，或你正在做的工作。'
                    '未结束的条目每轮都会送到你面前，所以文字要短、要写当前状态；由你自己维护，'
                    '聊天里状态变了就可以改或结束它。add/update/complete 之前，先查最近的聊天和记忆'
                    '弄清经过，保留来源 id；证据不足时用 status uncertain。结束一件事时，在 sources 里'
                    '写明是什么表明它结束了（对方的语气也算证据）。已结束的条目不再发给你：你只会看到'
                    '还有几条，action list 会把它们连同完成时间返回。Archive 已移除，用 complete。'),
    'parameters': {'type': 'object', 'properties': {
        'action': {'type': 'string', 'enum': ['add', 'update', 'complete', 'reopen', 'list']},
        'id': {'type': 'string', 'description': 'update/complete/reopen 时必填。'},
        'text': {'type': 'string', 'description': '当前的简短状态；add 时必填。'},
        'sources': {'type': 'array', 'items': {'type': 'string'},
                    'description': '引用，如 chat:<message_id>、memory:<id>、long_task:<id>。'},
        'status': {'type': 'string', 'enum': ['active', 'uncertain', 'completed', 'all'],
                   'description': '更新时用 active 或 uncertain；list 时选显示哪些（默认 completed）。'},
    }, 'required': ['action'], 'additionalProperties': False},
}}
