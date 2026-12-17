"""Program-defined tool schemas kept out of the chat core (B1 2.2)."""
from copy import deepcopy

from veil import prompts
from veil.core.agent_types import identity_text


def render_tool_identity(schema, cfg):
    """Render names in tool descriptions without editing shared schema definitions."""
    if isinstance(schema, list):
        return [render_tool_identity(item, cfg) for item in schema]
    if isinstance(schema, dict):
        return {key: identity_text(value, cfg) if key == 'description' and isinstance(value, str)
                else render_tool_identity(value, cfg) for key, value in schema.items()}
    return schema


CAPABILITY_HISTORY = {'type': 'function', 'function': {
    'name': 'capability_history',
    'description': ('Look up the dated record of when your abilities were added or changed. '
                    'Read-only; it grants nothing.'),
    'parameters': {'type': 'object', 'properties': {}, 'additionalProperties': False},
}}

AUTONOMY_HISTORY = {'type': 'function', 'function': {
    'name': 'autonomy_history',
    'description': ('Look up what you did during your recent autonomous activity (when you were awake on your '
                    'own), newest first. Read-only.'),
    'parameters': {'type': 'object', 'properties': {
        'count': {'type': 'integer', 'minimum': 1, 'maximum': 10,
                  'description': 'How many recent activities to return; default 3.'},
    }, 'additionalProperties': False},
}}

AUTONOMY_HISTORY_WITH_STATUS = {'type': 'function', 'function': {
    'name': 'autonomy_history',
    'description': ('See what you’ve been up to on your own, or check how many wakes you have left today. Read-only.'),
    'parameters': {'type': 'object', 'properties': {
        'view': {'type': 'string', 'enum': ['recent', 'wakes_today'],
                 'description': 'Recent activities (default), or today’s wake count and remaining wakes.'},
        'count': {'type': 'integer', 'minimum': 1, 'maximum': 10,
                  'description': 'How many recent activities to return; default 3.'},
    }, 'additionalProperties': False},
}}

AUTONOMY_SET_NEXT_WAKE = {'type': 'function', 'function': {
    'name': 'set_next_wake',
    'description': ('Set an alarm to wake yourself at an exact local time, with a short note to your future self '
                    'about why (what you want to continue, or that you want to come back to the user). You can keep '
                    'several alarms; each rings once. It must be at least 15 minutes from now and no more than '
                    '7 days away. Alarms ring even when your natural rhythm is quiet or off, but count toward '
                    "the daily wake limit and never ring in the user's night quiet hours. To cancel, pass an empty at "
                    'and cancel set to the alarm id, or "all". Saved across restarts.'),
    'parameters': {'type': 'object', 'properties': {
        'at': {'type': 'string', 'maxLength': 64,
               'description': 'Local ISO timestamp, for example 2026-10-26T08:00:00; empty string to cancel.'},
        'reason': {'type': 'string', 'maxLength': 300,
                   'description': 'One short note to your future self: why you want to wake then.'},
        'cancel': {'type': 'string', 'maxLength': 32,
                   'description': 'Only with an empty at: the alarm id to cancel, or "all".'},
    }, 'required': ['at', 'reason'], 'additionalProperties': False},
}}

REQUEST_APPROVAL = {'type': 'function', 'function': {
    'name': 'request_approval',
    'description': (('Send an interactive decision card to {user_name} in chat (instead of asking her to toggle things '
                    'manually). Use kind "enable" (setting="mcp:<id>", "glance", or "autonomy") to ask to turn a '
                    'disabled tool or feature back on; "extra_wake" when today’s autonomous wakes are used up or '
                    'low and you want to come back; "budget" with amount_cny for a one-off allowance; or "action" '
                    'for a decision only. A tool with its own approval card does not need a second request.')),
    'parameters': {'type': 'object', 'properties': {
        'kind': {'type': 'string', 'enum': ['budget', 'action', 'extra_wake', 'enable']},
        'amount_cny': {'type': 'number', 'minimum': 0, 'maximum': 50,
                       'description': 'budget 必填：这次活动需要的金额（元），最多 50。'},
        'setting': {'type': 'string', 'description': 'For enable: glance, autonomy, or mcp:<service id>.'},
        'summary': {'type': 'string', 'maxLength': 200,
                    'description': 'One sentence: exactly what you want to do.'},
        'reason': {'type': 'string', 'maxLength': 200,
                   'description': 'One sentence: why it cannot wait or cannot be done inside the limits.'},
        'activity': {'type': 'string', 'enum': ['autonomy', 'glance', 'chat'],
                     'description': 'budget 放行给哪类活动；默认 autonomy。'},
    }, 'required': ['kind', 'summary', 'reason'], 'additionalProperties': False},
}}
# A background wake can request exactly one further wake, not other privileges.
APPROVAL_EXTRA_WAKE = {'type': 'function', 'function': {
    'name': 'request_approval',
    'description': (('Ask {user_name} for one more wake today if there’s something you want to come back to. This only sends a request; '
                    'it does not change today’s budget or bypass quiet hours.')),
    'parameters': {'type': 'object', 'properties': {
        **{key: REQUEST_APPROVAL['function']['parameters']['properties'][key] for key in ('summary', 'reason')},
        'kind': {'type': 'string', 'enum': ['extra_wake']},
    }, 'required': ['kind', 'summary', 'reason'], 'additionalProperties': False},
}}

