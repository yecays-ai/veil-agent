"""Program-defined tool schemas kept out of the chat core (B1 2.2)."""
from veil.core.character_config import identity_text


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
                    'for a decision only. Tools that already ask for approval (such as desktop tidy) issue their own card.')),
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
