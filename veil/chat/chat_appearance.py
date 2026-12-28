"""Ephemeral decorative colors for the active character's chat."""
import re
import time


TOOL = {
    'type': 'function', 'function': {
        'name': 'decorate_chat',
        'description': 'Temporarily style the chat on phone and desktop. Choose your own colors, bubble outline, corner radius and duration. No arguments reads the current style; reset=true restores the normal look.',
        'parameters': {'type': 'object', 'properties': {
            'background': {'type': 'string', 'description': 'Chat background tint, #RRGGBB.'},
            'bubble': {'type': 'string', 'description': 'Your message bubble tint, #RRGGBB.'},
            'outline': {'type': 'string', 'description': 'Your message bubble border color, #RRGGBB.'},
            'radius': {'type': 'integer', 'minimum': 4, 'maximum': 32, 'description': 'Your message bubble corner radius in pixels.'},
            'minutes': {'type': 'integer', 'minimum': 1, 'maximum': 60},
            'reset': {'type': 'boolean'},
        }, 'additionalProperties': False},
    },
}


def current(chat):
    style = getattr(chat, 'chat_appearance', None)
    return style if style and style['expires_at'] > time.time() else None


def invoke(chat, args):
    name = 'decorate_chat'
    if args == {}:
        return str(current(chat) or 'Normal appearance'), '成功', name
    if isinstance(args, dict) and set(args) == {'reset'} and args['reset'] is True:
        chat.chat_appearance = None
        return 'Normal chat appearance restored.', '成功', name
    if not isinstance(args, dict) or args.keys() - {'background', 'bubble', 'outline', 'radius', 'minutes'}:
        return 'Use background, bubble, outline, radius, minutes, or reset=true.', '被拒绝', name
    colors = {key: args[key] for key in ('background', 'bubble', 'outline') if key in args}
    radius = args.get('radius', None)
    if 'radius' in args and (type(radius) is not int or not 4 <= radius <= 32):
        return 'Radius must be 4 to 32 pixels.', '被拒绝', name
    minutes = args.get('minutes', 15)
    if ((not colors and radius is None) or any(not isinstance(v, str) or not re.fullmatch(r'#[0-9a-fA-F]{6}', v) for v in colors.values())
            or type(minutes) is not int or not 1 <= minutes <= 60):
        return 'Choose hex colors (#RRGGBB) and 1 to 60 minutes.', '被拒绝', name
    style = {**colors, **({'radius': radius} if radius is not None else {})}
    chat.chat_appearance = {**style, 'expires_at': time.time() + minutes * 60}
    return f'Temporary chat style set for {minutes} minutes. {style}', '成功', name