AUTONOMY_SET_WAKE_RHYTHM = {'type': 'function', 'function': {
    'name': 'set_wake_rhythm',
    'description': ('Choose how often you wake on your own for a while. normal: the usual rhythm. quieter: fewer '
                    'natural wakes. silent: no natural wakes at all (alarms you set still ring). custom: about '
                    'every interval_minutes. The choice lasts minutes, then goes back to normal by itself; '
                    'mode normal ends it early. Setting it again replaces the current choice.'),
    'parameters': {'type': 'object', 'properties': {
        'mode': {'type': 'string', 'enum': ['normal', 'quieter', 'silent', 'custom']},
        'minutes': {'type': 'integer', 'minimum': 15, 'maximum': 4320,
                    'description': 'How long the choice lasts (not needed for normal).'},
        'interval_minutes': {'type': 'integer', 'minimum': 30, 'maximum': 360,
                             'description': 'Only for custom: average minutes between natural wakes.'},
        'reason': {'type': 'string', 'maxLength': 300,
                   'description': 'One short sentence on why, for your future self.'},
    }, 'required': ['mode'], 'additionalProperties': False},
}}


def with_text(schema, entry_id):
    """A tool definition whose description is read from the instructions registry on every request."""
    function = dict(schema['function'])
    function['description'] = prompts.text(entry_id)
    return {**schema, 'function': function}


SEND_MESSAGE = {'type': 'function', 'function': {
    'name': 'send_message',
    'description': '',  # filled from prompts/defaults/chat.send_message.md
    'parameters': {'type': 'object', 'properties': {
        'text': {'type': 'string'},
        # some models never end a step with empty text; this lets Peter end his own turn.
        'done': {'type': 'boolean', 'description': 'true if this is your last message for now; nothing more is asked of you this turn.'}},
                   'required': [], 'additionalProperties': False},
}}

STAY_SILENT = {'type': 'function', 'function': {
    'name': 'stay_silent',
    'description': '',  # prompts/defaults/chat.stay_silent.md
    'parameters': {'type': 'object', 'properties': {}, 'additionalProperties': False},
}}

REPLY_LATER = {'type': 'function', 'function': {
    'name': 'reply_later',
    'description': '',  # prompts/defaults/chat.reply_later.md
    'parameters': {'type': 'object', 'properties': {
        'minutes': {'type': 'integer', 'minimum': 1},
        'at': {'type': 'string', 'maxLength': 64},
        'note': {'type': 'string', 'minLength': 1, 'maxLength': 300},
        'cancel': {'type': 'boolean'},
    }, 'additionalProperties': False},
}}


def send_message_schema(voice=False, files=False, stickers=False, captures=False):
    schema = deepcopy(SEND_MESSAGE)
    schema['function']['description'] = prompts.text('chat.send_message')
    properties = schema['function']['parameters']['properties']
    properties['reply_to'] = {'type': 'string', 'description': 'Optional chat:ID of the user message you are quoting.'}
    if voice:
        schema['function']['description'] = (
            'When you want the user to actually hear your voice, set voice to true. '
            + schema['function']['description'])
        properties['voice'] = {'type': 'boolean', 'description': 'Send audio and keep the text.'}
    properties['transfer'] = {
        'type': 'object', 'description': 'Virtual transfer in chat; no real money.',
        'properties': {'amount': {'type': 'number'}, 'note': {'type': 'string'}},
        'required': ['amount'],
    }
    properties['gift'] = {
        'type': 'object', 'description': 'Virtual gift in chat; no purchase or delivery.',
        'properties': {'icon': {'type': 'string'}, 'content': {'type': 'string'}},
        'required': ['content'],
    }
    if stickers:
        properties['sticker'] = {
            'type': 'string', 'maxLength': 80,
            'description': 'Optional sticker to send as this message, written "pack/name" (see the stickers tool). '
                           'A sticker always shows as its own bubble; any text sent with it appears as a '
                           'separate bubble right after. You may reply with just a sticker.'}
    if files:
        properties['file'] = {
            'type': 'string', 'minLength': 1, 'maxLength': 240,
            'description': ('Optional path to one ordinary file inside your own workspace, e.g. '
                            '"lab/game.html". The program rejects paths outside it, links, unsupported '
                            'types, non-UTF-8 text, and files over 5 MB. The sent copy is a snapshot.')}
    if captures:
        properties['capture_ref'] = {
            'type': 'string', 'minLength': 1, 'maxLength': 80,
            'description': ('Optional capture_ref token returned by a browsing tool in this turn to send that '
                            'captured view as a chat image (do not combine with file).')}
    return schema


RECALL_MESSAGE = {'type': 'function', 'function': {
    'name': 'recall_message',
    'description': '',  # prompts/defaults/chat.recall_message.md
    'parameters': {'type': 'object', 'properties': {
        'message_id': {'type': 'string', 'minLength': 1, 'maxLength': 100}},
        'required': ['message_id'], 'additionalProperties': False},
}}
