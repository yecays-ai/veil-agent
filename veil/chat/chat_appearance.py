"""Ephemeral decorative colors for the active character's chat."""
import re
import time

COLORS = ('background', 'bubble', 'outline')
TOOL = {
    'type': 'function', 'function': {
        'name': 'decorate_chat',
        'description': 'Style the chat temporarily: background, own bubble and outline are #RRGGBB colors; radius is in pixels. Empty reads current style; reset=true clears it.',
        'parameters': {'type': 'object', 'properties': {
            **{key: {'type': 'string'} for key in COLORS},
            'radius': {'type': 'integer', 'minimum': 4, 'maximum': 32},
            'minutes': {'type': 'integer', 'minimum': 1, 'maximum': 60},
            'reset': {'type': 'boolean'},
        }, 'additionalProperties': False},
    },
}


def current(chat):
    style = getattr(chat, 'chat_appearance', None)
    return style if style and style['expires_at'] > time.time() else None


def invoke(chat, args):
    name = TOOL['function']['name']
    if args == {}:
        return str(current(chat) or 'Normal appearance'), '成功', name
    if isinstance(args, dict) and set(args) == {'reset'} and args['reset'] is True:
        chat.chat_appearance = None
        return 'Normal chat appearance restored.', '成功', name
    if not isinstance(args, dict) or args.keys() - {*COLORS, 'radius', 'minutes'}:
        return 'Use background, bubble, outline, radius, minutes, or reset=true.', '被拒绝', name
    style = {key: args[key] for key in COLORS if key in args}
    radius = args.get('radius')
    if 'radius' in args and (type(radius) is not int or not 4 <= radius <= 32):
        return 'Radius must be 4 to 32 pixels.', '被拒绝', name
    minutes = args.get('minutes', 15)
    if ((not style and radius is None) or any(not isinstance(v, str) or not re.fullmatch(r'#[0-9a-fA-F]{6}', v) for v in style.values())
            or type(minutes) is not int or not 1 <= minutes <= 60):
        return 'Choose hex colors (#RRGGBB) and 1 to 60 minutes.', '被拒绝', name
    if radius is not None:
        style['radius'] = radius
    chat.chat_appearance = {**style, 'expires_at': time.time() + minutes * 60}
    return f'Temporary chat style set for {minutes} minutes. {style}', '成功', name
